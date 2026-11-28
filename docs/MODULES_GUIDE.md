# ✦ CELESTIA · MODULES GUIDE
> Скилл-инструкция для разработчика плагинов (человека или LLM).
> Основана на реальном коде: `core/loader.py`, `core/ui.py`, `core/database.py`,
> `core/logs.py`, `kurigram 2.2.27` (импортируется как `pyrogram`).
> Всё, чего нет в этом документе, — не существует. Не выдумывай методы.

---

## 0. ЗОЛОТЫЕ ПРАВИЛА (читать первым)

| Правило | Почему |
|---|---|
| Декоратор команд — **`@api.on_command(...)`** | Метода `api.command` НЕ существует |
| Очистка — **`async def teardown()` БЕЗ аргументов** | Загрузчик вызывает `await record.teardown()`; `teardown(api)` упадёт TypeError |
| Логирование — `from core.logs import log_event` | Атрибута `api.logger` / `api.log` НЕ существует |
| Ответы — только `ui.reply(...)` / `ui.edit(...)` / `safe_send(...)` | Внутри уже есть FloodWait-защита и HTML parse_mode |
| Reply — `ReplyParameters(message_id=...)`, НЕ `reply_to_message_id` | kurigram пишет deprecated-warning в лог |
| НЕ передавай `quote=True` в `send_message`/`send_photo` и т.п. | Это параметр `Message.reply_text`, у методов Client его нет → TypeError |
| Один файл = один модуль, имя файла = snake_case | `.dlmod` проверяет `^[A-Za-z_][A-Za-z0-9_]{0,63}$` |
| Никаких блокирующих вызовов (`time.sleep`, `requests`) | Один event loop на юзербот + инлайн-бот + веб-панель |
| Все фоновые задачи отменяются в `teardown()` | Иначе после `.unload` задача продолжит жить и трогать БД |

---

## 1. АНАТОМИЯ МОДУЛЯ

### 1.1 Обязательный скелет

```python
"""mymod — краткое описание (документирующий docstring)."""

from pyrogram import Client
from pyrogram.types import Message

from core.loader import ModuleAPI
from core.ui import ui

__module_name__ = "mymod"   # опционально; по умолчанию = имя файла без .py
__version__ = "1.0.0"       # ДОКУМЕНТИРУЮЩАЯ: загрузчик её не читает
__description__ = "..."     # ДОКУМЕНТИРУЮЩАЯ: загрузчик её не читает


async def setup(api: ModuleAPI) -> None:
    """Обязательная точка входа. Здесь регистрируются хендлеры/команды."""
    @api.on_command("hello", "Поздороваться")   # help_text → .help и веб-панель
    async def hello_cmd(client: Client, message: Message) -> None:
        await ui.reply(message, ui.success("Привет из mymod"))


async def teardown() -> None:
    """Опционально. Вызывается БЕЗ аргументов при unload/reload.
    Отменяй задачи, закрывай сессии. Исключения здесь логируются,
    но не прерывают выгрузку."""
    ...
```

### 1.2 Как загрузчик обрабатывает файл (`core/loader.py`)

1. **AST-проверка синтаксиса до импорта.** Битый синтаксис → `ModuleLoadError(stage="syntax")`,
   ядро не падает, в чат уходит `ui.error` с номером строки.
2. **Изолированный импорт** через `importlib.util.spec_from_file_location`
   (имя в `sys.modules`: `celestia_mod_{kind}_{stem}`). Ошибка импорта → stage `"import"`.
3. **Проверка контракта:** нет `async def setup` → stage `"contract"`.
4. **Вызов `await setup(ModuleAPI(...))`.** Падение → полный откат уже
   зарегистрированных хендлеров, stage `"setup"`.
5. Успех → запись в `modules_state` (`enabled=1`), лог `log_event("INFO", ...)`.

Каждый модуль получает **свой dispatcher-group**: builtin — от 101, custom — от 1001.
`unload` снимает ровно хендлеры этого модуля. Чужие группы не трогай.

### 1.3 Жизненный цикл

```
.dlmod / load_all ──► ast.parse ──► import ──► setup(api) ──► [работает]
                                                                 │
.reload ──► teardown() ──► снятие хендлеров ──► повторный импорт ─┘
.unload ──► teardown() ──► снятие хендлеров ──► enabled=0 в БД (переживает рестарт)
```

