@echo off
setlocal

title Install Radioconda packages for ELRS Detector

set "CONDA_EXE=%USERPROFILE%\radioconda\Scripts\conda.exe"

if not exist "%CONDA_EXE%" (
    echo [ERROR] Не найден conda.exe:
    echo %CONDA_EXE%
    echo.
    echo Установите Radioconda или поправьте путь в install_radioconda_packages.bat
    pause
    exit /b 1
)

call "%CONDA_EXE%" install -c conda-forge gnuradio gnuradio-osmosdr inspectrum numpy pyqt -y
if errorlevel 1 (
    echo.
    echo [ERROR] Установка завершилась с ошибкой.
    pause
    exit /b 1
)

echo.
echo [OK] Пакеты установлены.
pause
exit /b 0
