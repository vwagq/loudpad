@echo off
rem Launches the VB-CABLE setup (x64) with administrator rights (UAC prompt).
powershell -NoProfile -ExecutionPolicy Bypass -Command "Start-Process -FilePath '%~dp0VBCABLE_Setup_x64.exe' -Verb RunAs"
