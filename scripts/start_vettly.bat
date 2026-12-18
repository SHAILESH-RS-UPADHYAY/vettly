@echo off
chcp 65001 >nul
title Vettly
echo Vettly is starting on http://127.0.0.1:8766 and will open in your browser.
echo.

REM Free port 8766 in case an earlier run is still holding it
powershell -NoProfile -ExecutionPolicy Bypass -Command "Get-NetTCPConnection -LocalPort 8766 -State Listen -ErrorAction SilentlyContinue | Select-Object -ExpandProperty OwningProcess -Unique | ForEach-Object { Stop-Process -Id $_ -Force -ErrorAction SilentlyContinue }" >nul 2>&1

cd /d "%~dp0..\backend"
set AUTO_OPEN_BROWSER=1
set PYTHONUTF8=1

if exist "venv\Scripts\python.exe" (
    "venv\Scripts\python.exe" main.py
) else if exist "..\.venv\Scripts\python.exe" (
    "..\.venv\Scripts\python.exe" main.py
) else (
    python main.py
)
pause
