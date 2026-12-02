@echo off
chcp 65001 >nul
title Fluidificator - mesure de la vitesse
cd /d "%~dp0"
set "PY="
py -3 -c "import sys; sys.exit(0 if sys.version_info >= (3, 8) else 1)" >nul 2>nul && set "PY=py -3"
if not defined PY python -c "import sys; sys.exit(0 if sys.version_info >= (3, 8) else 1)" >nul 2>nul && set "PY=python"
if not defined PY for /d %%D in ("%LOCALAPPDATA%\Programs\Python\Python3*") do if exist "%%D\python.exe" set "PY="%%D\python.exe""
if not defined PY for /d %%D in ("%LOCALAPPDATA%\Python\pythoncore-3*") do if exist "%%D\python.exe" set "PY="%%D\python.exe""
if not defined PY (
  echo   Python 3 est introuvable : lancez d'abord "Lancer le Fluidificator.bat".
  pause
  exit /b 1
)
echo.
echo   Mesure de la vitesse du Fluidificator sur ce PC (2 a 5 minutes, ne rien lancer d'autre)...
echo.
%PY% "fluidificator.py" --mesure
echo.
pause
