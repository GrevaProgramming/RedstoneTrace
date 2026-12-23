@echo off
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0build_mod.ps1" %*
exit /b %ERRORLEVEL%
