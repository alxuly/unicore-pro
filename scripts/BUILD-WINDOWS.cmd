@echo off
rem unicore pro for Windows: double-click to build the installer (see build-windows.ps1).
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0build-windows.ps1"
pause
