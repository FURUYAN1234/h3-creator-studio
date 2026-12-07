@echo off
setlocal
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\windows-launch.ps1" -Mode Setup %*
set "RC=%ERRORLEVEL%"
endlocal & exit /b %RC%