Важно: `.reload` сохраняет состояние включённости, `.unload` — выключает навсегда
(до включения через `.help`-меню, инлайн-бота или веб-панель).

### 1.4 Хранение состояния в БД (`api.db`)

Таблица `settings` — плоский key/value, **значения всегда TEXT**.
Числа и структуры сериализуй сам. Ключи модуля — с префиксом имени, чтобы не конфликтовать:

```python
import json

async def setup(api: ModuleAPI) -> None:
    # строка
    city = await api.db.get_setting("weather.city", "Moscow")

    # число
    raw = await api.db.get_setting("weather.calls", "0")
    calls = int(raw or "0")

    # JSON-структура
    raw = await api.db.get_setting("watcher.chats", "[]")
    chats: list[int] = json.loads(raw)

    # сохранение (всё — строки!)
    await api.db.set_setting("weather.city", city)
    await api.db.set_setting("weather.calls", str(calls + 1))
    await api.db.set_setting("watcher.chats", json.dumps(chats))
```

Правила:
- `get_setting(key, default=None)` возвращает `str | None` — всегда обрабатывай None.
- Состояние, записанное в БД, **переживает `.reload` и рестарт процесса**.
  Глобальные переменные модуля — НЕТ (при reload модуль импортируется заново).
- Не пиши в ключи ядра: `prefix`, `owner_id` — это системные настройки.
- Не создавай свои таблицы и не трогай `api.db.conn` напрямую — только публичные методы.

Полный список методов `Database`:
`get_setting`, `set_setting`, `get_prefix`, `is_module_enabled`, `set_module_enabled`,
`toggle_module`, `all_modules_state`, `add_log`, `log_nowait`, `recent_logs`.

---

## 2. СПРАВОЧНИК ModuleAPI

Всё, что реально есть у объекта `api` внутри `setup(api)`:

| Член | Тип | Описание |
|---|---|---|
| `api.client` | `pyrogram.Client` | MTProto-клиент юзербота (kurigram) |
| `api.db` | `core.database.Database` | Общая WAL-база (см. §1.4) |
| `api.ui` | `core.ui.UI` | Тот же синглтон, что `from core.ui import ui` |
| `api.name` | `str` (property) | Имя модуля (`__module_name__` или stem файла) |
| `await api.prefix()` | `str` | Текущий префикс из БД |
| `api.add_handler(handler, group=None)` | метод | Регистрация сырого Handler; `None` → группа модуля |
| `@api.on_command(command, help_text="", outgoing_only=True)` | декоратор | Регистрация команды |

Чего **НЕТ**: `api.command`, `api.logger`, `api.log`, `api.register`, `api.loader`.
(Загрузчик доступен как `api.client.celestia_loader`, но модулям он не нужен —
управление модулями живёт в `system.py`.)

### 2.1 `@api.on_command` — команды

```python
@api.on_command("ping", "Пинг API")                    # одна команда
@api.on_command(["calc", "c"], "Калькулятор")          # алиасы
@api.on_command("sub", "Подписка", outgoing_only=False) # реагировать и на чужие сообщения
async def handler(client: Client, message: Message) -> None: ...
```

Механика (важно понимать):
- **Префикс динамический**: читается из БД на каждое сообщение. Смена префикса
  (`.prefix`, инлайн-бот, веб-панель) действует мгновенно, без reload.
- `outgoing_only=True` (по умолчанию) добавляет `filters.me` — команду исполняет
  только твой аккаунт. Для публичных команд ставь `False` осознанно.
- **Аргументы**: `message.command` — список `[cmd, arg1, arg2, ...]`;
  парсер kurigram понимает кавычки: `.say "hello world" 42` → `["say", "hello world", "42"]`.
  Всегда начинай с `args = message.command[1:] if message.command else []`.
- Хендлер уже обёрнут загрузчиком в try/except: необработанное исключение →
  `ui.error("Сбой модуля ...")` в чат + `log_event("ERROR", ...)`. Ядро не падает.
  Но ожидаемые ошибки (нет аргументов, API лёг) обрабатывай сам красиво.
- `help_text` — единственный источник описания команды для `.help`,
  инлайн-меню и веб-панели. Пиши коротко и по-русски.

### 2.2 `api.add_handler` — сырые хендлеры

Принимает готовые объекты из `pyrogram.handlers`. Что доступно в kurigram 2.2.27:

