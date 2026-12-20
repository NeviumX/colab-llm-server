@echo off
rem Download a GGUF model to the Colab runtime (and optionally to Google Drive).
rem The window stays open only when an error occurs.
rem To use a non-default WSL distro, set LLM_COLAB_WSL_DISTRO, for example to Ubuntu-24.04.
setlocal
chcp 65001 >nul
set "DISTRO_OPT="
if defined LLM_COLAB_WSL_DISTRO set "DISTRO_OPT=-d %LLM_COLAB_WSL_DISTRO%"
title Model Download - colab-llm-server
wsl.exe %DISTRO_OPT% --cd "%~dp0." --exec bash -l ./model-download.sh %*
if errorlevel 1 (
    echo.
    pause
)
