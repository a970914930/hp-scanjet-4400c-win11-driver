@echo off
title HP ScanJet 4400c Scanner Test
cd /d "%~dp0"
"%~dp0runtime\python.exe" "%~dp0hp4400c_escl.py" --test
echo.
pause