```python
from pyrogram import filters
from pyrogram.handlers import (
    MessageHandler,        # новые сообщения
    EditedMessageHandler,  # редактирования
    DeletedMessagesHandler,# удаления (приходит список Message с пустыми полями, кроме id/chat)
    CallbackQueryHandler,  # кнопки (для своих ботов)
    RawUpdateHandler,      # совсем сырые апдейты (продвинутое)
)

api.add_handler(MessageHandler(my_callback, filters.incoming & filters.text))
api.add_handler(EditedMessageHandler(on_edit, filters.incoming))
api.add_handler(DeletedMessagesHandler(on_delete))
```

Правила:
- Сигнатура колбэка: `async def cb(client: Client, update)` — для Message-хендлеров
  второй аргумент `Message`, для DeletedMessages — `list[Message]`.
- **Сырые хендлеры НЕ обёрнуты в try/except загрузчика** (в отличие от on_command) —
  оборачивай тело сам, иначе исключение уйдёт в лог pyrogram без красивого ответа.
- Не передавай свой `group` без нужды: `None` = группа модуля = чистая выгрузка.
- В одной группе на апдейт срабатывает максимум один хендлер (правило pyrogram).
  Команды и слушатель одного модуля живут в одной группе — если слушатель должен
  видеть ВСЕ сообщения включая командные, это нормально: фильтр слушателя просто
  не должен перехватывать то, что не относится к делу.
- Фильтры-шпаргалка: `filters.me` (мои исходящие), `filters.incoming` (не мои;
  Saved Messages считается incoming), `filters.private`, `filters.group`,
  `filters.text`, `filters.reply`, `filters.service`, `~filters.bot`,
  комбинации `&`, `|`, `~`.

### 2.3 Совместимость с kurigram 2.2.27

```python
from pyrogram.types import ReplyParameters

# ✅ правильно (методы Client):
await client.send_message(chat_id, text, reply_parameters=ReplyParameters(message_id=msg.id))
await client.send_photo(chat_id, photo=bio, caption=cap,
                        reply_parameters=ReplyParameters(message_id=msg.id))

# ❌ deprecated (warning в консоли):
await client.send_message(chat_id, text, reply_to_message_id=msg.id)

# ❌ TypeError (quote есть только у Message.reply_text, не у Client.send_*):
await client.send_message(chat_id, text, quote=True)

# ✅ проще всего — вообще не думать об этом:
await ui.reply(message, html_text)   # сам делает reply_text(quote=True, parse_mode=HTML)
```

Другие нюансы форка:
- Импорт всегда `from pyrogram import ...` (пакет `kurigram` ставится, но зовётся pyrogram).
- `client.me` заполнен после start — используй для проверки владельца:
  `bool(client.me and target.id == client.me.id)`.
- Скачивание в память: `await client.download_media(file_id, in_memory=True)` → `BytesIO`;
  байты: `bytes(buf.getbuffer())`.
- HTML-режим по умолчанию у клиента — HTML, но `ui.*` проставляет parse_mode явно.

---

## 3. ФИРМЕННЫЙ ДИЗАЙН ОТВЕТОВ (`core/ui.py`)

Стиль: космический минимализм × кибер-терминал. Символы: `✦` бренд, `◈` панель,
`⊹` футер/деталь, `▸` поле/пункт. Прогресс-бар: `bar(0.75)` → `[██████░░]`.
(Символы безопасны в ТЕКСТЕ Telegram — клиент их отрисует; в PNG-карточках
рендерер рисует векторные примитивы вместо глифов.)

### 3.1 Карточки (возвращают HTML-строку, НЕ отправляют)

```python
from core.ui import ui, esc, bar

ui.success("Модуль установлен", "3 хендлера активно")
# <blockquote><b>✦ Celestia ▸ Модуль установлен</b>
# ⊹ 3 хендлера активно</blockquote>

ui.error("Город не найден", "Проверь написание: wttr Moscow")
# ⚠ версия того же блока, detail в <code>

ui.info("Текущий префикс", ".")          # нейтральный вариант success

ui.panel("Погода", {"Город": "Moscow", "Температура": "-3 C"}, footer="данные wttr.in")
# <blockquote><b>◈ Погода</b>
#
# ▸ Город ▸ <code>Moscow</code>
# ▸ Температура ▸ <code>-3 C</code></blockquote>
# ⊹ <i>данные wttr.in</i>

ui.panel("Загрузка", [("Этап", "import"), ("Бар", bar(0.5))])  # список пар тоже можно
```

