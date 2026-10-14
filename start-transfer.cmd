@echo off
cd /d "%~dp0"
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0start-transfer.ps1" %*
exit /b %ERRORLEVEL%
