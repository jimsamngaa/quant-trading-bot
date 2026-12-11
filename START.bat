@echo off
setlocal
cd /d "%~dp0"
chcp 65001 >nul
set PYTHONUTF8=1
title Quant Toolbox

if exist ".venv\Scripts\python.exe" goto run
echo The environment is not installed yet. Running INSTALL.bat first...
echo.
call INSTALL.bat
if not exist ".venv\Scripts\python.exe" exit /b 1

:run
".venv\Scripts\python.exe" app\launcher.py
if errorlevel 1 (
  echo.
  echo [!] The program exited with an error. See the messages above.
  pause
)
exit /b 0