Отправка/правка (async, с FloodWait-защитой внутри):

```python
await ui.reply(message, ui.success("Готово"))     # ответ с цитированием
await ui.edit(sent_message, ui.panel(...))        # правка (MessageNotModified проглатывается)
```

### 3.2 Типографика — правила

- Всё пользовательское/внешнее содержимое — через `esc()`: `esc(user_input)`.
  Никогда не конкатенируй сырой ввод в HTML.
- Разрешённые теги: `<b>`, `<i>`, `<code>`, `<blockquote>`, `<a href>`.
  `<pre>` для многострочного кода. Не вкладывай blockquote в blockquote.
- Лимит сообщения — 4096 символов; `ui.*` сами обрезают (`_clip`), но большие
  выводы (логи, дампы) режь сам до отправки.
- Одна карточка на ответ. Не спамь несколькими сообщениями подряд.

### 3.3 StatusIndicator — ТОЛЬКО для долгих операций

Правило: операция быстрее ~1.2 с → обычный `ui.reply`, никакого статуса.
Медленнее (сеть, скачивание, рендер) → `StatusIndicator`:

```python
from core.ui import StatusIndicator, ui

async with StatusIndicator(message, "запрос к API") as status:
    data = await slow_work()                 # если < 1.2с — статус НЕ появится вообще
    await status.finish(ui.panel("Результат", data))
    # finish(): редактирует статус в результат, либо шлёт новый ответ,
    # если статус так и не появился
```

Поведение:
- Ждёт `delay=1.2` с перед отправкой «✦ Celestia обрабатывает...», затем обновляет
  таймер каждые `refresh=3.0` с. Быстрые команды не моргают.
- Исключение внутри блока → статус превращается в `ui.error("Операция прервана")`,
  исключение проглатывается контекстом (для on_command этого достаточно).
- Если результат — не текст, а фото/файл: отправь медиа сам, затем убери статус:
  `if status._status_msg is not None: await status._status_msg.delete()`
  (паттерн из `visuals.py`; `_status_msg` приватный, но это принятый в проекте приём).
- Есть и декоратор `@with_status("операция", delay=1.2)` для функций
  `(client, message) -> html-строка` — сам вызовет finish.

### 3.4 safe_send — FloodWait для нестандартных вызовов

```python
from core.ui import safe_send

# любой awaitable-метод Telegram, не покрытый ui.reply/ui.edit:
sent = await safe_send(client.send_photo, chat_id, photo=bio,
                       caption=cap, max_flood_wait=60.0)
```

Ждёт FloodWait ≤ 60 с и повторяет; больший — пробрасывает (ловите сами).
`ui.reply`/`ui.edit` уже используют safe_send — дважды не оборачивай.

### 3.5 Логирование (`core/logs.py`)

```python
from core.logs import log_event, broker

log_event("INFO", "[mymod] подписка оформлена")     # rich-консоль + таблица logs + WS Live Console
log_event("WARNING", "[mymod] медленный ответ API")
log_event("ERROR", "[mymod] ...")                   # уровни: INFO/WARNING/ERROR/CRITICAL

broker.publish({"type": "myevent", "data": ...})    # произвольное событие в веб-панель (редко нужно)
```

Префиксуй сообщения именем модуля в квадратных скобках — так фильтруется Live Console.

---

## 4. ПРИМЕРЫ (проверены на реальном загрузчике)

### Пример 1 — простая команда: `echo.py`

Аргументы, кавычки, ответ на сообщение, валидация.

```python
"""echo — повторяет текст красивой карточкой."""

from pyrogram import Client
from pyrogram.types import Message

from core.loader import ModuleAPI
from core.ui import ui

__module_name__ = "echo"
__version__ = "1.0.0"


async def setup(api: ModuleAPI) -> None:

    @api.on_command(["say", "s"], "Повторить текст: say <текст> (можно ответом)")
    async def say_cmd(client: Client, message: Message) -> None:
        args = message.command[1:] if message.command else []
        if not args:
            await ui.reply(message, ui.error("Пустой запрос", "Используй: say <текст>"))
            return

        text = " ".join(args)  # кавычки уже распарсены: .say "hello world" → один аргумент

        # если команда отправлена ответом — отвечаем на то же сообщение
        target = message.reply_to_message or message
        await ui.reply(target, ui.info("Цитата", text))
```

