<div align="center">

# ✦ C E L E S T I A ✦

**Модульный Telegram-юзербот нового поколения с графическим рендерингом, инлайн-помощником и локальным веб-дашбордом.**

[![Python](https://shields.io)](https://python.org)
[![Kurigram](https://shields.io)](https://kurigram.icu)
[![FastAPI](https://shields.io)](http://127.0.0.1:8080)

[Каталог модулей (Celestia Hub)](https://github.io) • [Гайд разработчика](MODULES_GUIDE.md) • [Telegram Сообщество](#сообщество)

</div>

---

### ◈ Ключевые особенности

* **Горячая модульность (`.dlmod` / `.reload` / `.delmod`):** устанавливайте, перезагружайте и удаляйте `.py`-плагины прямо из чата без перезапуска ядра.
* **Графический рендеринг карточек:** генерация стильных PNG-карточек профиля (`.info`) и телеметрии системы (`.status`) с помощью `Pillow`.
* **Автономный инлайн-помощник:** при первом запуске Celestia сама регистрирует бота через `@BotFather`, настраивает inline-режим и открывает интерактивное меню `.help` с защитой владельца (`owner_id`).
* **Локальный Web-дашборд (`127.0.0.1:8080`):** управление модулями, смена префикса и живой поток логов через WebSockets без нагрузки на GPU.
* **Бесшовный интерфейс:** текстовые команды аккуратно редактируют исходное сообщение без лишнего спама в чатах.

---

### ◈ Быстрая установка

#### Windows
```bash
git clone https://github.com
cd Celestia
```
Скопируйте `.env.example` в `.env`, впишите `API_ID` и `API_HASH` (с [my.telegram.org](https://telegram.org)) и запустите **`start.bat`** (или через терминал):
```bash
python -m venv venv
.\venv\Scripts\activate
pip install -r requirements.txt
python main.py
```

#### Linux / Android (Termux)
```bash
git clone https://github.com && cd Celestia
python3 -m venv venv && source venv/bin/activate
pip install -r requirements.txt
cp .env.example .env && nano .env
python3 main.py
```

---

### ◈ Базовые команды

| Команда | Описание |
| :--- | :--- |
| `.help` | Интерактивное инлайн-меню управления |
| `.info [@user]` | Графическая PNG-карточка профиля |
| `.status` | Графический дашборд нагрузки CPU / RAM |
| `.dlmod` | Установить кастомный модуль (ответом на `.py` файл) |
| `.delmod <имя>` | Удалить кастомный модуль |
| `.reload <имя>` | Перезагрузить модуль без перезапуска бота |
| `.modules` | Список всех модулей и их статус |
| `.prefix <символ>` | Сменить командный префикс |
| `.ping` | Задержка API и аптайм |
| `.stop` | Мягкая остановка юзербота |

---

### ◈ Создание своих модулей

Хотите написать свой плагин (или сгенерировать его через нейросеть)? Скачайте наш официальный справочник **[MODULES_GUIDE.md](MODULES_GUIDE.md)**, прикрепите его к запросу в Qwen / DeepSeek / ChatGPT и опишите нужную функцию — модуль запустится с первого раза.
