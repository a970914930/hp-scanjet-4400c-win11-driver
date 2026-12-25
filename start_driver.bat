@echo off
title HP ScanJet 4400c eSCL Driver (Manual Debug Mode)
cd /d "%~dp0"
"%~dp0runtime\python.exe" "%~dp0hp4400c_escl.py" --host 0.0.0.0 --port 9801 --https-port 9901
pause
