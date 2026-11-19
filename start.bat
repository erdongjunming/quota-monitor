@echo off
cd /d "%~dp0"
echo Starting quota-monitor on http://127.0.0.1:8866
"E:\py项目\python.exe" monitor.py
pause
