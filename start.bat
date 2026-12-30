@echo off
chcp 65001 >nul
cd /d "%~dp0"
title Doujinshi Viewer
echo Starting Doujinshi Viewer ...
echo Close this window or press Ctrl+C to stop it.
if exist ".venv\Scripts\python.exe" (
  ".venv\Scripts\python.exe" viewer.py %*
) else (
  python viewer.py %*
)
echo.
echo Viewer stopped.
pause
