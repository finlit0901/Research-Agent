@echo off
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0start-studio.ps1" -EnableExecution -Restart
if errorlevel 1 pause
