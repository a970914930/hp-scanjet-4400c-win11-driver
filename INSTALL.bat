@echo off
title HP ScanJet 4400c Driver Installer
"%~dp0runtime\python.exe" "%~dp0install_core.py"
if %errorlevel% neq 0 pause
