@echo off
setlocal DisableDelayedExpansion

powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0start.ps1" %*
set "launchExit=%errorlevel%"
if not "%launchExit%"=="0" (
    echo Startup failed with exit code %launchExit%. See the error above.
    echo Press any key to continue.
    pause >nul
)
exit /b %launchExit%
