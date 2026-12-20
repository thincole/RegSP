@echo off
chcp 65001 >nul
title CaptchaPro Local Solver Server - Port 8765
echo ============================================================
echo   CaptchaPro Local Solver Server
echo   OpenCV solver chay tai http://127.0.0.1:8765/solve
echo   De dung: Ctrl+C
echo ============================================================
echo.
python "E:\shopee-captcha-pro\local_solver_server.py"
if errorlevel 1 (
    echo.
    echo [LOI] Kiem tra:
    echo   - pip install opencv-python numpy
    echo   - File ton tai: E:\shopee-captcha-pro\local_solver_server.py
)
pause
