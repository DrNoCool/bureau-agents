@echo off
python "%~dp0bureau.py" --demarrer
timeout /t 2 /nobreak >nul
start "" "http://127.0.0.1:8765/bureau.html"
