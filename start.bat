@echo off
rem Create a Colab runtime, start llama-server, forward the port and open the WebUI.
rem Keep this window open while using the API. It holds the SSH tunnel.
rem To use a non-default WSL distro, set LLM_COLAB_WSL_DISTRO, for example to Ubuntu-24.04.
setlocal
chcp 65001 >nul
set "DISTRO_OPT="
if defined LLM_COLAB_WSL_DISTRO set "DISTRO_OPT=-d %LLM_COLAB_WSL_DISTRO%"
title LLM Server on Colab
wsl.exe %DISTRO_OPT% --cd "%~dp0." --exec bash -l ./up.sh %*
echo.
pause
