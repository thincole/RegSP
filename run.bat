@echo off
title Auto Login ^& Register Tool
cd /d "%~dp0"

:: Kiem tra Python
python --version >nul 2>&1
if errorlevel 1 (
    echo [LOI] Khong tim thay Python. Vui long cai dat Python truoc.
    pause
    exit /b 1
)

:: Cai thu vien khi requirements.txt thay doi (so sanh hash)
set "REQ_HASH_FILE=.installed"
set "REQ_HASH="
for /f "usebackq delims=" %%h in (`powershell -NoProfile -Command "if (Test-Path 'requirements.txt') { (Get-FileHash requirements.txt -Algorithm MD5).Hash }"`) do set "REQ_HASH=%%h"
set "OLD_HASH="
if exist "%REQ_HASH_FILE%" set /p OLD_HASH=<%REQ_HASH_FILE%

if not exist "%REQ_HASH_FILE%" goto :install_deps
if not "%REQ_HASH%"=="%OLD_HASH%" goto :install_deps
goto :skip_deps

:install_deps
echo [INFO] Cai dat/cap nhat thu vien...
python -m pip install --disable-pip-version-check -r requirements.txt
if errorlevel 1 (
    echo [LOI] Cai dat thu vien that bai.
    pause
    exit /b 1
)
echo %REQ_HASH%> %REQ_HASH_FILE%
echo [INFO] Cai dat thu vien thanh cong!
goto :run_app

:skip_deps
echo [INFO] Thu vien khong doi - bo qua pip install.

:run_app

:: Chay phan mem
echo [INFO] Dang khoi dong phan mem...
python main.py
exit
