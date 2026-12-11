@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

where py >nul 2>nul
if errorlevel 1 (
    echo [!] Python 3.10+ not found. Install Python or use: py -3 scripts\lobby_full_unlock.py
    pause
    exit /b 1
)

echo ============================================================
echo  BF1 Offline Lobby Full Unlock (Rank 150 + Kit Rank 50)
echo ============================================================
echo.
py -3 scripts\lobby_full_unlock.py status
echo.
echo [1] Apply full unlock   [2] Restore latest backup   [3] Exit
set /p choice=Choose [1/2/3]:
if "%choice%"=="1" py -3 scripts\lobby_full_unlock.py apply
if "%choice%"=="2" py -3 scripts\lobby_full_unlock.py restore
if "%choice%"=="3" exit /b 0
echo.
pause
