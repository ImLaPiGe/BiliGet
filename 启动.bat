@echo off
rem ==========================================================
rem  BiliGet desktop launcher
rem  This file MUST stay pure ASCII (cmd.exe parses .bat by
rem  byte offset; UTF-8 Chinese breaks command parsing).
rem ==========================================================
setlocal
cd /d "%~dp0"

set "PYW=%~dp0.venv\Scripts\pythonw.exe"
set "PY=%~dp0.venv\Scripts\python.exe"

if not exist "%PY%" (
    echo [1/2] Creating Python virtual environment ...
    python -m venv --system-site-packages .venv
    if errorlevel 1 goto :nopython
)

"%PY%" -c "import PySide6, yt_dlp, requests" >nul 2>&1
if errorlevel 1 (
    echo [2/2] Installing requirements ...
    "%PY%" -m pip install --disable-pip-version-check -q -r "%~dp0requirements.txt"
    "%PY%" -c "import PySide6, yt_dlp, requests" >nul 2>&1
    if errorlevel 1 goto :nodeps
)

if exist "%PYW%" (
    start "" "%PYW%" "%~dp0bili_gui.py"
) else (
    start "" "%PY%" "%~dp0bili_gui.py"
)
exit /b 0

:nopython
echo.
echo [ERROR] python not found in PATH. Install Python 3.9+ first.
echo.
pause
exit /b 1

:nodeps
echo.
echo [ERROR] Dependency install failed. Run manually:
echo   .venv\Scripts\python.exe -m pip install -r requirements.txt
echo.
pause
exit /b 1
