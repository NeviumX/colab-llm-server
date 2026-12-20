@echo off
rem Close the SSH tunnel, flush Google Drive, and delete the Colab runtime to stop billing.
rem To use a non-default WSL distro, set LLM_COLAB_WSL_DISTRO, for example to Ubuntu-24.04.
setlocal
chcp 65001 >nul
set "DISTRO_OPT="
if defined LLM_COLAB_WSL_DISTRO set "DISTRO_OPT=-d %LLM_COLAB_WSL_DISTRO%"
title Stop LLM Server on Colab
wsl.exe %DISTRO_OPT% --cd "%~dp0." --exec bash -l ./down.sh %*
echo.
pause
