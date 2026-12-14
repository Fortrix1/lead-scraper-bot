@echo off
setlocal
rem ============================================================
rem  Lead Scraper Bot — local worker starter (Windows)
rem  Double-click safe: always uses THIS folder as the project root.
rem  Usage:   start_local.bat           -> check setup, then start worker
rem           start_local.bat --check   -> check setup only
rem ============================================================
cd /d "%~dp0"

where python >nul 2>nul
if errorlevel 1 (
    echo [ERROR] Python not found. Install Python 3.11+ from https://python.org
    echo         and tick "Add python.exe to PATH".
    pause
    exit /b 1
)

rem Make sure python-dotenv is available so .env files load
python -c "import dotenv" 2>nul
if errorlevel 1 (
    echo Installing python-dotenv...
    python -m pip install python-dotenv
)

echo --- Step 1/2: validating setup ---
python maps_daemon.py --check
if errorlevel 1 (
    echo.
    echo [ERROR] Setup is incomplete. Fix the items listed above ^(see SETUP_LOCAL.md^),
    echo         then run this file again.
    pause
    exit /b 1
)

if /i "%~1"=="--check" (
    echo.
    echo Setup check passed. Run start_local.bat without arguments to start the worker.
    pause
    exit /b 0
)

echo.
echo --- Step 2/2: starting local worker (loop mode) ---
echo Jobs queued from Telegram while this window is open will run on this PC.
echo Press Ctrl+C to stop.
set RUN_MODE=loop
python maps_daemon.py
pause
