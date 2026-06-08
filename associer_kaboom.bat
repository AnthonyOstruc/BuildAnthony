@echo off
cd /d "%~dp0"
echo Association des fichiers .kaboom avec Anthony Intra...
python "%~dp0associer_kaboom.py" %*
echo.
pause
