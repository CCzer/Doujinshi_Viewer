@echo off
cd /d "%~dp0"
if not exist "data\library.sqlite3.port" (
  echo No Viewer found for the default database.
  exit /b 1
)
echo stop>"data\library.sqlite3.stop"
echo Stop requested for this Viewer.
