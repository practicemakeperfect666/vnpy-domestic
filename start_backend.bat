@echo off
chcp 65001 >nul
REM Standalone monitor backend - independent of run_cta.py.
REM Double-click this file, or run: start_backend.bat [--port 8123]
setlocal
cd /d "%~dp0."

if "%MONITOR_DB_PATH%"=="" set "MONITOR_DB_PATH=%USERPROFILE%\vnpy-data\monitor.db"
if "%PYTHON%"=="" set "PYTHON=python"

echo [web_backend] monitor.db = %MONITOR_DB_PATH%
echo [web_backend] python     = %PYTHON%
"%PYTHON%" -m web_backend --host 127.0.0.1 --port 8000 %*

if errorlevel 1 (
    echo.
    echo Startup failed. Common causes:
    echo   1. dependencies missing : pip install -e .
    echo   2. package not found    : run from this folder, or pip install -e . in the vnpy env
    echo   3. port already in use  : start_backend.bat --port 8123
    pause
)
endlocal
