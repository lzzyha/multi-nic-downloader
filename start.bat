@echo off
chcp 65001 >nul
cd /d "%~dp0"

where python >nul 2>nul
if errorlevel 1 (
  echo [ERROR] Python 3 not found. Install it from https://www.python.org/downloads/
  echo         Remember to tick "Add python.exe to PATH".
  pause
  exit /b 1
)

echo Starting Multi-NIC Downloader engine on http://127.0.0.1:8777/
start "" "http://127.0.0.1:8777/"
python server.py
pause
