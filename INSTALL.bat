@echo off
setlocal
cd /d "%~dp0"
chcp 65001 >nul
set PYTHONUTF8=1
title Quant Toolbox - INSTALL

echo ==================================================
echo   Quant Toolbox - first-time setup
echo ==================================================
echo.

set "PY="
py -3 -c "import sys; sys.exit(0 if sys.version_info>=(3,9) else 1)" >nul 2>nul
if not errorlevel 1 set "PY=py -3"
if defined PY goto found
python -c "import sys; sys.exit(0 if sys.version_info>=(3,9) else 1)" >nul 2>nul
if not errorlevel 1 set "PY=python"
if defined PY goto found
goto nopython

:found
echo Python found: %PY%
echo.
%PY% app\setup_env.py
if errorlevel 1 goto fail
echo.
echo ==================================================
echo   Done. From now on just double-click START.bat
echo ==================================================
pause
exit /b 0

:nopython
echo [!] Python 3.9 or newer was not found on this computer.
echo     Python is the free program that runs these tools. One-time install.
echo.
where winget >nul 2>nul
if errorlevel 1 goto manual
set /p ANS=Install Python 3.12 automatically with winget now? (Y/N): 
if /i not "%ANS%"=="Y" goto manual
winget install -e --id Python.Python.3.12 --accept-package-agreements --accept-source-agreements
echo.
echo If the installation succeeded: CLOSE this window, then double-click INSTALL.bat again.
echo.
pause
exit /b 0

:manual
echo A Chinese step-by-step guide will open now: PYTHON_INSTALL_zh.txt
echo Install Python from https://www.python.org/downloads/windows/
echo IMPORTANT: tick "Add python.exe to PATH" in the installer.
echo Then double-click INSTALL.bat again.
start "" notepad "%~dp0PYTHON_INSTALL_zh.txt"
start "" "https://www.python.org/downloads/windows/"
echo.
pause
exit /b 1

:fail
echo.
echo [!] Setup did not finish. Please read the messages above, or see README.txt (FAQ).
echo.
pause
exit /b 1
