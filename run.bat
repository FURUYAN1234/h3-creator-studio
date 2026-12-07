@echo off
setlocal
if "%~1"=="" (
  powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\windows-launch.ps1" -Mode Run --open
) else (
  powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\windows-launch.ps1" -Mode Run %*
)
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" if not defined YUZU_STUDIO_NO_PAUSE pause
endlocal & exit /b %RC%
