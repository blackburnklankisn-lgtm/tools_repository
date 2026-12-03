@echo off
chcp 65001 >nul
setlocal

set "TOOL_DIR=%~dp0"
set "PY_EXE="

:: 1. Prefer packaged standalone EXE (no Python installation required on colleague PCs)
if exist "%TOOL_DIR%dist\ZCU_FBL_AutoTool\ZCU_FBL_AutoTool.exe" (
    start "" "%TOOL_DIR%dist\ZCU_FBL_AutoTool\ZCU_FBL_AutoTool.exe"
    exit /b 0
)

:: 2. Fallback to portable venv or system Python
if exist "%TOOL_DIR%venv\Scripts\python.exe" (
    set "PY_EXE=%TOOL_DIR%venv\Scripts\python.exe"
) else (
    for /f "delims=" %%i in ('where python 2^>nul') do (
        if not defined PY_EXE set "PY_EXE=%%i"
    )
)

if not defined PY_EXE (
    echo [ERROR] 未找到可用的 Python 环境或打包后的 EXE。
    echo 请先安装 Python 3.9+ 并执行: pip install -r "%TOOL_DIR%requirements.txt"
    pause
    exit /b 1
)

"%PY_EXE%" "%TOOL_DIR%main.py"
if errorlevel 1 (
    echo.
    echo [ERROR] 工具启动或运行异常退出，错误码: %errorlevel%
    echo 如提示缺少模块，请执行: "%PY_EXE%" -m pip install -r "%TOOL_DIR%requirements.txt"
    pause
)
