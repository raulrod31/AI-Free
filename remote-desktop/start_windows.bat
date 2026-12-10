@echo off
setlocal
cd /d "%~dp0"

echo ==================================================
echo   MyDesk - Self-Hosted Browser Remote Desktop
echo ==================================================

where python >nul 2>nul
if errorlevel 1 (
    echo [ERROR] Python 3 is not installed or not in PATH.
    echo Download Python from https://www.python.org/downloads/
    pause
    exit /b 1
)

if not exist ".venv" (
    echo Creating Python virtual environment...
    python -m venv .venv
)

call ".venv\Scripts\activate.bat"

echo Installing / verifying dependencies...
pip install --quiet --upgrade pip
pip install --quiet -r requirements.txt

if not exist "config.json" (
    echo.
    echo First-time setup: create a strong password for remote access.
    python server.py set-password
    if errorlevel 1 (
        echo Setup cancelled.
        pause
        exit /b 1
    )
)

echo.
echo Starting MyDesk server on http://127.0.0.1:8765 ...
echo Press Ctrl+C to stop.
echo.
python server.py --host 127.0.0.1 --port 8765
pause