Установка: отправить файл себе в Saved → ответом `.dlmod` → `.say "привет мир"`.

### Пример 2 — фоновый слушатель: `watcher.py`

Без команд. Перехват входящих, счётчик в БД, фоновая задача, чистый teardown.

```python
"""watcher — слушатель упоминаний + периодический сброс счётчика в БД."""

import asyncio
import json

from pyrogram import Client, filters
from pyrogram.handlers import EditedMessageHandler, MessageHandler
from pyrogram.types import Message

from core.loader import ModuleAPI
from core.logs import log_event

__module_name__ = "watcher"
__version__ = "1.0.0"

# ВАЖНО: mutable-состояние в словаре на уровне модуля, чтобы teardown его видел.
_state: dict = {"task": None, "count": 0}


async def setup(api: ModuleAPI) -> None:
    # восстанавливаем счётчик, переживший reload/рестарт
    _state["count"] = int(await api.db.get_setting("watcher.count", "0") or "0")

    async def on_new(client: Client, message: Message) -> None:
        try:                                   # сырые хендлеры НЕ защищены загрузчиком!
            _state["count"] += 1
            if message.text and "celestia" in message.text.lower():
                log_event("INFO", f"[watcher] упоминание в чате {message.chat.id}")
        except Exception as exc:
            log_event("ERROR", f"[watcher] on_new: {exc}")

    async def on_edit(client: Client, message: Message) -> None:
        try:
            log_event("INFO", f"[watcher] правка msg={message.id} chat={message.chat.id}")
        except Exception as exc:
            log_event("ERROR", f"[watcher] on_edit: {exc}")

    # group=None → группа модуля → .unload снимет оба хендлера начисто
    api.add_handler(MessageHandler(on_new, filters.incoming & filters.text & ~filters.service))
    api.add_handler(EditedMessageHandler(on_edit, filters.incoming))

    async def flush_loop() -> None:
        while True:
            await asyncio.sleep(60)
            await api.db.set_setting("watcher.count", str(_state["count"]))

    _state["task"] = asyncio.create_task(flush_loop(), name="watcher-flush")
    log_event("INFO", f"[watcher] запущен, счётчик={_state['count']}")


async def teardown() -> None:                  # БЕЗ аргументов!
    task = _state.get("task")
    if task is not None:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
    _state["task"] = None
    log_event("INFO", "[watcher] остановлен чисто")
```

Проверка чистоты: `.unload watcher` → в логе «остановлен чисто», правки сообщений
больше не логируются, `.reload watcher` поднимает счётчик из БД.

### Пример 3 — внешний API + долгий статус: `weather.py`

`aiohttp` (или `httpx.AsyncClient` — оба уже async), таймауты, StatusIndicator.

```python
"""weather — погода через wttr.in с индикатором долгой операции."""

import aiohttp

from pyrogram import Client
from pyrogram.types import Message

from core.loader import ModuleAPI
from core.logs import log_event
from core.ui import StatusIndicator, ui

__module_name__ = "weather"
__version__ = "1.0.0"


async def setup(api: ModuleAPI) -> None:

    @api.on_command("wttr", "Погода: wttr <город>")
    async def wttr_cmd(client: Client, message: Message) -> None:
        args = message.command[1:] if message.command else []
        city = " ".join(args) if args else await api.db.get_setting("weather.city", "Moscow")

        async with StatusIndicator(message, f"запрос погоды: {city}") as status:
            try:
                timeout = aiohttp.ClientTimeout(total=15)   # таймаут ОБЯЗАТЕЛЕН
                async with aiohttp.ClientSession(timeout=timeout) as session:
                    async with session.get(f"https://wttr.in/{city}?format=j1") as resp:
                        resp.raise_for_status()
                        data = await resp.json(content_type=None)

                cur = data["current_condition"][0]
                await api.db.set_setting("weather.city", city)   # запоминаем последний город
                await status.finish(ui.panel(
                    f"Погода · {city}",
                    {
                        "Температура": f"{cur['temp_C']} C",
                        "Ощущается": f"{cur['FeelsLikeC']} C",
                        "Влажность": f"{cur['humidity']}%",
                        "Ветер": f"{cur['windspeedKmph']} км/ч",
                    },
                    footer="данные wttr.in",
                ))
            except asyncio.TimeoutError:
                await status.finish(ui.error("API молчит", "wttr.in не ответил за 15 секунд"))
            except Exception as exc:
                log_event("WARNING", f"[weather] {type(exc).__name__}: {exc}")
                await status.finish(ui.error("Не удалось получить погоду",
                                             f"{type(exc).__name__}: {exc}"))
```

