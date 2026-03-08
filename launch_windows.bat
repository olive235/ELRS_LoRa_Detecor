@echo off
setlocal

set "BASE=%USERPROFILE%\Downloads"
set "PYTHON_EXE=%USERPROFILE%\radioconda\python.exe"
set "SCRIPT=%~dp0elrs_lora_detector_gui_v5_4_2.py"
set "CONFIRM_SCRIPT=%~dp0lora_auto_confirm_v2.py"
set "OUTDIR=%~dp0elrs_captures"

title ELRS LoRa Detector v5.4.2

if not exist "%PYTHON_EXE%" (
    echo [ERROR] Не найден Python Radioconda:
    echo %PYTHON_EXE%
    pause
    exit /b 1
)

if not exist "%SCRIPT%" (
    echo [ERROR] Не найден файл:
    echo %SCRIPT%
    pause
    exit /b 1
)

if not exist "%CONFIRM_SCRIPT%" (
    echo [ERROR] Не найден helper-скрипт подтверждения:
    echo %CONFIRM_SCRIPT%
    pause
    exit /b 1
)

if not exist "%OUTDIR%" (
    mkdir "%OUTDIR%"
)

cd /d "%~dp0"

"%PYTHON_EXE%" "%SCRIPT%" --out-dir "%OUTDIR%" --save-preamble-only --preamble-symbols 6 --confirm-script "%CONFIRM_SCRIPT%"

if errorlevel 1 (
    echo.
    echo [ERROR] Программа завершилась с ошибкой.
    pause
    exit /b 1
)

endlocal
exit /b 0
