@echo off
cd /d "%~dp0"
echo http://127.0.0.1:8766/
python main.py
if errorlevel 1 pause
