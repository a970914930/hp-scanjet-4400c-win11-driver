@echo off
title HP ScanJet 4400c Driver Uninstaller
"%~dp0runtime\python.exe" "%~dp0uninstall_core.py"
if %errorlevel% neq 0 pause
