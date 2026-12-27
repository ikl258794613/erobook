@echo off
cd /d "%~dp0"
title erobook
call python server.py
if errorlevel 1 pause
