@echo off
setlocal

title ELRS LoRa Detector GUI

set "SCRIPT_DIR=%~dp0"
set "PYTHON_EXE=%USERPROFILE%\radioconda\python.exe"
set "SCRIPT_FILE=%SCRIPT_DIR%elrs_lora_detector_gui_v4_2_2.py"
set "OUT_DIR=%SCRIPT_DIR%elrs_captures"

if not exist "%PYTHON_EXE%" (
    echo [ERROR] Не найден Python Radioconda:
    echo %PYTHON_EXE%
    echo.
    echo Установите Radioconda или поправьте путь в launch_windows.bat
    pause
    exit /b 1
)

if not exist "%SCRIPT_FILE%" (
    echo [ERROR] Не найден основной скрипт:
    echo %SCRIPT_FILE%
    pause
    exit /b 1
)

if not exist "%OUT_DIR%" mkdir "%OUT_DIR%"
cd /d "%SCRIPT_DIR%"

start "ELRS Detector GUI" "%PYTHON_EXE%" "%SCRIPT_FILE%" --preset fcc915 --gain 35 --rate 2e6 --out-dir "%OUT_DIR%" --save-preamble-only --preamble-symbols 6
exit /b 0
