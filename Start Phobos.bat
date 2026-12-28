@echo off
rem Start Phobos: double-click this file. The first time, it also installs Phobos
rem (a minute or so). It then opens Phobos in the browser. Leave this window open while
rem you use Phobos: the door, at the top right, stops it and closes the window.
rem Anything after the name is passed on, e.g. "Start Phobos.bat" --port 8105
setlocal
title Phobos
cd /d "%~dp0" 2>nul
if errorlevel 1 goto bad_folder

where py >nul 2>nul
if errorlevel 1 goto no_python
py -3 -c "import sys; sys.exit(sys.version_info < (3, 10))" >nul 2>nul
if errorlevel 1 goto old_python

if exist ".venv\Scripts\phobos-web.exe" goto run
if /i "%~dp0"=="%USERPROFILE%\phobos\" goto photos_folder
echo Installing Phobos, only this first time. It takes a minute or so...
echo.
if exist ".venv\Scripts\python.exe" goto install
py -3 -m venv .venv
if errorlevel 1 goto failed
:install
".venv\Scripts\python.exe" -m pip install --disable-pip-version-check -e ".[web]"
if errorlevel 1 goto failed
echo.
echo Phobos is installed.
echo.

:run
".venv\Scripts\phobos-web.exe" --open %*
if errorlevel 1 pause
exit /b

:bad_folder
echo Phobos can't start from this folder:
echo.
echo     %~dp0
echo.
echo On Windows it needs its own copy in a normal folder, such as your user folder: a
echo network folder, or one inside WSL (\\wsl.localhost), won't do. See "Windows" in the README.
echo.
pause
exit /b 1

:photos_folder
echo This folder can't be the one of the app, as it is where Phobos keeps your photos:
echo.
echo     %~dp0
echo.
echo Rename it, for example to phobos-app, and double-click "Start Phobos.bat" in it again.
echo.
pause
exit /b 1

:no_python
echo Phobos needs Python, which isn't installed. To install it, open PowerShell and run:
echo.
echo     winget install Python.Python.3.13
echo.
echo or download it from https://www.python.org/downloads/ and, in its installer, tick
echo "Add python.exe to PATH". Then double-click "Start Phobos.bat" again.
echo.
pause
exit /b 1

:old_python
echo Phobos needs Python 3.10 or newer. To install a newer one, open PowerShell and run:
echo.
echo     winget install Python.Python.3.13
echo.
echo Then double-click "Start Phobos.bat" again.
echo.
pause
exit /b 1

:failed
echo.
echo Phobos could not be installed: see the messages above. Check that you are connected
echo to the internet and double-click "Start Phobos.bat" again.
echo.
pause
exit /b 1
