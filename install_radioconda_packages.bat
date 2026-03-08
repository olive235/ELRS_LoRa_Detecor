@echo off
setlocal
call "%USERPROFILE%\radioconda\Scripts\conda.exe" install -c conda-forge gnuradio gnuradio-osmosdr inspectrum numpy pyqt -y
endlocal
