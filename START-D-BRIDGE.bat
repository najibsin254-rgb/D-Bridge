@echo off
setlocal
cd /d "%~dp0"

echo ============================================
echo   D-Bridge - starting local bridge
echo ============================================
echo.

if not exist "venv\Scripts\python.exe" (
    echo [1/3] First run: creating Python environment...
    python -m venv venv
    if errorlevel 1 goto :nopython
    echo [2/3] Installing components ^(one time, needs internet^)...
    "venv\Scripts\python.exe" -m pip install --upgrade pip >nul 2>&1
    "venv\Scripts\python.exe" -m pip install -r requirements.txt
    if errorlevel 1 goto :failed
    echo [3/3] Setup complete.
    echo.
)

echo Starting D-Bridge. Keep this window OPEN while you trade.
echo.
"venv\Scripts\python.exe" d_bridge.py
goto :end

:nopython
echo.
echo ERROR: Python was not found on this computer.
echo.
echo Install Python 3.10 or newer from https://www.python.org/downloads/
echo IMPORTANT: tick "Add Python to PATH" during installation.
echo Then run this file again.
echo.
pause
exit /b 1

:failed
echo.
echo ERROR: Could not install components. Check your internet connection.
echo.
pause
exit /b 1

:end
echo.
echo D-Bridge has stopped.
pause
