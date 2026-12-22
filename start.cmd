@echo off
title Cili Agent

:: Check Windows version first (before chcp 65001 - old systems may misbehave)
:: NOTE: This file must stay GBK-encoded. The Chinese text below is read at the
::       console's default codepage (cp936 on zh-CN Windows); saving as UTF-8
::       would garble it and break the cmd parser's line tracking.
for /f "tokens=4-6 delims=.[] " %%a in ('ver') do (set "_winver=%%a.%%b.%%c" & set "_winmajor=%%a")
if %_winmajor% lss 10 goto :unsupported
set "_winver=" & set "_winmajor="

chcp 65001 >nul 2>&1

:: Check PowerShell (well-known path first; where fails when PATH is broken)
set "PS_EXE="
if exist "%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" set "PS_EXE=%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe"
if not defined PS_EXE for /f "delims=" %%i in ('where powershell 2^>nul') do if not defined PS_EXE set "PS_EXE=%%i"
if not defined PS_EXE (
    echo [error] PowerShell not found.
    pause
    exit /b 1
)

:: Guard: refuse to run from inside a ZIP archive.
:: Explorer runs a double-clicked file by extracting ONLY that file to
:: %%TEMP%%, so start.ps1 is missing there and PowerShell fails with a
:: confusing -File error (exit -196608).
if not exist "%~dp0start.ps1" (
    echo [error] start.ps1 was not found next to start.cmd.
    echo         You probably double-clicked start.cmd inside a ZIP archive.
    echo         Extract the WHOLE package to a folder first, then run start.cmd there.
    pause
    exit /b 1
)

:: Pass all args to PowerShell script
"%PS_EXE%" -ExecutionPolicy Bypass -NoProfile -File "%~dp0start.ps1" %*

:: Pause on error
if %errorlevel% neq 0 (
    echo.
    echo [error] Cili Agent exited with error code %errorlevel%
    pause
)

exit /b %errorlevel%

:: Below Windows 10: not supported
:unsupported
chcp 936 >nul 2>&1
echo.
echo [error] 当前系统为 Windows %_winver%，不受支持。
echo         Cili Agent 需要 Windows 10 及以上版本。
echo.
pause
exit /b 1
