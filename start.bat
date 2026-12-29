@echo off
cd /d "%~dp0"
chcp 65001 >nul
setlocal EnableDelayedExpansion
title Celestia Userbot - Launcher

echo.
echo   * C E L E S T I A *
echo   Проверка окружения и запуск...
echo.

set "MIN_VER=3.11"
set "VER_CHECK=import sys;sys.exit(0 if sys.version_info>=(3,11) else 1)"

:: --- 1. Поиск Python 3.11+ -----------------------------------------------
set "PY_CMD="
py -3 -c "%VER_CHECK%" >nul 2>&1
if not errorlevel 1 set "PY_CMD=py -3"

if not defined PY_CMD (
    python -c "%VER_CHECK%" >nul 2>&1
    if not errorlevel 1 set "PY_CMD=python"
)
if not defined PY_CMD (
    python3 -c "%VER_CHECK%" >nul 2>&1
    if not errorlevel 1 set "PY_CMD=python3"
)

:: --- 2. Установка через winget, если подходящего Python нет --------------
if not defined PY_CMD (
    echo [!] Python %MIN_VER%+ не найден.
    set /p "INSTALL_PY=Установить Python 3.12 через winget? [Y/N]: "
    if /i "!INSTALL_PY!"=="Y" (
        winget install -e --id Python.Python.3.12 --accept-package-agreements --accept-source-agreements
        if errorlevel 1 (
            echo [X] Автоустановка не удалась. Скачайте вручную: https://python.org
            pause
            exit /b 1
        )
        echo [OK] Python установлен. Перезапустите start.bat.
        pause
        exit /b 0
    )
    echo [X] Без Python %MIN_VER%+ запуск невозможен.
    pause
    exit /b 1
)
echo [OK] Python: %PY_CMD%

:: --- 3. Виртуальное окружение --------------------------------------------
if not exist "venv\Scripts\python.exe" (
    echo [*] Создание виртуального окружения...
    %PY_CMD% -m venv venv
    if errorlevel 1 (
        echo [X] Ошибка создания venv.
        pause
        exit /b 1
    )
)

set "VPY=venv\Scripts\python.exe"
"%VPY%" -c "%VER_CHECK%" >nul 2>&1
if errorlevel 1 (
    echo [X] В venv слишком старый Python. Удалите папку venv и запустите снова.
    pause
    exit /b 1
)

:: --- 4. Зависимости: ставим, если изменился requirements.txt --------------
if not exist "requirements.txt" (
    echo [X] Не найден requirements.txt.
    pause
    exit /b 1
)

set "REQ_HASH="
for /f "skip=1 tokens=* delims=" %%H in ('certutil -hashfile requirements.txt SHA256 ^| findstr /r /v "^$"') do (
    if not defined REQ_HASH set "REQ_HASH=%%H"
)
set "REQ_HASH=!REQ_HASH: =!"

set "OLD_HASH="
if exist "venv\.deps.sha256" set /p "OLD_HASH=<venv\.deps.sha256"

if "!REQ_HASH!"=="!OLD_HASH!" (
    echo [OK] Зависимости актуальны.
) else (
    echo [*] Установка/обновление зависимостей...
    "%VPY%" -m pip install --upgrade pip --quiet
    "%VPY%" -m pip install -r requirements.txt
    if errorlevel 1 (
        echo [X] Ошибка установки библиотек.
        pause
        exit /b 1
    )
    > "venv\.deps.sha256" echo !REQ_HASH!
    echo [OK] Зависимости установлены.
)

:: --- 5. Первоначальная настройка .env ------------------------------------
if not exist ".env" (
    echo ========================================================
    echo   ПЕРВОНАЧАЛЬНАЯ НАСТРОЙКА CELESTIA
    echo   API_ID и API_HASH: https://my.telegram.org
    echo   BOT_TOKEN можно оставить пустым - бот создастся сам
    echo ========================================================
    set /p "INPUT_API_ID=API_ID: "
    set /p "INPUT_API_HASH=API_HASH: "
    set /p "INPUT_WEB_PORT=Порт Dashboard [Enter = 8080]: "

    if "!INPUT_API_ID!"=="" (
        echo [X] API_ID не может быть пустым.
        pause
        exit /b 1
    )
    if "!INPUT_API_HASH!"=="" (
        echo [X] API_HASH не может быть пустым.
        pause
        exit /b 1
    )
    if "!INPUT_WEB_PORT!"=="" set "INPUT_WEB_PORT=8080"

    (
        echo API_ID=!INPUT_API_ID!
        echo API_HASH=!INPUT_API_HASH!
        echo BOT_TOKEN=
        echo SESSION_STRING=
        echo WEB_HOST=127.0.0.1
        echo WEB_PORT=!INPUT_WEB_PORT!
        echo WEB_TOKEN=
    ) > .env
    echo [OK] Файл .env создан.
)

:: --- 6. Запуск ------------------------------------------------------------
echo [*] Запуск Celestia...
echo     Ссылку на Dashboard с токеном ищите в консоли ниже.
echo.
"%VPY%" main.py
set "EXIT_CODE=%ERRORLEVEL%"
echo.
if not "%EXIT_CODE%"=="0" echo [X] Celestia завершилась с кодом %EXIT_CODE%.
pause
exit /b %EXIT_CODE%