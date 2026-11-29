@echo off
rem DSA in-place updater launcher (spawned detached by the backend).
rem ASCII only: cmd.exe parses this file in the OEM code page.
setlocal
timeout /t 3 >nul 2>&1
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0update-dsa.ps1" -InstallDir "%~dp0..\.."
exit /b %ERRORLEVEL%
