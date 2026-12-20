@echo off
chcp 65001 >nul
title Thu thap data captcha - Giai tay

cd /d "E:\0-regSP"
set PYTHONIOENCODING=utf-8
python auto_collect.py --profile PH884 --count 100 --timeout 90

pause
