@echo off
rem Install required tools and google-colab-cli in WSL Ubuntu.
rem To use a non-default WSL distro, set LLM_COLAB_WSL_DISTRO, for example to Ubuntu-24.04.
setlocal
chcp 65001 >nul
set "DISTRO_OPT="
if defined LLM_COLAB_WSL_DISTRO set "DISTRO_OPT=-d %LLM_COLAB_WSL_DISTRO%"
title WSL Setup - colab-llm-server
wsl.exe %DISTRO_OPT% --cd "%~dp0." --exec bash -l ./setup-wsl.sh %*
echo.
pause
