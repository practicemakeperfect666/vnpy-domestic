@echo off
chcp 65001 >nul
title vnpy 监控后端 (web_backend :8000)
rem ============================================================
rem  监控后端一键启动：python -m web_backend
rem
rem  只提供只读接口 + WebSocket，和交易进程完全独立：
rem    - 交易进程没开，照样能查历史
rem    - 关掉它不影响交易
rem
rem  所有路径都用相对位置（以本文件所在目录为基准）：
rem    仓库根      = 本文件的上一级
rem    监控库      = 仓库根的同级目录 / monitor.db
rem    前端工程    = 仓库根的同级目录 / web-frontend（由 start_frontend.bat 用）
rem
rem  用法：
rem    双击，或在 cmd 里：  start_backend.bat [--port 8123]
rem  可用环境变量覆盖：
rem    MONITOR_DB_PATH   指定要读的监控库
rem    PYTHON            指定解释器
rem ============================================================
setlocal

rem ① 切到仓库根（本文件在 <仓库根>\scripts\）
cd /d "%~dp0.."

rem ② 规范化路径（去掉 ..，便于显示真实位置）
for %%i in ("%~dp0..") do set "REPO=%%~fi"
for %%i in ("%~dp0..\..") do set "DATA_DIR=%%~fi"
for %%i in ("%~dp0..\..\web-frontend") do set "FRONTEND=%%~fi"

rem ③ 找 Python：优先用本项目约定的 conda 环境（在用户目录下，不写死任何用户名）
set "PY=%USERPROFILE%\miniconda3\envs\vnpy\python.exe"
if not exist "%PY%" if defined CONDA_PREFIX if exist "%CONDA_PREFIX%\python.exe" set "PY=%CONDA_PREFIX%\python.exe"
if not exist "%PY%" set "PY=python"

rem ④ 监控库默认取"仓库根的同级目录"，和交易进程的默认落点一致
if "%MONITOR_DB_PATH%"=="" set "MONITOR_DB_PATH=%DATA_DIR%\monitor.db"

echo ============================================================
echo  [backend] python          : %PY%
echo  [backend] 仓库根          : %REPO%
echo  [backend] 监控库          : %MONITOR_DB_PATH%
echo  [backend] 前端工程        : %FRONTEND%
echo  [backend] 接口地址        : http://127.0.0.1:8000/
echo ============================================================
echo.
if not exist "%MONITOR_DB_PATH%" (
    echo  [backend] 提示：这个库还不存在，后端会新建空库（面板全空是正常的）。
    echo            先跑一次交易进程，或者用 start_backend.bat 前先确认路径。
    echo.
)

"%PY%" -m web_backend --host 127.0.0.1 --port 8000 %*

if errorlevel 1 (
    echo.
    echo  [backend] 启动失败，常见原因：
    echo    1. 依赖没装    : "%PY%" -m pip install -e .
    echo    2. 端口被占用  : start_backend.bat --port 8123
    echo    3. 库路径不对  : 确认 %MONITOR_DB_PATH% 存在且可写
    echo.
    pause
)
endlocal
