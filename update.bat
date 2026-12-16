@echo off
chcp 65001 > nul
title Reg Muse Acc - Cap Nhat Phien Ban Moi Nhat
cd /d "%~dp0"

:: Bo sung Git vao PATH neu chua co
where git >nul 2>nul
if %errorlevel% neq 0 (
    if exist "C:\Program Files\Git\cmd\git.exe" (
        set "PATH=C:\Program Files\Git\cmd;%PATH%"
    ) else if exist "%LOCALAPPDATA%\Programs\Git\cmd\git.exe" (
        set "PATH=%LOCALAPPDATA%\Programs\Git\cmd;%PATH%"
    ) else if exist "C:\Program Files (x86)\Git\cmd\git.exe" (
        set "PATH=C:\Program Files (x86)\Git\cmd;%PATH%"
    ) else if exist "C:\Git\cmd\git.exe" (
        set "PATH=C:\Git\cmd;%PATH%"
    )
)

:: Tim Python tren he thong
set "PY_CMD="
set "PY_ARGS="
where python >nul 2>nul
if %errorlevel% equ 0 (
    set "PY_CMD=python"
) else (
    if exist "%LOCALAPPDATA%\Programs\Python\Python312\python.exe" (
        set "PY_CMD=%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
    ) else if exist "%LOCALAPPDATA%\Programs\Python\Python313\python.exe" (
        set "PY_CMD=%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
    ) else if exist "%LOCALAPPDATA%\Programs\Python\Python310\python.exe" (
        set "PY_CMD=%LOCALAPPDATA%\Programs\Python\Python310\python.exe"
    ) else if exist "C:\Python312\python.exe" (
        set "PY_CMD=C:\Python312\python.exe"
    ) else (
        where py >nul 2>nul
        if %errorlevel% equ 0 (
            set "PY_CMD=py"
            set "PY_ARGS=-3"
        )
    )
)

if "%PY_CMD%"=="" (
    echo ====================================================================
    echo [LOI] Khong tim thay Python tren he thong!
    echo Vui long cai dat Python 3.10 tro len va chay Cai_Dat.bat truoc.
    echo ====================================================================
    echo.
    pause
    exit /b 1
)

echo [*] Thu muc hoat dong: %CD%
echo [*] Dang kiem tra cap nhat tu GitHub...
echo.

"%PY_CMD%" %PY_ARGS% "%~dp0tools\update_app.py" %*

if %errorlevel% neq 0 (
    echo.
    echo [THONG BAO] Tien trinh cap nhat dung voi ma loi %errorlevel%.
)

echo.
pause
