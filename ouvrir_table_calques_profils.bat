@echo off
REM Ancien lanceur conserve. Le nom de l'application est maintenant Anthony Intra.
cd /d "%~dp0"
where pythonw >nul 2>nul
if %errorlevel%==0 (
  start "" pythonw "%~dp0layers_profiles_desktop.py"
) else (
  start "" python "%~dp0layers_profiles_desktop.py"
)
