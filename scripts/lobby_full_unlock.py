#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""lobby_full_unlock.py — 离线大厅「全解锁 / 满级兵种」数据档工具。

背景
----
BF1BOT 离线底座（`bf1bot.dll` + `BF1OFFLINE.exe`）在**对局内**会通过
native unlock hooks 放开全部枪械/技能，并且在大厅 `soldierSnapshot` 里输出
`"unlockAll": true`；但大厅「士兵 / 自定义」页面的**兵种等级**读取的是
`native_stats` 里的 `kr_<kit>_00`，而离线底座生成的默认档这些值恒为 0，
于是七个兵种全部显示 1 级（LV.1），整体军衔也只有个位数/十几级。

本工具只修改离线单机数据库 `BF1Offline.db` 与 `config.txt` 中的**等级/解锁**
相关字段，把玩家档提升为：

  * 总军衔 Rank 150（`sc_rank = 50000000`，即游戏内置 150 级门槛）；
  * 七个兵种（assault / medic / support / scout / tanker / pilot / cavalry）
    兵种等级 50（`kr_<kit>_00 = 50`，并补齐 `sc_<kit>` 兵种经验）；
  * `[Player] UnlockAll = 1`，显式固定大厅 `unlockAll` 行为。

不会改动对局战绩、奖章、任务、载具、AI 钩子或任何 DLL；只动这三类字段。
所有写入前自动备份到游戏目录 `_bf1_ai_unlock_backup/`，可一键 `restore`。

用法
----
    py -3 scripts/lobby_full_unlock.py status
    py -3 scripts/lobby_full_unlock.py apply
    py -3 scripts/lobby_full_unlock.py apply --dry-run
    py -3 scripts/lobby_full_unlock.py restore
    py -3 scripts/lobby_full_unlock.py selftest

参数
----
    --game-dir PATH   手动指定游戏根目录（默认自动探测 Steam 库）
    --rank N          目标总军衔（默认 150）
    --kit-rank N      目标兵种等级（默认 50）
    --no-config       不改写 config.txt（只动数据库）
    --yes             执行 restore 时跳过确认

设计约束
--------
* 仅依赖 Python 标准库；
* 游戏运行中拒绝写入；
* 幂等：重复执行结果一致，不会重复插入奖章行；
* 只处理 `settings.last_account` 指向的当前账号。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sqlite3
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Iterable

PROCESS_NAME = "BF1OFFLINE.exe"
DB_NAME = "BF1Offline.db"
CONFIG_NAME = "config.txt"
BACKUP_DIR_NAME = "_bf1_ai_unlock_backup"
AWARD_ROUND_MARKER = "lobby-full-unlock"

# BF1 内置满级门槛（与 bf1bot.dll 内嵌 ranks 表一致：rank 150 = 50,000,000 XP）
DEFAULT_MAX_RANK = 150
MAX_RANK_XP = 50_000_000.0
DEFAULT_KIT_MAX = 50
# 0..150 级各等级所需累计 XP（bf1bot.dll 内嵌 ranks 表原值）
RANK_XP_TABLE: tuple[int, ...] = (
    0, 1000, 5000, 15000, 25000, 40000, 55000, 75000, 95000, 120000, 145000, 175000,
    205000, 235000, 265000, 295000, 325000, 355000, 395000, 435000, 475000, 515000,
    555000, 595000, 635000, 675000, 715000, 755000, 795000, 845000, 895000, 945000,
    995000, 1045000, 1095000, 1145000, 1195000, 1245000, 1295000, 1345000, 1405000,
    1465000, 1525000, 1585000, 1645000, 1705000, 1765000, 1825000, 1885000, 1945000,
    2015000, 2085000, 2155000, 2225000, 2295000, 2365000, 2435000, 2505000, 2575000,
    2645000, 2745000, 2845000, 2945000, 3045000, 3145000, 3245000, 3345000, 3445000,
    3545000, 3645000, 3750000, 3870000, 4000000, 4140000, 4290000, 4450000, 4630000,
    4830000, 5040000, 5260000, 5510000, 5780000, 6070000, 6390000, 6730000, 7110000,
    7510000, 7960000, 8430000, 8960000, 9520000, 10130000, 10800000, 11530000, 12310000,
    13170000, 14090000, 15100000, 16190000, 17380000, 20000000, 20500000, 21000000,
    21500000, 22000000, 22500000, 23000000, 23500000, 24000000, 24500000, 25000000,
    25500000, 26000000, 26500000, 27000000, 27500000, 28000000, 28500000, 29000000,
    29500000, 30000000, 30500000, 31000000, 31500000, 32000000, 32500000, 33000000,
    33500000, 34000000, 34500000, 35000000, 35500000, 36000000, 36500000, 37000000,
    37500000, 38000000, 38500000, 39000000, 39500000, 40000000, 41000000, 42000000,
    43000000, 44000000, 45000000, 46000000, 47000000, 48000000, 49000000, 50000000,
)
# 每个兵种 1 级所需经验（与内嵌 kitSteps 一致）
KIT_STEPS: dict[str, int] = {
    "assault": 50000,
    "medic": 45000,
    "support": 50000,
    "scout": 30000,
    "tanker": 60000,
    "pilot": 25000,
    "cavalry": 35000,
}
KIT_ORDER = ("assault", "medic", "support", "scout", "tanker", "pilot", "cavalry")

