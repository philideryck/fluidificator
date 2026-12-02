@echo off
chcp 65001 >nul
title Fluidificator
cd /d "%~dp0"
set "PY="

rem 1) lanceur py (Python de python.org)
py -3 -c "import sys; sys.exit(0 if sys.version_info >= (3, 8) else 1)" >nul 2>nul && set "PY=py -3"
rem 2) python du PATH (l'alias du Microsoft Store, qui n'est pas un vrai Python, echoue a ce test)
if not defined PY python -c "import sys; sys.exit(0 if sys.version_info >= (3, 8) else 1)" >nul 2>nul && set "PY=python"
rem 3) installation utilisateur habituelle
if not defined PY for /d %%D in ("%LOCALAPPDATA%\Programs\Python\Python3*") do if exist "%%D\python.exe" set "PY="%%D\python.exe""
rem 4) gestionnaire d'installation Python (pythoncore)
if not defined PY for /d %%D in ("%LOCALAPPDATA%\Python\pythoncore-3*") do if exist "%%D\python.exe" set "PY="%%D\python.exe""

if not defined PY (
  echo.
  echo   Python 3 est introuvable : c'est lui qui fait tourner le Fluidificator.
  where winget >nul 2>nul || goto nopy
  choice /c ON /m "  L'installer automatiquement maintenant, environ 1 minute ? O = oui, N = non"
  if errorlevel 2 goto nopy
  winget install -e --id Python.Python.3.12 --scope user --accept-package-agreements --accept-source-agreements
  for /d %%D in ("%LOCALAPPDATA%\Programs\Python\Python3*") do if exist "%%D\python.exe" set "PY="%%D\python.exe""
)
if not defined PY goto nopy

echo.
echo   Fluidificator : la fenetre de l'appli va s'ouvrir (Chrome ou Edge).
echo   Laissez cette fenetre noire ouverte pendant l'utilisation ; bouton "Quitter" dans l'appli pour arreter.
echo   Au premier lancement, le moteur de calcul et FFmpeg s'installent seuls (1 a 2 minutes, connexion Internet).
echo.
%PY% "fluidificator.py"
if errorlevel 1 pause
exit /b 0

:nopy
echo.
echo   Pour installer Python :
echo     - dans PowerShell :  winget install Python.Python.3.12
echo     - ou sur www.python.org  (cocher "Add python.exe to PATH")
echo   puis relancez ce fichier.
echo.
pause
exit /b 1
