@echo off
chcp 65001 >nul
for /f "usebackq tokens=1,* delims==" %%A in ("%~dp0.env") do (
  if /i "%%A"=="DEEPSEEK_API_KEY" set "DEEPSEEK_API_KEY=%%B"
)
set "WECHAT_CONTROL_FILE=%~dp0data\control_token"
for %%I in ("%~dp0..") do set "WECHAT_PROJECT=%%~fI"
set "WECHAT_PYTHON=%~dp0.venv\Scripts\python.exe"
cd /d "%~dp0.."
"D:\Program Files\DST\dsh.cmd" --profile web
pause
