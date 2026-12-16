@echo off
title Cai dat Reg Muse Acc
cd /d "%~dp0"
echo === Cai thu vien Python ===
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
echo.
echo === Tai trinh duyet Chromium cho Playwright ===
python -m playwright install chromium
echo.
echo Xong. Mo Chay_Tool.bat de su dung.
pause