Заметки: `import asyncio` добавь в шапку, если используешь `asyncio.TimeoutError`
в except (в примере ловится общий Exception — работает и так). Сессию на каждый
запрос создавать допустимо; для高频-модуля держи одну сессию на уровне `_state`
и закрывай её в `teardown()`.

---

## 5. ЧЕК-ЛИСТ ОШИБОК + УСТАНОВКА

### 5.1 Топ ошибок (проверь перед отправкой файла)

- [ ] `async def setup(api)` есть; `teardown()` — **без параметров**.
- [ ] Декоратор `@api.on_command`, у каждой команды непустой `help_text`.
- [ ] Нет `api.command / api.logger / ui.send / ui.card / db.get_json` — их не существует.
- [ ] Нет `reply_to_message_id=`, нет `quote=True` у `Client.send_*`.
- [ ] Нет `time.sleep` / `requests` / синхронного файлового IO в хендлерах
      (файлы — через `asyncio.to_thread`, HTTP — aiohttp/httpx).
- [ ] Все `asyncio.create_task` сохранены и отменяются в `teardown()`.
- [ ] Сырые хендлеры обёрнуты в собственный try/except.
- [ ] Внешний текст прогоняется через `esc()` перед вставкой в HTML.
- [ ] Ключи настроек с префиксом `имямодуля.`; значения — строки (`str()`, `json.dumps`).
- [ ] `message.command` может быть None/пустым — аргументы берутся безопасно.
- [ ] HTTP с таймаутом; долгие операции под `StatusIndicator`, быстрые — без.
- [ ] Имя файла — валидный Python-идентификатор, не `system` (защищённое имя).
- [ ] Размер файла ≤ 512 КБ (лимит `.dlmod`).

### 5.2 Установка и отладка через Telegram

```
1. Локально: python -c "import ast; ast.parse(open('mymod.py', encoding='utf-8').read())"
2. Отправь mymod.py себе в Saved Messages (как файл-документ, не текстом!).
3. Ответом на файл:  .dlmod
   → скачается в modules/custom/, пройдёт AST → import → setup, сразу активен.
   → битый файл автоматически удаляется, в чате — отчёт с этапом и строкой ошибки.
4. Правки: отредактируй локальный файл, снова отправь + .dlmod (hot-swap),
   либо правь файл на диске и делай .reload mymod.
5. .modules          — список и состояние всех модулей.
6. .unload mymod     — выключить (состояние сохранится в БД).
7. Включить обратно  — кнопка в .help-меню / инлайн-боте / веб-панели (127.0.0.1:8080).
```

Этапы ошибок `.dlmod` и что значат:
| stage | Причина | Где смотреть |
|---|---|---|
| `syntax` | Битый Python | Номер строки в отчёте |
| `import` | Ошибка на уровне модуля (импорт несуществующего пакета и т.п.) | Шапка файла |
| `contract` | Нет async setup | Скелет §1.1 |
| `setup` | Исключение внутри setup() | Тело setup, traceback в логах |
| `lookup` | `.reload/.unload` неизвестного имени | `.modules` |

Диагностика: Live Console на веб-панели, меню «Логи» инлайн-бота,
или `await api.db.recent_logs(50)` из отладочной команды.

### 5.3 Мини-шаблон для генерации (копируй и заполняй)

```python
"""<name> — <описание>."""

from pyrogram import Client
from pyrogram.types import Message

from core.loader import ModuleAPI
from core.logs import log_event
from core.ui import ui

__module_name__ = "<name>"
__version__ = "1.0.0"


async def setup(api: ModuleAPI) -> None:

    @api.on_command("<cmd>", "<что делает>")
    async def <cmd>_handler(client: Client, message: Message) -> None:
        args = message.command[1:] if message.command else []
        # ... логика ...
        await ui.reply(message, ui.success("<title>", "<detail>"))


async def teardown() -> None:
    log_event("INFO", "[<name>] выгружен")
```