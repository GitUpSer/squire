@echo off
title Reconnect Squire on WhatsApp
setlocal
set "squire_action="
if /i "%~1"=="--status" set "squire_action=--status"
wsl.exe --distribution Ubuntu --cd "%~dp0." --exec bash -lc "export PATH=~/.local/bin:$PATH; exec python3 infra/reconnect_whatsapp.py %squire_action%"
set "rc=%errorlevel%"
if not defined squire_action pause
exit /b %rc%
