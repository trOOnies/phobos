@echo off
rem Update Phobos to its latest version: double-click this file while Phobos is closed.
rem Your photos and albums, kept outside this folder, are never touched.
setlocal
title Update Phobos
rem It runs from a copy of itself: the update may replace this file, which confuses cmd.
if "%~1"=="from-copy" goto start
copy /y "%~f0" "%TEMP%\update-phobos.bat" >nul
if errorlevel 1 goto no_copy
"%TEMP%\update-phobos.bat" from-copy "%~dp0."

:start
cd /d "%~2" 2>nul
if errorlevel 1 goto bad_folder

tasklist /fi "imagename eq phobos-web.exe" 2>nul | find /i "phobos-web.exe" >nul
if not errorlevel 1 goto running
where git >nul 2>nul
if errorlevel 1 goto no_git

echo Getting the latest version of Phobos...
echo.
git pull --ff-only
if errorlevel 1 goto pull_failed
echo.
if not exist ".venv\Scripts\python.exe" goto not_installed
echo Installing what it needs...
".venv\Scripts\python.exe" -m pip install --disable-pip-version-check -e ".[web]"
if errorlevel 1 goto install_failed
echo.
echo Phobos is up to date. Double-click "Start Phobos.bat" to use it.
echo.
pause
exit /b

:no_copy
echo Phobos could not be updated: a temporary file could not be written in
echo %TEMP%
echo.
pause
exit /b 1

:bad_folder
echo Phobos can't be updated from this folder:
echo.
echo     %~2
echo.
echo This file is for a copy of Phobos in a normal Windows folder. To update one inside WSL,
echo run "git pull" and "make install" there.
echo.
pause
exit /b 1

:running
echo Phobos is running: close it first with the door, at the top right, then
echo double-click "Update Phobos.bat" again.
echo.
pause
exit /b 1

:no_git
echo Updating Phobos needs Git, which isn't installed. To install it, open PowerShell and run:
echo.
echo     winget install Git.Git
echo.
echo Then double-click "Update Phobos.bat" again.
echo.
pause
exit /b 1

:pull_failed
echo.
echo Phobos could not be updated: see the messages above. Check that you are connected to
echo the internet. If it says that local changes would be overwritten, a file of Phobos
echo itself was changed (your photos and albums, kept outside this folder, never are).
echo.
pause
exit /b 1

:not_installed
echo Phobos is up to date. Double-click "Start Phobos.bat" to install it and use it.
echo.
pause
exit /b

:install_failed
echo.
echo What Phobos needs could not be installed: see the messages above, and try again.
echo.
pause
exit /b 1
