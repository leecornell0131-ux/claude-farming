@echo off
cd /d "%~dp0"
start "" pythonw board.py
timeout /t 2 >nul
start "" http://127.0.0.1:4330/
