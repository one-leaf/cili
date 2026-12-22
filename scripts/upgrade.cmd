@echo off
chcp 65001 >nul 2>&1
title Cili Agent - Upgrade Tool

:: Check PowerShell (well-known path first; where fails when PATH is broken)
set "PS_EXE="
if exist "%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" set "PS_EXE=%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe"
if not defined PS_EXE for /f "delims=" %%i in ('where powershell 2^>nul') do if not defined PS_EXE set "PS_EXE=%%i"
if not defined PS_EXE (
    echo [error] PowerShell not found.
    pause
    exit /b 1
)

:: Pass control to PowerShell script, passing project root as argument
"%PS_EXE%" -ExecutionPolicy Bypass -NoProfile -File "%~dp0upgrade.ps1" -ProjectRoot "%~dp0.." %*

:: Pause on error
if %errorlevel% neq 0 (
    echo.
    echo [error] Upgrade exited with error code %errorlevel%
    pause
)

exit /b %errorlevel%
