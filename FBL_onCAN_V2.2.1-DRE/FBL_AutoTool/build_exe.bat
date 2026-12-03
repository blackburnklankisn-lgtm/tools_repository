@echo off
chcp 65001 >nul
setlocal

set "TOOL_DIR=%~dp0"
cd /d "%TOOL_DIR%"

if exist "%TOOL_DIR%venv\Scripts\python.exe" (
    set "PY_EXE=%TOOL_DIR%venv\Scripts\python.exe"
) else (
    set "PY_EXE=python"
)

echo [1/2] 检查 PyInstaller...
"%PY_EXE%" -m PyInstaller --version >nul 2>&1
if errorlevel 1 (
    echo 未安装 PyInstaller，请先执行: "%PY_EXE%" -m pip install pyinstaller
    pause
    exit /b 1
)

echo [2/2] 正在打包独立发布版 ZCU_FBL_AutoTool.exe ...
"%PY_EXE%" -m PyInstaller ^
    --noconfirm ^
    --clean ^
    --windowed ^
    --name "ZCU_FBL_AutoTool" ^
    --collect-submodules "can.interfaces.vector" ^
    --copy-metadata "python-can" ^
    --hidden-import "win32com.client" ^
    --hidden-import "win32com.client.dynamic" ^
    --hidden-import "pythoncom" ^
    --hidden-import "pywintypes" ^
    --exclude-module "numpy" ^
    --exclude-module "scipy" ^
    --exclude-module "matplotlib" ^
    --exclude-module "pandas" ^
    --exclude-module "PIL" ^
    --exclude-module "pytest" ^
    main.py

if errorlevel 1 (
    echo [ERROR] 打包失败！
    pause
    exit /b 1
)

echo.
echo 打包完成！输出目录: "%TOOL_DIR%dist\ZCU_FBL_AutoTool\"
echo 释放给其他同事时，直接将整个 FBL_onCAN_V2.2.1-DRE 目录打包即可。
pause
