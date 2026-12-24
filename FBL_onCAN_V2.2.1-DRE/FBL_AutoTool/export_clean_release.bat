@echo off
chcp 65001 >nul
setlocal

:: 导出干净的分发目录（剔除本机历史 config.json / esk_backups / logs / Report / 源码缓存），
:: 直接打包发送给同事即可零配置使用。
set "TOOL_DIR=%~dp0"
for %%I in ("%TOOL_DIR%..") do set "FBL_DIR=%%~fI"
for %%I in ("%FBL_DIR%\..") do set "PARENT_DIR=%%~fI"
set "OUT_DIR=%PARENT_DIR%\FBL_onCAN_V2.2.1_Release"

if not exist "%TOOL_DIR%dist\ZCU_FBL_AutoTool\ZCU_FBL_AutoTool.exe" (
    echo [ERROR] 尚未找到打包好的 ZCU_FBL_AutoTool.exe，请先双击 build_exe.bat 完成打包！
    pause
    exit /b 1
)

echo 正在导出干净分发目录至: "%OUT_DIR%" ...
if exist "%OUT_DIR%" rmdir /s /q "%OUT_DIR%"
mkdir "%OUT_DIR%"

:: 复制客户原版 FBL 工程文件（排除历史 Report）
robocopy "%FBL_DIR%" "%OUT_DIR%" /E /XD "Report" "FBL_AutoTool" ".git" >nul
mkdir "%OUT_DIR%\Report"

:: 复制精简后的 FBL_AutoTool（仅含 EXE、启动脚本、使用指南与空 data 目录）
mkdir "%OUT_DIR%\FBL_AutoTool\data\esk_backups"
mkdir "%OUT_DIR%\FBL_AutoTool\data\logs"
robocopy "%TOOL_DIR%dist\ZCU_FBL_AutoTool" "%OUT_DIR%\FBL_AutoTool\dist\ZCU_FBL_AutoTool" /E >nul
copy /y "%TOOL_DIR%start_fbl_tool.bat" "%OUT_DIR%\FBL_AutoTool\" >nul
copy /y "%TOOL_DIR%ZCU_FBL一键刷写工具使用指南.md" "%OUT_DIR%\FBL_AutoTool\" >nul
copy /y "%TOOL_DIR%README.md" "%OUT_DIR%\FBL_AutoTool\" >nul

echo.
echo 干净分发目录导出完成: "%OUT_DIR%"
echo 请直接压缩此文件夹发给同事即可（不含任何本机历史路径与测试日志）。
pause
