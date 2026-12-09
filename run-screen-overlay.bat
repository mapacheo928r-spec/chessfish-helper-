@echo off
setlocal
cd /d "%~dp0screen"
where python >nul 2>nul
if errorlevel 1 (
  echo python not found in PATH
  pause
  exit /b 1
)
python overlay.py
pause
