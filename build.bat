@echo off
setlocal
cd /d "%~dp0"

set "PY="
for /d %%D in ("%USERPROFILE%\.workbuddy\binaries\python\versions\*") do (
    if exist "%%D\python.exe" set "PY=%%D\python.exe"
)
if not defined PY set "PY=python"

"%PY%" -c "import sys" >nul 2>nul
if errorlevel 1 (
    echo.
    echo   Python not available.
    echo   Install Python 3.10+ and add it to PATH,
    echo   or run this file from the WorkBuddy terminal.
    echo.
    pause
    exit /b 1
)

"%PY%" build.py %*

echo.
pause
