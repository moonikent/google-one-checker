@echo off
chcp 65001 >nul
cd /d "%~dp0"
title Moonikent - Check Google One Plan
if exist "Moonikent - Check Google One Plan.exe" (
    start "" "Moonikent - Check Google One Plan.exe"
) else (
    python app.py
)
