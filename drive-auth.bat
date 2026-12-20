@echo off
rem Authorize or revoke Google Drive API (read-only) using your Desktop OAuth client JSON.
rem To use a non-default WSL distro, set LLM_COLAB_WSL_DISTRO, for example to Ubuntu-24.04.
setlocal
chcp 65001 >nul
set "DISTRO_OPT="
if defined LLM_COLAB_WSL_DISTRO set "DISTRO_OPT=-d %LLM_COLAB_WSL_DISTRO%"
title Drive API Auth - colab-llm-server
wsl.exe %DISTRO_OPT% --cd "%~dp0." --exec bash -l ./drive-auth.sh %*
echo.
pause
