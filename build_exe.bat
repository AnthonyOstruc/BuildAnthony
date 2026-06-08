@echo off
cd /d "%~dp0"
echo Construction de AnthonyIntra.exe (Anthony Intra uniquement)...
python -m PyInstaller anthony_intra.spec --noconfirm --distpath dist --workpath build_pyi
echo.
echo Termine. L'exe est dans : dist\AnthonyIntra\AnthonyIntra.exe
echo Pour associer les .kaboom a cet exe :
echo   python associer_kaboom.py "%~dp0dist\AnthonyIntra\AnthonyIntra.exe"
echo.
pause
