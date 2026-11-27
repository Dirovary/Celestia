@echo off
chcp 65001 >nul
title Celestia Userbot

if not exist "venv\Scripts\python.exe" (
    echo [Celestia] Создание виртуального окружения...
    python -m venv venv
    echo [Celestia] Установка зависимостей...
    venv\Scripts\python.exe -m pip install --upgrade pip
    venv\Scripts\python.exe -m pip install -r requirements.txt
)

if not exist ".env" (
    if exist ".env.example" (
        copy ".env.example" ".env" >nul
        echo [Celestia] Создан файл .env из шаблона. Заполните API_ID и API_HASH!
        pause
        exit /b
    )
)

venv\Scripts\python.exe main.py
pause
