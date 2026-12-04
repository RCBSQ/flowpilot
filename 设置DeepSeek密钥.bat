@echo off
chcp 65001 >nul
cd /d "%~dp0"
.venv\Scripts\python.exe set_deepseek_key.py
pause