# 只允许出现在这些表/列里，写入前做结构性校验
EXPECTED_TABLES = {"accounts", "settings", "native_stats", "awards", "rounds", "round_stats", "native_files"}


class UnlockError(RuntimeError):
    """可预期的、面向用户的失败。"""


# --------------------------------------------------------------------------- #
# 基础工具
# --------------------------------------------------------------------------- #
def f32_from_bits(bits: int) -> float:
    return struct.unpack("<f", struct.pack("<I", int(bits) & 0xFFFFFFFF))[0]


def bits_from_f32(value: float) -> int:
    return struct.unpack("<I", struct.pack("<f", float(value)))[0]


def _tasklist_pids(image: str) -> list[int]:
    try:
        out = subprocess.run(
            ["tasklist", "/FI", f"IMAGENAME eq {image}", "/FO", "CSV", "/NH"],
            capture_output=True,
            text=True,
            timeout=15,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    pids: list[int] = []
    for line in out.splitlines():
        parts = [p.strip().strip('"') for p in line.split('","')]
        if len(parts) >= 2 and parts[1].isdigit():
            pids.append(int(parts[1]))
    return pids


def game_running() -> bool:
    return bool(_tasklist_pids(PROCESS_NAME))


# --------------------------------------------------------------------------- #
# 游戏目录探测
# --------------------------------------------------------------------------- #
def _steam_roots() -> list[Path]:
    roots: list[Path] = []
    try:
        import winreg  # noqa: PLC0415

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as key:
            steam_path, _ = winreg.QueryValueEx(key, "SteamPath")
        if steam_path:
            roots.append(Path(steam_path))
    except (ImportError, OSError):
        pass
    for guess in (Path(r"C:\Program Files (x86)\Steam"), Path(r"C:\Program Files\Steam")):
        if guess.is_dir():
            roots.append(guess)
    return roots


def _steam_libraries() -> list[Path]:
    libs: list[Path] = []
    for root in _steam_roots():
        libs.append(root)
        vdf = root / "steamapps" / "libraryfolders.vdf"
        if not vdf.is_file():
            continue
        try:
            text = vdf.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for match in re.finditer(r'"path"\s+"([^"]+)"', text):
            raw = match.group(1).replace("\\\\", "\\")
            libs.append(Path(raw))
    return libs


def find_game_dir(explicit: str | None) -> Path:
    candidates: list[Path] = []
    if explicit:
        candidates.append(Path(explicit))
    env = os.environ.get("BF1_GAME_DIR")
    if env:
        candidates.append(Path(env))
    for lib in _steam_libraries():
        candidates.append(lib / "steamapps" / "common" / "Battlefield 1")
    candidates.append(Path(r"F:\Steam\steamapps\common\Battlefield 1"))

    seen: set[str] = set()
    for cand in candidates:
        key = str(cand).lower()
        if key in seen:
            continue
        seen.add(key)
        try:
            if (cand / DB_NAME).is_file() and (cand / "BF1OFFLINE.exe").is_file():
                return cand.resolve()
        except OSError:
            continue
    raise UnlockError(
        "未找到 Battlefield 1 离线游戏目录（需同时存在 BF1OFFLINE.exe 与 BF1Offline.db）。"
        "请用 --game-dir 指定游戏根目录。"
    )


# --------------------------------------------------------------------------- #
# 数据库
# --------------------------------------------------------------------------- #
def open_db(path: Path) -> sqlite3.Connection:
    if not path.is_file():
        raise UnlockError(f"数据库不存在：{path}")
    con = sqlite3.connect(str(path), timeout=10)
    con.row_factory = sqlite3.Row
    tables = {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    missing = EXPECTED_TABLES - tables
    if missing:
        con.close()
        raise UnlockError(f"数据库结构不匹配，缺少表：{sorted(missing)}")
    check = con.execute("PRAGMA integrity_check").fetchone()[0]
    if check != "ok":
        con.close()
        raise UnlockError(f"数据库完整性校验失败：{check}")
    return con


def current_identity(con: sqlite3.Connection) -> str:
    row = con.execute("SELECT value FROM settings WHERE key='last_account'").fetchone()
    if row and str(row[0]).strip():
        return str(row[0]).strip()
    row = con.execute("SELECT identity FROM accounts ORDER BY identity LIMIT 1").fetchone()
    if row and str(row[0]).strip():
        return str(row[0]).strip()
    raise UnlockError("数据库中没有可用的离线账号（settings.last_account / accounts 均为空）。")


def stat_value(con: sqlite3.Connection, identity: str, name: str) -> float | None:
    row = con.execute(
        "SELECT bits FROM native_stats WHERE identity=? AND name=?", (identity, name)
    ).fetchone()
    return None if row is None else f32_from_bits(row[0])


def rank_at_xp(xp: float) -> int:
    """按游戏内置 ranks 表把累计 XP 换算为军衔（只读展示用）。"""
    rank = 0
    for number, needed in enumerate(RANK_XP_TABLE):
        if needed <= xp:
            rank = number
        else:
            break
    return rank


def kit_step_plan(kit_max: int) -> dict[str, float]:
    return {kit: float(kit_max * KIT_STEPS[kit]) for kit in KIT_ORDER}


def planned_stat_changes(
    con: sqlite3.Connection, identity: str, max_rank: int, kit_max: int
) -> list[dict[str, Any]]:
    if not 1 <= max_rank <= DEFAULT_MAX_RANK:
        raise UnlockError(f"--rank 必须在 1..{DEFAULT_MAX_RANK} 之间。")
    if not 0 <= kit_max <= DEFAULT_KIT_MAX:
        raise UnlockError(f"--kit-rank 必须在 0..{DEFAULT_KIT_MAX} 之间。")
    rank_xp = float(RANK_XP_TABLE[max_rank])
    desired: dict[str, float] = {
        "sc_rank": rank_xp,
        "rank": float(max_rank),
        "premium_rank": float(max_rank),
    }
    for kit, xp in kit_step_plan(kit_max).items():
        desired[f"sc_{kit}"] = xp
        desired[f"kr_{kit}_00"] = float(kit_max)
        desired[f"kr_{kit}_01"] = xp
        desired[f"kr_{kit}_02"] = xp
    changes: list[dict[str, Any]] = []
    for name, value in desired.items():
        old = stat_value(con, identity, name)
        newbits = bits_from_f32(value)
        if old is None:
            changes.append({"name": name, "old": None, "new": value, "action": "insert"})
        elif bits_from_f32(old) != newbits:
            changes.append({"name": name, "old": old, "new": value, "action": "update"})
    return changes


def planned_award_rows(
    con: sqlite3.Connection, identity: str, kit_max: int
) -> list[tuple[str, int]]:
    rows: list[tuple[str, int]] = []
    for kit in KIT_ORDER:
        code = f"kr_{kit}"
        existing = con.execute(
            "SELECT native_total FROM awards WHERE identity=? AND round_id=? AND code=?",
            (identity, AWARD_ROUND_MARKER, code),
        ).fetchone()
        if existing is None or int(existing[0]) != kit_max:
            rows.append((code, kit_max))
    return rows


# --------------------------------------------------------------------------- #
# config.txt
# --------------------------------------------------------------------------- #
def ensure_unlock_all(config_path: Path, dry_run: bool = False) -> tuple[bool, str]:
    """确保 [Player] 段存在 `UnlockAll = 1`；返回 (是否改动, 说明)。"""
    if not config_path.is_file():
        text = "[Player]\nUnlockAll = 1\n"
        if not dry_run:
            config_path.write_text(text, encoding="utf-8", newline="\r\n")
        return True, "新建 config.txt 并写入 [Player] UnlockAll = 1"
    raw = config_path.read_bytes()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        text = raw.decode("gbk", errors="replace")
    lines = text.splitlines(keepends=True)
    eol = "\r\n" if b"\r\n" in raw else "\n"

    player_start = None
    for idx, line in enumerate(lines):
        if line.strip().lower() == "[player]":
            player_start = idx
            break
    if player_start is None:
        if lines and not lines[-1].endswith(("\n", "\r")):
            lines[-1] += eol
        lines.append(eol + f"[Player]{eol}UnlockAll = 1{eol}")
        new_text = "".join(lines)
        if not dry_run:
            config_path.write_bytes(new_text.encode("utf-8"))
        return True, "新增 [Player] 段并写入 UnlockAll = 1"

    # 在 [Player] 段内查找 / 插入
    section_end = len(lines)
    for idx in range(player_start + 1, len(lines)):
        stripped = lines[idx].strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            section_end = idx
            break
    for idx in range(player_start + 1, section_end):
        if re.match(r"\s*unlockall\s*=", lines[idx], re.IGNORECASE):
            current = lines[idx].split("=", 1)[1].strip()
            if current == "1":
                return False, "[Player] UnlockAll 已为 1，无需修改"
            lines[idx] = f"UnlockAll = 1{eol}"
            if not dry_run:
                config_path.write_bytes("".join(lines).encode("utf-8"))
            return True, f"[Player] UnlockAll {current or '(空)'} -> 1"
    lines.insert(player_start + 1, f"UnlockAll = 1{eol}")
    if not dry_run:
        config_path.write_bytes("".join(lines).encode("utf-8"))
    return True, "在 [Player] 段写入 UnlockAll = 1"


# --------------------------------------------------------------------------- #
# 备份 / 还原
# --------------------------------------------------------------------------- #
def _backup_dir(game_dir: Path) -> Path:
    path = game_dir / BACKUP_DIR_NAME
    path.mkdir(parents=True, exist_ok=True)
    return path


def backup_files(game_dir: Path) -> dict[str, Any]:
    stamp = time.strftime("%Y%m%d-%H%M%S")
    bdir = _backup_dir(game_dir)
    db = game_dir / DB_NAME
    cfg = game_dir / CONFIG_NAME
    db_backup = bdir / f"{DB_NAME}.{stamp}.bak"
    shutil.copy2(db, db_backup)
    cfg_backup = None
    if cfg.is_file():
        cfg_backup = bdir / f"{CONFIG_NAME}.{stamp}.bak"
        shutil.copy2(cfg, cfg_backup)
    meta = {
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "game_dir": str(game_dir),
        "db": db_backup.name,
        "config": cfg_backup.name if cfg_backup else None,
    }
    (bdir / f"manifest_{stamp}.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return meta


def list_backups(game_dir: Path) -> list[dict[str, Any]]:
    bdir = game_dir / BACKUP_DIR_NAME
    if not bdir.is_dir():
        return []
    metas: list[dict[str, Any]] = []
    for path in sorted(bdir.glob("manifest_*.json"), reverse=True):
        try:
            meta = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        meta["_manifest"] = path.name
        meta["_stamp"] = path.stem.replace("manifest_", "")
        if (bdir / str(meta.get("db", ""))).is_file():
            metas.append(meta)
    if metas:
        return metas
    # 兼容手工/旧版留下的裸备份（无 manifest）：按时间倒序合成元数据
    for db_bak in sorted(bdir.glob(f"{DB_NAME}.*.bak"), reverse=True):
        stamp = db_bak.name[len(DB_NAME) + 1:-4]
        cfg_bak = bdir / f"{CONFIG_NAME}.{stamp}.bak"
        metas.append({
            "created_at": "",
            "game_dir": str(game_dir),
            "db": db_bak.name,
            "config": cfg_bak.name if cfg_bak.is_file() else None,
            "_manifest": None,
            "_stamp": stamp,
        })
    return metas


# --------------------------------------------------------------------------- #
# 主操作
# --------------------------------------------------------------------------- #
def cmd_status(args: argparse.Namespace) -> int:
    game_dir = find_game_dir(args.game_dir)
    con = open_db(game_dir / DB_NAME)
    try:
        identity = current_identity(con)
        name_row = con.execute("SELECT name FROM accounts WHERE identity=?", (identity,)).fetchone()
        name = name_row[0] if name_row else "?"
        xp = stat_value(con, identity, "sc_rank") or 0.0
        rank = stat_value(con, identity, "rank") or 0.0
        premium = stat_value(con, identity, "premium_rank") or 0.0
        print(f"游戏目录 : {game_dir}")
        print(f"离线账号 : {name}  (identity={identity})")
        print(f"总军衔   : rank={rank:.0f}  premium_rank={premium:.0f}  sc_rank={xp:,.0f} XP"
              f"  (按 XP 推算 rank {rank_at_xp(xp)})")
        print("兵种等级 :")
        for kit in KIT_ORDER:
            kr = stat_value(con, identity, f"kr_{kit}_00")
            kxp = stat_value(con, identity, f"sc_{kit}")
            step = KIT_STEPS[kit]
            left = int(kxp or 0) % step
            print(f"  - {kit:<8} kr_00={0 if kr is None else int(kr):<3}"
                  f" sc={0 if kxp is None else int(kxp):>9,}  进度 {left:,}/{step:,}")
        awards = con.execute(
            "SELECT COUNT(*) FROM awards WHERE identity=? AND code LIKE 'kr_%'", (identity,)
        ).fetchone()[0]
        print(f"兵种等级奖章行 : {awards} 条 (marker={AWARD_ROUND_MARKER})")
        cfg = game_dir / CONFIG_NAME
        if cfg.is_file():
            text = cfg.read_text(encoding="utf-8", errors="replace")
            match = re.search(r"(?im)^\s*unlockall\s*=\s*(\S+)", text)
            print(f"config UnlockAll : {match.group(1) if match else '(未显式设置，默认 1)'}")
        backups = list_backups(game_dir)
        print(f"可用备份 : {len(backups)} 份" + (f"（最新 {backups[0]['_stamp']}）" if backups else ""))
    finally:
        con.close()
    return 0


def cmd_apply(args: argparse.Namespace) -> int:
    if game_running():
        raise UnlockError(f"检测到 {PROCESS_NAME} 正在运行，请先完全退出游戏再执行。")
    game_dir = find_game_dir(args.game_dir)
    db_path = game_dir / DB_NAME
    con = open_db(db_path)
    try:
        identity = current_identity(con)
        stat_changes = planned_stat_changes(con, identity, args.rank, args.kit_rank)
        award_rows = planned_award_rows(con, identity, args.kit_rank)
        config_needed, config_desc = (False, "--no-config")
        if not args.no_config:
            config_needed, config_desc = ensure_unlock_all(game_dir / CONFIG_NAME, dry_run=True)

        print(f"游戏目录 : {game_dir}")
        print(f"离线账号 : identity={identity}")
        print(f"统计字段 : {len(stat_changes)} 项待更新")
        for change in stat_changes:
            old = "(缺失)" if change["old"] is None else f"{change['old']:.4g}"
            print(f"  {change['action']:<6} {change['name']:<20} {old} -> {change['new']:.4g}")
        print(f"奖章行   : {len(award_rows)} 条待写入")
        print(f"config   : {config_desc}")

        if args.dry_run:
            print("\n[dry-run] 未写入任何文件。")
            return 0

        meta = backup_files(game_dir)
        print(f"\n已备份: {meta['db']}" + (f" / {meta['config']}" if meta.get("config") else ""))

        with con:
            for change in stat_changes:
                newbits = bits_from_f32(change["new"])
                if change["action"] == "insert":
                    con.execute(
                        "INSERT INTO native_stats(identity,name,bits,storage,aggregation) VALUES(?,?,?,2,3)",
                        (identity, change["name"], newbits),
                    )
                else:
                    con.execute(
                        "UPDATE native_stats SET bits=? WHERE identity=? AND name=?",
                        (newbits, identity, change["name"]),
                    )
            for code, total in award_rows:
                con.execute("DELETE FROM awards WHERE identity=? AND round_id=? AND code=?",
                            (identity, AWARD_ROUND_MARKER, code))
                con.execute(
                    "INSERT INTO awards(identity,round_id,code,stamp,native_total,group_id,score) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (identity, AWARD_ROUND_MARKER, code, "0", total, 0, 0.0),
                )
        if not args.no_config:
            ensure_unlock_all(game_dir / CONFIG_NAME, dry_run=False)

        # 复核
        check = con.execute("PRAGMA integrity_check").fetchone()[0]
        if check != "ok":
            raise UnlockError(f"写入后完整性校验失败：{check}；请执行 restore 还原。")
        left = planned_stat_changes(con, identity, args.rank, args.kit_rank)
        if left:
            raise UnlockError(f"写入后仍有 {len(left)} 项未达目标，请检查数据库权限。")
        print("\n[OK] 大厅全解锁已写入。请启动游戏，在主页「士兵」页面确认 Rank 150 / 七兵种 50 级。")
    finally:
        con.close()
    return 0


def cmd_restore(args: argparse.Namespace) -> int:
    if game_running():
        raise UnlockError(f"检测到 {PROCESS_NAME} 正在运行，请先完全退出游戏再执行。")
    game_dir = find_game_dir(args.game_dir)
    backups = list_backups(game_dir)
    if not backups:
        raise UnlockError("没有可用备份。")
    meta = backups[0]
    bdir = game_dir / BACKUP_DIR_NAME
    print(f"将还原最新备份 {meta['_stamp']}：{meta['db']}"
          + (f" + {meta['config']}" if meta.get("config") else ""))
    print("注意：还原会用备份覆盖当前数据库，之后产生的战绩会丢失。")
    if not args.yes:
        answer = input("确认还原？输入 yes 继续：").strip().lower()
        if answer not in ("yes", "y"):
            print("已取消。")
            return 1
    shutil.copy2(bdir / meta["db"], game_dir / DB_NAME)
    if meta.get("config"):
        shutil.copy2(bdir / meta["config"], game_dir / CONFIG_NAME)
    print("[OK] 已还原。")
    return 0


# --------------------------------------------------------------------------- #
# 自检
# --------------------------------------------------------------------------- #
def _make_fixture_db(path: Path) -> None:
    con = sqlite3.connect(str(path))
    con.executescript(
        """
        CREATE TABLE accounts(identity TEXT PRIMARY KEY,name TEXT,baseline_kills INTEGER,
            baseline_deaths INTEGER,baseline_score INTEGER,baseline_seconds REAL,seeded INTEGER);
        CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT);
        CREATE TABLE native_stats(identity TEXT,name TEXT,bits INTEGER,storage INTEGER,
            aggregation INTEGER,PRIMARY KEY(identity,name));
        CREATE TABLE awards(identity TEXT NOT NULL,round_id TEXT NOT NULL,code TEXT NOT NULL,
            stamp TEXT NOT NULL,native_total INTEGER NOT NULL,group_id INTEGER NOT NULL,
            score REAL NOT NULL,PRIMARY KEY(identity,round_id,code,stamp,native_total));
        CREATE TABLE rounds(id TEXT PRIMARY KEY);
        CREATE TABLE round_stats(round_id TEXT,name TEXT,bits INTEGER,storage INTEGER);
        CREATE TABLE native_files(name TEXT PRIMARY KEY,modified INTEGER,bytes BLOB);
        """
    )
    con.execute("INSERT INTO accounts VALUES('42','Tester',0,0,0,0,1)")
    con.execute("INSERT INTO settings VALUES('last_account','42')")
    for name in ("sc_rank", "rank", "premium_rank", "kr_assault_00", "sc_assault"):
        con.execute("INSERT INTO native_stats VALUES('42',?,?,2,3)", (name, bits_from_f32(0.0)))
    con.commit()
    con.close()


def cmd_selftest(args: argparse.Namespace) -> int:
    with tempfile.TemporaryDirectory(prefix="bf1unlock_") as tmp:
        root = Path(tmp)
        (root / PROCESS_NAME).write_bytes(b"")
        _make_fixture_db(root / DB_NAME)
        (root / CONFIG_NAME).write_text("[Player]\nName = Tester\n", encoding="utf-8")
        con = open_db(root / DB_NAME)
        identity = current_identity(con)
        assert identity == "42"
        changes = planned_stat_changes(con, identity, DEFAULT_MAX_RANK, DEFAULT_KIT_MAX)
        assert any(c["name"] == "sc_rank" and c["new"] == MAX_RANK_XP for c in changes)
        assert any(c["name"] == "kr_cavalry_00" for c in changes)
        con.close()

        class A:
            game_dir = str(root)
            rank = DEFAULT_MAX_RANK
            kit_rank = DEFAULT_KIT_MAX
            no_config = False
            dry_run = False
            yes = True

        cmd_apply(A())  # type: ignore[arg-type]
        con = open_db(root / DB_NAME)
        assert stat_value(con, "42", "sc_rank") == MAX_RANK_XP
        assert stat_value(con, "42", "rank") == float(DEFAULT_MAX_RANK)
        for kit in KIT_ORDER:
            assert stat_value(con, "42", f"kr_{kit}_00") == float(DEFAULT_KIT_MAX)
            assert stat_value(con, "42", f"sc_{kit}") == float(DEFAULT_KIT_MAX * KIT_STEPS[kit])
        rows = con.execute(
            "SELECT COUNT(*) FROM awards WHERE code LIKE 'kr_%' AND native_total=50"
        ).fetchone()[0]
        assert rows == len(KIT_ORDER), rows
        con.close()
        cfg = (root / CONFIG_NAME).read_text(encoding="utf-8")
        assert re.search(r"(?im)^\s*unlockall\s*=\s*1\s*$", cfg), cfg
        # 幂等：再执行一次不应产生新变更
        con = open_db(root / DB_NAME)
        assert not planned_stat_changes(con, "42", DEFAULT_MAX_RANK, DEFAULT_KIT_MAX)
        assert not planned_award_rows(con, "42", DEFAULT_KIT_MAX)
        con.close()
        print("[OK] selftest passed")
    return 0


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="lobby_full_unlock.py",
        description="离线大厅全解锁：总军衔 150 + 七兵种 50 级 + UnlockAll。",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    for name, func, help_text in (
        ("status", cmd_status, "只读查看当前等级/解锁状态"),
        ("apply", cmd_apply, "写入满级与解锁（自动备份）"),
        ("restore", cmd_restore, "还原最新备份"),
        ("selftest", cmd_selftest, "内置自检（临时库）"),
    ):
        sp = sub.add_parser(name, help=help_text)
        sp.set_defaults(func=func)
        if name != "selftest":
            sp.add_argument("--game-dir", default=None, help="游戏根目录（默认自动探测）")
        if name == "apply":
            sp.add_argument("--rank", type=int, default=DEFAULT_MAX_RANK, help="目标总军衔（默认 150）")
            sp.add_argument("--kit-rank", type=int, default=DEFAULT_KIT_MAX, help="目标兵种等级（默认 50）")
            sp.add_argument("--no-config", action="store_true", help="不改写 config.txt")
            sp.add_argument("--dry-run", action="store_true", help="只显示计划，不写入")
        if name == "restore":
            sp.add_argument("--yes", action="store_true", help="跳过确认")
    return parser


def main(argv: Iterable[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except (AttributeError, ValueError):
            pass
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        return int(args.func(args))
    except UnlockError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 2
    except sqlite3.Error as exc:
        print(f"[ERROR] SQLite: {exc}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    sys.exit(main())
