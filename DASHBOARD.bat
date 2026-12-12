@echo off
setlocal
cd /d "%~dp0"
chcp 65001 >nul
set PYTHONUTF8=1
title Quant Toolbox - Dashboard

if exist ".venv\Scripts\python.exe" goto run
echo The environment is not installed yet. Running INSTALL.bat first...
echo.
call INSTALL.bat
if not exist ".venv\Scripts\python.exe" exit /b 1

:run
echo Starting the dashboard. Your browser will open automatically.
echo Close this window to stop the dashboard.
echo.
".venv\Scripts\python.exe" app\dashboard.py
if errorlevel 1 (
  echo.
  echo [!] The dashboard stopped with an error. See the messages above.
  pause
)
exit /b 0
