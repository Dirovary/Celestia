# Celestia

Модульный Telegram-юзербот на Python. Одно ядро, горячая загрузка модулей,
дашборд в браузере и минимальные зависимости.

![Python](https://img.shields.io/badge/python-3.11+-blue)
![License](https://img.shields.io/badge/license-MIT-green)
![Status](https://img.shields.io/badge/status-beta-yellow)
![Kurigram](https://img.shields.io/badge/kurigram-2.2.27+-informational)
![Telegram](https://img.shields.io/badge/Telegram-@CelestiaUserbot-2CA5E0?logo=telegram&logoColor=white)

---

## Сообщество

Вопросы, обсуждения, обновления — в Telegram-сообществе:
**[t.me/CelestiaUserbot](https://t.me/CelestiaUserbot)**

---

## Скриншоты

<!-- Замени на реальные файлы: docs/screenshots/*.png -->

![Дашборд](docs/screenshots/dashboard.png)
*Дашборд: состояние модулей, метрики, живые логи.*

![Карточка .info](docs/screenshots/info.png)
*`.info <username>` — карточка пользователя, рендерится на Pillow.*

![Меню .help](docs/screenshots/help.png)
*`.help` — инлайн-меню с модулями и командами.*

---

## Что умеет

- **Модули без рестарта.** Положил `.py` в `modules/custom/` — `.reload` его подхватил.
  Ошибка в `setup()` откатывает загрузку, старый модуль остаётся работать.
- **Горячая установка из чата.** `.dlmod <url>` ставит модуль по ссылке,
  `.delmod <name>` удаляет. С проверкой редиректов и запретом внутренних адресов.
- **Дашборд в браузере.** FastAPI + WebSocket, живое состояние, метрики процесса,
  логи, переключение модулей. Авторизация по токену.
- **Карточки на Pillow.** `.info` и `.status` рендерят картинку — шрифты DejaVu
  уже в комплекте, есть фолбэк на текст, если рендер не удался.
- **Изоляция сбоев.** Упавший модуль не роняет ядро. Отозванный токен помощника
  не роняет юзербот — работает без помощника.
- **Валидация на входе.** Префикс, аргументы команд, шапка модуля — проверяются
  до исполнения.
- **Один процесс, один event loop.** Остановка в обратном порядке, каждый шаг
  изолирован, логи не теряются на shutdown.

---

## Быстрый старт

### Требования

- **Python 3.11+**
- Git
- Токен Telegram-бота от [@BotFather](https://t.me/BotFather)
- API ID и API Hash с [my.telegram.org](https://my.telegram.org)

### Windows

```bat
git clone https://github.com/Dirovary/Celestia.git
cd Celestia
start.bat
```

`start.bat` создаст venv, поставит зависимости и запустит интерактивную настройку `.env`.

> **Важно:** при каждом запуске `start.bat` нужно нажать Enter, чтобы подтвердить
> установку зависимостей и запуск бота.

### Linux / macOS

```bash
git clone https://github.com/Dirovary/Celestia.git
cd Celestia
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
# отредактируй .env
python main.py
```

### Termux

```bash
pkg install python git
git clone https://github.com/Dirovary/Celestia.git
cd Celestia
pip install -r requirements.txt
cp .env.example .env
# отредактируй .env
python main.py
```

> На Termux `tgcrypto` не ставится без компилятора — это нормально, kurigram
> работает и без него, просто медленнее качает файлы.

---

## Команды

Префикс по умолчанию — `.` (меняется через `.prefix`).

| Команда | Что делает |
|---|---|
| `.help` | Инлайн-меню со списком модулей и команд |
| `.info <username\|id>` | Карточка пользователя: имя, id, аватар, даты |
| `.status` | Карточка процесса: CPU, RAM, uptime, модули |
| `.modules` | Список модулей: имя, версия, статус |
| `.prefix <символ>` | Сменить префикс команд (1–3 символа) |
| `.reload <module>` | Перезагрузить модуль без рестарта |
| `.dlmod <url>` | Установить модуль по ссылке |
| `.delmod <name>` | Удалить модуль |

---

## Модули

### Установить готовый

```
.dlmod https://example.com/my_module.py
```

Модуль попадёт в `modules/custom/` и загрузится автоматически.

### Написать свой

1. Скопируй `modules/custom/_template.py` в `modules/custom/my_module.py`.
2. Заполни шапку (метаданные) — она читается загрузчиком до импорта.
3. Реализуй `setup(api)` и `teardown()`.

Минимальный пример:

```python
#: name: my_module
#: version: 1.0.0
#: author: your_name
#: description: Что делает модуль
#: commands: ping, pong

from core.loader import ModuleAPI

def setup(api: ModuleAPI) -> None:
    @api.on_command("ping")
    async def ping(message, args):
        await api.ui.respond(message, "pong")

def teardown() -> None:
    pass
```

Полный контракт — в [`docs/MODULES.md`](docs/MODULES.md).
Там же: что нельзя делать в `setup()`, как работает `api.meta`,
какие гарантии даёт загрузчик при откате.

---

## Дашборд

После запуска в консоли печатается готовый адрес со ссылкой-токеном:

```
⟶ открой в браузере: http://127.0.0.1:8080/?token=...
```

Просто открой ссылку в браузере — токен подставится автоматически. Что внутри:

- состояние всех модулей (вкл/выкл, версия, автор);
- живые метрики процесса (CPU, RAM, uptime);
- хвост логов в реальном времени (WebSocket);
- переключение модулей без рестарта.

Токен можно зафиксировать в `.env` как `WEB_TOKEN=<...>`,
чтобы не менялся между запусками.

> Дашборд слушает **только 127.0.0.1**. Наружу не выставляй:
> это инструмент локальной отладки, не панель администратора для интернета.

---

## Безопасность

**Юзербот — это полный доступ к твоему аккаунту Telegram.** Установленный модуль
выполняется в том же процессе с теми же правами: `ast.parse` при `.dlmod` —
это проверка синтаксиса, **не песочница**.

Что это значит на практике:

- Ставь `.dlmod` только из источников, которым доверяешь.
- Не коммить `.env`, `*.session*`, `data/` — они уже в `.gitignore`.
- Не выставляй дашборд наружу (`127.0.0.1` — осознанно).
- Токен дашборда — такой же секрет, как пароль.

Ответственность за то, что запускается на твоём аккаунте, — на тебе.

---

## Структура проекта

```
Celestia/
├── main.py                 точка входа, сборка и остановка ядра
├── start.bat               запуск на Windows (venv + .env + start)
├── requirements.txt
├── .env.example
├── core/
│   ├── bot_setup.py        сборка клиента и помощника
│   ├── config.py           загрузка .env, валидация
│   ├── database.py         aiosqlite, кэш префикса, логи
│   ├── inline_bot.py       инлайн-карточки и callback-меню
│   ├── loader.py           загрузка модулей, откат, метаданные
│   ├── logs.py             логгер, батчи, flush
│   ├── renderer.py         картинки на Pillow
│   ├── security.py         токен, Host/Origin guard
│   ├── ui.py               ответы в чат, обрезка, форматирование
│   └── web.py              FastAPI + WebSocket + один pump
├── modules/
│   ├── builtin/            system.py, visuals.py
│   └── custom/             твои модули (в .gitignore)
├── docs/
│   ├── MODULES.md          контракт модулей
│   └── screenshots/
└── assets/
    └── fonts/              DejaVu для рендера карточек
```

---

## Документация

- [`docs/MODULES.md`](docs/MODULES.md) — как писать модули: шапка, `setup`, `teardown`,
  ограничения, гарантии загрузчика.
- `.env.example` — все переменные конфигурации с комментариями.

---

## Зависимости

Python 3.11+, остальное — в `requirements.txt`:

- `kurigram` — MTProto-клиент
- `aiohttp` — HTTP-клиент (`.dlmod`, загрузки)
- `aiosqlite` — БД
- `fastapi` + `uvicorn[standard]` — дашборд
- `Pillow` — рендер карточек
- `psutil` — метрики процесса
- `rich` — форматирование логов в консоли
- `python-dotenv` — `.env`

Опционально: `tgcrypto` (C-ускорение для kurigram, требует компилятор).

---

## Лицензия

MIT — см. [`LICENSE`](LICENSE).