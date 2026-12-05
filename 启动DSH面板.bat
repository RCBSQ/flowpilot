@echo off
chcp 65001 >nul
for /f "usebackq tokens=1,* delims==" %%A in ("%~dp0.env") do (
  if /i "%%A"=="DEEPSEEK_API_KEY" set "DEEPSEEK_API_KEY=%%B"
)
set "FLOWPILOT_CONTROL_FILE=%~dp0data\control_token"
for %%I in ("%~dp0.") do set "FLOWPILOT_PROJECT=%%~fI"
set "FLOWPILOT_PYTHON=%~dp0.venv\Scripts\python.exe"
rem Run from the parent dir so DSH does not load the project .env layer
cd /d "%~dp0.."
"D:\Program Files\DST\dsh.cmd" --profile web
pause
