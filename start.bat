@echo off
cd /d "%~dp0"
chcp 65001 >nul
setlocal EnableDelayedExpansion
title Celestia Userbot - Launcher

echo.
echo   * C E L E S T I A *
echo   Проверка окружения и запуск...
echo.

:: 1. Поиск установленного Python
set "PY_CMD="
py --version >nul 2>&1 && set "PY_CMD=py"
if not defined PY_CMD (
    python --version >nul 2>&1 && set "PY_CMD=python"
)

:: 2. Если Python не найден — установка через winget
if not defined PY_CMD (
    echo [!] Python не найден в системе.
    set /p "INSTALL_PY=Установить Python автоматически через winget? [Y/N]: "
    if /i "!INSTALL_PY!"=="Y" (
        echo [*] Установка Python 3.12...
        winget install -e --id Python.Python.3.12 --accept-package-agreements --accept-source-agreements
        if errorlevel 1 (
            echo [X] Не удалось установить автоматически. Скачайте с https://python.org
            pause
            exit /b 1
        )
        echo [OK] Python установлен! Перезапустите start.bat.
        pause
        exit /b 0
    ) else (
        echo [X] Без Python запуск невозможен.
        pause
        exit /b 1
    )
)

:: 3. Виртуальное окружение и зависимости
if not exist "venv\Scripts\python.exe" (
    echo [*] Создание виртуального окружения...
    %PY_CMD% -m venv venv
    if errorlevel 1 (
        echo [X] Ошибка создания venv.
        pause
        exit /b 1
    )
    echo [*] Установка зависимостей...
    venv\Scripts\python.exe -m pip install --upgrade pip --quiet
    venv\Scripts\python.exe -m pip install -r requirements.txt
    if errorlevel 1 (
        echo [X] Ошибка установки библиотек.
        pause
        exit /b 1
    )
    echo [OK] Зависимости установлены!
)

:: 4. Первоначальная настройка .env
if not exist ".env" (
    echo ========================================================
    echo   ПЕРВОНАЧАЛЬНАЯ НАСТРОЙКА CELESTIA
    echo   Получите API_ID и API_HASH на: https://telegram.org
    echo ========================================================
    set /p "INPUT_API_ID=Введите API_ID: "
    set /p "INPUT_API_HASH=Введите API_HASH: "
    if "!INPUT_API_ID!"=="" (
        echo [X] API_ID не может быть пустым!
        pause
        exit /b 1
    )
    (
        echo API_ID=!INPUT_API_ID!
        echo API_HASH=!INPUT_API_HASH!
        echo BOT_TOKEN=
        echo SESSION_STRING=
    ) > .env
    echo [OK] Файл .env создан!
)

:: 5. Запуск юзербота
echo [*] Запуск Celestia...
echo.
venv\Scripts\python.exe main.py

echo.
pause
