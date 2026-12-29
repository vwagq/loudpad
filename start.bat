@echo off
cd /d "%~dp0"

rem In games / apps running as administrator global hotkeys work only if
rem LoudPad is elevated too, so re-run this script as administrator (UAC).
net session >nul 2>&1
if not errorlevel 1 goto :run

powershell -NoProfile -Command "try { Start-Process -FilePath '%~f0' -Verb RunAs -ErrorAction Stop } catch { exit 1 }"
if not errorlevel 1 exit /b

:run
python -c "import PyQt6, sounddevice, numpy, soundfile, scipy" >nul 2>nul
if errorlevel 1 (
    echo Installing dependencies...
    python -m pip install -r requirements.txt
    if errorlevel 1 (
        echo.
        echo Failed to install dependencies. Check that Python is installed and added to PATH.
        pause
        exit /b 1
    )
)

where pythonw >nul 2>nul
if %errorlevel%==0 (
    start "" pythonw "loudpad.py"
) else (
    start "" python "loudpad.py"
)
