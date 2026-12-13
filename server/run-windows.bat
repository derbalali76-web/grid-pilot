@echo off
chcp 65001 >nul
title Grid Pilot Bot
cd /d "%~dp0"
if not exist firebase-key.json (
  echo [!] ضع ملف firebase-key.json داخل مجلد server ثم أعد التشغيل
  pause
  exit /b
)
if not exist venv (
  echo Installing... first run takes 1-2 minutes
  python -m venv venv
  venv\Scripts\python -m pip install --upgrade pip
  venv\Scripts\pip install -r requirements.txt
)
venv\Scripts\python bot.py
pause
