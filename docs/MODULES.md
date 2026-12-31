# Контракт модуля Celestia

Справочник по написанию модулей для юзербота Celestia (ядро 1.1.0).
Документ самодостаточен: его можно передать ассистенту как единственный
контекст — сигнатуры и правила ниже точные, додумывать ничего не нужно.

Модуль — один `.py` файл в `modules/builtin/` (системные) или
`modules/custom/` (устанавливаемые через `.dlmod`).
Шаблон: `modules/custom/_template.py` (имена с ведущим `_` загрузчик пропускает).

---

## 1. Шапка модуля

В самом начале файла, **до первого кода** (включая `from __future__`):

```python
# Название: Погода
# Автор: @your_username
# Версия: 1.0.0
# Описание: Прогноз погоды по городу через OpenWeather
# Команды: weather, forecast
# Теги: utility, api, network
```

- Все поля **опциональны**. Модуль без шапки грузится как раньше.
- Порядок и регистр ключей не важны; дубликаты игнорируются (берётся первый).
- Английские ключи равнозначны: `Name / Author / Version / Description / Commands / Tags`.
- Между шапкой и импортами допускается ведущий docstring.
- Комментариев нет в AST, поэтому шапка читается через `tokenize` — и читается
  **до** `exec_module`, так что метаданные видны даже если `setup()` позже упал.
- Лимиты: название и автор — 128 символов, версия — 32, описание — 512,
  до 12 тегов по 24 символа, до 32 заявленных команд.
- `# Команды:` — **декларация**, а не регистрация. Реальные команды создаёт
  `@api.on_command`. Расхождение даёт WARNING/INFO в лог, но не блокирует загрузку.
- У **выключенного** модуля шапка не читается: файл на диске не парсится,
  пока модуль не загружен. В панели у него `title = name`, версия пустая.

Где видно: карточка модуля в помощнике, версия в списке модулей,
`GET /api/state` и WS-события Dashboard.

---

## 2. Минимальный модуль

```python
# Название: Приветствие
# Версия: 1.0.0

from __future__ import annotations

__module_name__ = "hello"          # ОБЯЗАНО совпадать с именем файла

async def setup(api):
    @api.on_command("hello", "Поздороваться")
    async def hello(client, message):
        await api.ui.respond(message, api.ui.success("Привет", api.ui.esc(message.command[1:])))

async def teardown():              # опционально: закрыть сессии, отменить задачи
    pass
```

Установка: `.dlmod` ответом на файл, либо `.dlmod https://.../hello.py`.

---

## 3. Что предоставляет `api`

| Член | Тип | Описание |
|---|---|---|
| `api.client` | `pyrogram.Client` | Клиент юзербота |
| `api.db` | `Database` | `get_setting/set_setting/delete_setting/get_prefix/...` |
| `api.ui` | модуль `core.ui` | HTML-ответы и индикатор — раздел 7 |
| `api.http` | `ModuleHTTP` | HTTP с прокси из `.env` — раздел 6 |
| `api.config` | `ModuleConfig` | Только пути и адрес Dashboard, **без секретов** |
| `api.env(key, default=None)` | `str \| None` | Настройки модуля из `.env` — раздел 5 |
| `api.proxy_enabled` | `bool` | Включён ли прокси (адрес и креды не выдаются) |
| `api.loader` | `ModuleLoader` | Загрузчик модулей |
| `api.helper` | `InlineBot \| None` | Помощник; `None`, если бот не запущен |
| `api.name` | `str` | Машинное имя (= имя файла) |
| `api.meta` | `dict` | `name/title/author/version/description/tags/commands/kind` |
| `await api.prefix()` | `str` | Текущий префикс (из кэша, без I/O) |
| `api.log(level, msg)` | `None` | Лог с `source = имя модуля` |
| `api.add_handler(h, group=None)` | `None` | Произвольный хендлер Pyrogram |
| `@api.on_command(...)` | декоратор | Регистрация команды |
| `@api.on_inline(prefix)` | декоратор | Inline-хук помощника |
| `@api.on_callback(prefix)` | декоратор | Callback-хук помощника |

Поля `api.config`: `BASE_DIR`, `DATA_DIR`, `BUILTIN_DIR`, `CUSTOM_DIR`,
`WEB_DIR` (все `pathlib.Path`), `WEB_HOST`, `WEB_PORT`, свойство `dashboard_url`.
Больше там ничего нет: `API_HASH`, `SESSION_STRING`, `BOT_TOKEN`, `WEB_TOKEN`,
`PROXY` модулю не выдаются.

---

## 4. Регистрация

### `@api.on_command(cmd, help_text="", outgoing_only=True)`

`cmd` — строка или список алиасов. Аргументы приходят в `message.command`
(разбор `shlex`, кавычки поддерживаются): `message.command[0]` — имя команды
без префикса, `[1:]` — аргументы. По умолчанию реагирует только на исходящие
сообщения владельца.

### `@api.on_inline("prefix")`

Срабатывает, когда владелец пишет боту `@bot prefix:payload`.
Хук — `async (payload: str) -> (title, description, html, markup) | None`.
`None` = «не моё, показать стандартную панель».

### `@api.on_callback("prefix")`

Кнопки с `callback_data="prefix:..."`. Хук — `async (client, query)`,
где `client` — клиент **бота**, не юзербота. Проверка владельца выполняется
ядром до вызова; хук обязан сам ответить на `query`.

Правила префиксов хуков: `^[a-z][a-z0-9_]{0,15}$`.
Заняты ядром: `menu, mods, logs, pref, toggle, info, core, system, help`.
Один префикс — один модуль: конфликт даёт ошибку загрузки, а не тихую подмену.
`callback_data` ограничена Telegram **64 байтами**.

---

## 5. Настройки модуля: `.env_modules` и `api.env`

Ядро **не знает** имён провайдеров, моделей и вообще настроек модулей.
В `.env` — только ядро: Telegram, прокси, Dashboard, пути.

Настройки модулей живут в **`.env_modules`** — отдельном файле рядом с `.env`.
Он создаётся автоматически при первом запуске. `.env` ядра модулям не виден.

### 5.1. Соглашение об именах

```
api.env("KEY")  →  переменная окружения: <ИМЯ_МОДУЛЯ>_KEY
                →  переменная окружения: SHARED_KEY
                →  .env_modules: <ИМЯ_МОДУЛЯ>_KEY
                →  .env_modules: SHARED_KEY
                →  default
```

- Префикс модуля = имя файла в верхнем регистре: `ai.py` → `AI_`,
  `weather.py` → `WEATHER_`.
- `SHARED_` — общая настройка для всех модулей. Свой префикс приоритетнее.
- Имя ключа нормализуется: `api.env("groq-api key")` = `GROQ_API_KEY`.
- Пустое значение (`WEATHER_API_KEY=`) считается **«не задано»**.
- Ядровые ключи (`API_HASH`, `PROXY_URL`, `WEB_TOKEN` и т.д.) через
  `api.env` не читаются: поиск идёт только внутри `<ПРЕФИКС>_` и `SHARED_`.

### 5.2. Горячая перезагрузка настроек

`.env_modules` читается **свежим при каждой загрузке модуля**. Это значит:

```
поправил значение в .env_modules → .reload weather → модуль видит новое значение
```

Перезапуск всего юзербота не нужен. Прокси (`PROXY_URL`) живёт в `.env`
и по-прежнему требует полного рестарта — это ядро, не модуль.

### 5.3. Объявление настроек: `api.env_declare`

```python
_DEFAULT_MODEL = "llama-3.3-70b-versatile"

async def setup(api):
    # Объявляем настройки и сразу получаем значения.
    # При установке через .dlmod ядро допишет пустые заготовки
    # в .env_modules после успешной загрузки.
    api_key = api.env_declare("API_KEY", required=True, help="Ключ сервиса")
    model = api.env_declare("MODEL", default=_DEFAULT_MODEL, help="Имя модели")
    timeout = int(api.env_declare("TIMEOUT", default="30") or 30)
```

Сигнатура:

```python
api.env_declare(
    key: str,
    *,
    required: bool = False,
    default: str | None = None,
    help: str = "",
) -> str | None
```

- `key` — имя без префикса: `"API_KEY"`, не `"WEATHER_API_KEY"`.
- `required` — информация для пользователя; загрузку не блокирует.
- `default` — записывается в заготовку как значение по умолчанию.
- `help` — комментарий в `.env_modules` над заготовкой.
- Возвращает значение из снимка (или `default`), как `api.env`.

Ограничения:

- Ключ нормализуется: латиница, цифры, `_`, первый символ — буква, до 64 символов.
- Нельзя объявлять ключи ядра (`API_HASH`, `PROXY_URL`, `WEB_TOKEN` и т.д.).
- Нельзя объявлять ключи с префиксом `SHARED_`.
- Лимит — 24 объявления на модуль.
- Повторное объявление того же ключа не ошибка, берётся первое.

### 5.4. Запись заготовок в `.env_modules`

Ядро дописывает заготовки **только при установке через `.dlmod`**,
после успешной загрузки модуля. При `.reload`, автозагрузке на старте
и ручной загрузке файла заготовки НЕ дописываются.

Правила записи:

- Только **дописывание** в конец файла. Существующие строки, комментарии
  и разделы не трогаются.
- Есть `default` → пишем `KEY=значение`. Обязательный без дефолта → `KEY=`.
- Над заготовкой — строка `# помощь`, если `help` задан.
- Уже существующий ключ в файле НЕ перезаписывается.
- Ошибка записи (права, read-only ФС) → WARNING в лог, установка не отменяется.
- В чат при `.dlmod` ничего дополнительно не пишется. Модуль сам подскажет
  пользователю, что нужно сделать, при первом вызове команды.

### 5.5. Дефолты — в модуле

Имя модели, таймауты, лимиты — константы в самом модуле. Ядро их не хранит
и не валидирует: обновить модель = править модуль или `.env_modules`, не ядро.

### 5.6. Обязательное правило: понятная ошибка

**Модуль обязан сам показать пользователю, что нужно сделать, если настройка
не задана.** Интерфейс ядра не подсказывает незаполненные значения — ни в
карточке модуля, ни в ответе `.dlmod`.

```python
@api.on_command("weather", "Прогноз погоды")
async def weather_cmd(client, message):
    key = api.env("API_KEY")
    if not key:
        await api.ui.respond(message, api.ui.error(
            "Нет ключа",
            "Заполни <code>WEATHER_API_KEY</code> в <code>.env_modules</code> "
            "и сделай <code>.reload weather</code>",
        ))
        return
    ...
```

Не молча падать, не возвращать пустой результат. Пользователь должен увидеть
точное имя переменной и файл, куда её вписать.

### 5.7. Настройки, меняемые на ходу

Если настройку нужно менять без рестарта и без `.reload` — храни её в БД:

```python
await api.db.set_setting("weather.units", "metric")
units = await api.db.get_setting("weather.units", "metric")
```

`.env_modules` — для секретов и стартовых настроек, БД — для изменяемых
предпочтений.

### 5.8. Что недоступно

Ключи ядра через `api.env` не читаются: поиск всегда идёт внутри
`<ПРЕФИКС>_` или `SHARED_`. `api.config` их тоже не содержит.

**Это гигиена, а не песочница.** Модуль исполняется с полными правами
процесса и при желании прочитает `os.environ` напрямую. Пространства имён
предотвращают случайные коллизии, а не защищают от злонамеренного кода.

## 6. Сеть: `api.http`

### 6.1. Зачем

Прокси задаётся один раз в `.env` (`PROXY_URL`) и применяется ко всему:
юзербот, помощник и запросы модулей. **В модуле про прокси ни строчки.**

```python
# БЫЛО — свой клиент, прокси нет, сессию надо закрывать самому
async with aiohttp.ClientSession() as session:
    async with session.get(url) as r:
        data = await r.json()

# СТАЛО — прокси из .env, сессия общая и закрывается ядром
data = await api.http.get_json(url)
```

Нет `PROXY_URL` — тот же код работает напрямую. Сменил прокси — правишь
`.env`, модули не трогаешь.

### 6.2. Методы

| Сигнатура | Возврат |
|---|---|
| `await api.http.get_json(url, **kw)` | `Any` — распарсенный JSON |
| `await api.http.post_json(url, json=..., **kw)` | `Any` — распарсенный JSON |
| `await api.http.get_text(url, encoding="utf-8", **kw)` | `str` |
| `await api.http.get_bytes(url, **kw)` | `bytes` |
| `await api.http.request(method, url, **kw)` | `HTTPResult` |
| `api.http.stream(method, url, **kw)` | async context manager → `aiohttp.ClientResponse` |
| `await api.http.session()` | сырая `aiohttp.ClientSession` (закрывать НЕ нужно) |

Общие `**kw`: `params`, `headers`, `json`, `data`, `timeout`, `max_bytes`,
`check`, `allow_redirects`, `max_redirects`, плюс любые параметры aiohttp.

Значения по умолчанию: **таймаут 30 с** (connect 10 с), **лимит ответа 8 МБ**,
редиректы до 5, `check=True` (статус ≥ 400 → исключение),
`User-Agent: Celestia/<версия> (+module:<имя>)`.

`timeout` принимает число секунд или `aiohttp.ClientTimeout`.
`max_bytes` — предел размера тела; `check=False` — не бросать на статусе.

### 6.3. `HTTPResult`

```python
res = await api.http.request("GET", url, check=False)
res.status          # int
res.url             # str, финальный URL после редиректов
res.headers         # dict[str, str]
res.body            # bytes
res.ok              # bool: 200 <= status < 300
res.text("utf-8")   # str
res.json()          # Any
res.raise_for_status()
```

### 6.4. Ошибки

```python
from core.net import HTTPError, HTTPStatusError

try:
    data = await api.http.get_json(url, timeout=15)
except HTTPStatusError as exc:      # сервер ответил 4xx/5xx
    exc.status, exc.url, exc.body
except HTTPError as exc:            # таймаут, сеть, лимит размера, битый JSON
    ...
```

`HTTPStatusError` — подкласс `HTTPError`, поэтому одного `except HTTPError`
достаточно, если статус отдельно не нужен. Сетевые исключения aiohttp
наружу не протекают.

### 6.5. Примеры

```python
# GET с параметрами и заголовками
data = await api.http.get_json(
    "https://api.openweathermap.org/data/2.5/weather",
    params={"q": city, "appid": key, "units": "metric"},
    timeout=15,
)

# POST JSON (ответ тоже JSON)
data = await api.http.post_json(
    "https://api.groq.com/openai/v1/chat/completions",
    headers={"Authorization": f"Bearer {key}"},
    json={"model": model, "messages": [{"role": "user", "content": prompt}]},
    timeout=60,
)

# Нужен статус сам по себе
res = await api.http.request("GET", url, check=False)
if res.status == 404:
    ...

# Большой файл / SSE — потоком, без лимита размера
async with api.http.stream("GET", url) as resp:
    if resp.status != 200:
        raise RuntimeError(f"HTTP {resp.status}")
    async for chunk in resp.content.iter_chunked(65536):
        ...
```

Долгий запрос стоит обернуть в индикатор (раздел 7.7):

```python
async with api.ui.StatusIndicator(message, "Спрашиваю AI") as status:
    try:
        data = await api.http.post_json(url, json=payload, timeout=90)
    except HTTPError as exc:
        await status.finish(api.ui.error("Сбой запроса", api.ui.esc(str(exc))))
        return
    await status.finish(api.ui.panel("Ответ", {"Текст": data["choices"][0]["message"]["content"]}))
```

### 6.6. Жизненный цикл

- Сессия **одна на модуль**, создаётся при первом запросе.
- Закрывается загрузчиком при `.unload`, `.delmod`, `.reload`, откате `setup()`
  и остановке ядра — **после** `teardown()`, чтобы он мог дописать запрос.
- В `teardown()` вызывать `api.http.aclose()` не нужно.
- После выгрузки клиент закрыт: обращение к нему даст `HTTPError`.

### 6.7. Границы

| Что | Через прокси |
|---|---|
| MTProto: команды, сообщения, `client.download_media` | да |
| Помощник, inline-панель | да |
| Запросы модуля через `api.http` | да |
| Свой `aiohttp` / `httpx` / `requests` в модуле | **нет** |
| `.dlmod` (скачивание модуля по ссылке) | **нет**, намеренно |
| Dashboard | не применимо, он входящий |

`.dlmod` ходит напрямую: там анти-SSRF резолвер, пускающий только публичные
IP. С прокси DNS резолвит прокси, а не мы, и проверка теряет смысл. Если
GitHub недоступен без прокси — ставь модули ответом на `.py` файл.

`trust_env=False`: переменные `HTTP_PROXY`/`HTTPS_PROXY` из окружения
игнорируются, чтобы не наложить второй прокси поверх заданного.

**Модуль всегда может обойти `api.http`.** Это удобный интерфейс, а не
песочница: код с полными правами процесса откроет прямой сокет, если захочет.

---

## 7. Работа с UI

### 7.1. Где живёт визуал

| Что | Где | Зависимость от модулей |
|---|---|---|
| HTML-ответы, индикатор | `core/ui.py` → `api.ui` | нет, это ядро |
| PNG-карточки | `core/renderer.py` | нет, это ядро |
| Команды `.info / .status / .help` | `modules/builtin/visuals.py` | это **потребитель** |

`visuals.py` ничего не предоставляет другим модулям — он сам пользуется
`api.ui` и `core.renderer`. Если выключить `.unload visuals`, индикатор
«выполняется…» и все HTML-хелперы у остальных модулей продолжат работать.

### 7.2. Два правила HTML, которые ломает каждый второй

**Правило 1. Клиент создан с `parse_mode=DISABLED`.**
Любой прямой вызов без явного `parse_mode` покажет теги как обычный текст:

```python
# ПЛОХО — в чате появится буквально "<b>Привет</b>"
await client.send_message(message.chat.id, "<b>Привет</b>")

# ХОРОШО — хелпер сам подставит parse_mode
await api.ui.respond(message, "<b>Привет</b>")

# ДОПУСТИМО — если очень нужен прямой вызов
from pyrogram import enums
await client.send_message(message.chat.id, "<b>Привет</b>",
                          parse_mode=enums.ParseMode.HTML)
```

**Правило 2. Telegram понимает не весь HTML.**
Разрешены: `b/strong`, `i/em`, `u/ins`, `s/strike/del`, `code`, `pre`,
`blockquote`, `a href`, `spoiler`, `tg-emoji`. Списков, таблиц, `<div>`,
`<br>` **нет** — перенос строки это `\n`. Неподдержанный тег = ошибка 400.

### 7.3. Экранирование: что автоматически, а что нет

`ui.esc(obj)` = `html.escape(str(obj), quote=False)` — экранирует `< > &`,
но **не кавычки**. Пригоден для текстовых узлов, не для значений атрибутов.

| Функция | Экранируется само | Сырой HTML — экранируй сам |
|---|---|---|
| `success(title, detail)` | `title` | **`detail`** |
| `error(title, detail)` | `title` | **`detail`** |
| `info(title, detail)` | `title` | **`detail`** |
| `panel(title, fields, footer)` | `title`, ключи, значения | **`footer`** |
| `processing(op, elapsed)` | `op` | — |

`detail` и `footer` намеренно оставлены сырыми, чтобы туда можно было положить
`<i>`, `<code>` и т.п. Значит, любые внешние данные там — через `esc()`:

```python
# ПЛОХО — имя пользователя с "<" сломает разметку
await ui.respond(message, ui.error("Сбой", str(exc)))

# ХОРОШО
await ui.respond(message, ui.error("Сбой", ui.esc(str(exc))))

# ХОРОШО — footer со своей разметкой и экранированными данными
await ui.respond(message, ui.panel("Отчёт", {"Город": city},
                                   footer=f"источник: {ui.esc(source)}"))
```

Значения в `panel` оборачиваются в `<code>` и экранируются автоматически —
повторный `esc()` там даст двойное экранирование (`&amp;lt;`). Не надо.

### 7.4. Длина сообщения

Лимит Telegram — 4096 **UTF-16 code units** (эмодзи считается за 2, а не за 1
символ Python). Все хелперы прогоняют результат через внутренний `_clip`,
который: считает UTF-16, не рвёт тег посередине, не рвёт HTML-сущность,
закрывает незакрытые теги и добавляет приписку `⊹ обрезано`.

Вывод: обрезать текст вручную перед `ui.respond` не нужно. Но лучше не
строить панель на 10 000 символов — обрезка потеряет хвост.

### 7.5. Полный список хелперов `api.ui`

**Конструкторы HTML (синхронные, возвращают `str`):**

| Сигнатура | Результат |
|---|---|
| `esc(obj) -> str` | Экранированный текст (`< > &`) |
| `success(title, detail=None) -> str` | Карточка `✦ title` |
| `error(title, detail=None) -> str` | Карточка `✖ title` |
| `info(title, detail=None) -> str` | Карточка `◈ title` |
| `panel(title, fields, footer=None) -> str` | Панель `▸ ключ: значение` построчно |
| `processing(op, elapsed=None) -> str` | Плашка `✦ op · 1.2s` / `⊹ выполняется…` |
| `bar(ratio, width=8) -> str` | Прогресс-бар `[███░░░░░]`, ratio 0..1 |

`fields` в `panel` — `dict` или итерируемое пар `(ключ, значение)`.

**Отправка (async):**

| Сигнатура | Поведение |
|---|---|
| `respond(message, html, reply_markup=None) -> Message \| None` | **Основной путь.** Правит исходное сообщение команды; если правка невозможна — отвечает новым |
| `edit(message, html, reply_markup=None) -> Message \| None` | Только правка. `None` = сообщение мёртвое (удалено/устарело). `MessageNotModified` глотается |
| `reply(message, html, reply_markup=None) -> Message \| None` | Ответ новым сообщением с цитатой команды |
| `delete_quietly(message \| None) -> None` | Тихое удаление, ошибки подавляются |
| `safe_send(method, *args, max_flood_wait=60, **kwargs)` | Обёртка для нестандартных вызовов: один повтор после `FloodWait`, если ожидание ≤ 60 с |

**Индикатор:**

| Сигнатура | Поведение |
|---|---|
| `StatusIndicator(message, op, delay=1.2, refresh=3.0)` | Async context manager, правит сообщение команды |
| `await status.finish(html, reply_markup=None)` | Финальный ответ тем же сообщением |
| `await status.drop()` | Удалить сообщение команды (медиа-сценарий) |
| `@with_status(op, delay=1.2)` | Декоратор для `async fn(client, message, ...) -> str` |

**Константы:** `BRAND="✦"`, `PANEL="◈"`, `DETAIL="⊹"`, `FIELD="▸"`,
`MAX_LEN=4096`, `PARSE_MODE`.

### 7.6. Сценарий A — быстрый ответ

```python
@api.on_command("hello", "Поздороваться")
async def hello(client, message):
    name = " ".join(message.command[1:]) or "мир"
    await api.ui.respond(message, api.ui.success("Привет", api.ui.esc(name)))
```

`respond` **отредактирует само сообщение команды** — в чате не остаётся
ни команды, ни лишнего сообщения. Это фирменное поведение Celestia,
не обходи его прямыми `send_message`.

### 7.7. Сценарий B — долгая операция

```python
@api.on_command("report", "Собрать отчёт")
async def report(client, message):
    async with api.ui.StatusIndicator(message, "Готовлю отчёт") as status:
        data = await slow_work()                 # может занять минуты
        await status.finish(api.ui.panel("Отчёт", data))
```

Параметры:

| Параметр | По умолчанию | Смысл |
|---|---|---|
| `op` | — | Название операции. Его задаёт модуль, дефолтной строки «Celestia думает…» в ядре нет |
| `delay` | `1.2` с | Пауза перед первым показом. Операция быстрее — индикатор **не появится вообще**, сообщение не моргнёт |
| `refresh` | `3.0` с | Как часто обновлять счётчик времени |

Что видит пользователь: `✦ Готовлю отчёт · 4.2s` / `⊹ выполняется…`.

Поведение при исключении внутри блока:
- в лог уходит `ERROR` с текстом и `DEBUG` с трейсбеком (`source` = `ui`);
- в чат уходит `ui.error("Сбой операции", …)`;
- исключение **проглатывается** — ядро и остальные модули живут;
- `asyncio.CancelledError` **пробрасывается** — иначе shutdown повиснет.

Если внутри блока уже вызван `finish()`, повторного ответа при выходе
не будет (флаг завершённости).

Тот же паттерн декоратором — функция обязана вернуть **строку HTML**:

```python
@api.on_command("report", "Собрать отчёт")     # внешний: регистрирует обёртку
@api.ui.with_status("Готовлю отчёт")           # внутренний: рисует индикатор
async def report(client, message) -> str:
    data = await slow_work()
    return api.ui.panel("Отчёт", data)
```

Порядок декораторов важен: `on_command` сверху. Возврат `None` — ошибка.

### 7.8. Сценарий C — медиа-результат

Картинку нельзя «отредактировать» в текстовое сообщение, поэтому:
отправляем файл сами, затем удаляем сообщение команды через `drop()`.

```python
@api.on_command("chart", "График")
async def chart(client, message):
    async with api.ui.StatusIndicator(message, "Рисую график") as status:
        png = await render_chart()
        bio = io.BytesIO(png)
        bio.name = "chart.png"
        # БЕЗ reply_parameters на свою команду: она будет удалена,
        # и в чате останется плашка «В ответ на удалённое сообщение».
        await api.ui.safe_send(client.send_photo, message.chat.id, bio)
        await status.drop()
```

`drop()` уже удаляет сообщение команды. Вызывать после него
`ui.delete_quietly(message)` — избыточно (не ломает, но не нужно).

Исключение — ответ на **чужое** сообщение: на него можно привязаться,
оно остаётся в чате:

```python
replied = message.reply_to_message
kwargs = {}
if replied is not None:
    kwargs["reply_parameters"] = ReplyParameters(message_id=replied.id)
await api.ui.safe_send(client.send_photo, message.chat.id, bio, **kwargs)
```

### 7.9. Кнопки: только через помощника

Инлайн-кнопки — прерогатива ботов. Вся интерактивность Celestia поэтому
живёт в панели помощника, а не в сообщениях юзербота. Параметр
`reply_markup` у `respond/edit/reply` есть, но в сообщении юзербота кнопок
не появится — используй помощника.

Два пути:

**а) свои кнопки** — `@api.on_inline` + `@api.on_callback` (раздел 4);

**б) готовая панель ядра** — так работают `.help` и `.modules`:

```python
helper = api.helper
if helper is not None and helper.username:
    results = await client.get_inline_bot_results(helper.username, "mods:0")
    if results and results.results:
        await api.ui.safe_send(client.send_inline_bot_result,
                               message.chat.id, results.query_id, results.results[0].id)
        await api.ui.delete_quietly(message)
        return
# дальше — текстовый фолбэк, если помощника нет
```

Служебные inline-маршруты ядра: `menu:main`, `mods:<страница>`, `logs:0`,
`pref:menu`, `info:<имя_модуля>`.

**Помощник опционален.** Он может быть не создан (лимит ботов у BotFather,
нет токена). Всегда предусматривай текстовый фолбэк — иначе команда у
пользователя просто не сработает.

### 7.10. PNG-карточки

Тоже ядро, импортируется напрямую:

```python
from core.renderer import render_user_card, render_system_card, status_label

png = await render_user_card(user_data, avatar_bytes)   # bytes PNG
png = await render_system_card(stats)
label = status_label(user.status, is_bot=user.is_bot)   # "Online" / "Bot" / ...
```

Обе функции выполняют Pillow в `asyncio.to_thread` — event loop не блокируется.
Шрифты ищутся лениво при первом рисовании; без системного шрифта кириллица
транслитерируется. Положи `DejaVuSans.ttf` и `DejaVuSans-Bold.ttf`
в `assets/fonts/`, чтобы имена отображались как есть.

Рендер может упасть (нет шрифта, битый файл) — оборачивай в `try` и отдавай
текстовую панель фолбэком, как это делает `visuals.py`.

### 7.11. Анти-паттерны

| Не делай | Делай вместо |
|---|---|
| `client.send_message(..., "<b>…</b>")` без `parse_mode` | `ui.respond(...)` |
| `message.reply_text(...)` напрямую | `ui.respond(...)` — правит команду, не плодит сообщения |
| `ui.error("Сбой", str(exc))` | `ui.error("Сбой", ui.esc(str(exc)))` |
| `ui.esc()` вокруг значений в `panel` | передавай как есть, там экранируется само |
| Ручная обрезка до 4096 символов | доверься `_clip` внутри хелперов |
| `<br>`, `<div>`, `<ul>` | `\n` и разрешённые теги |
| Два `StatusIndicator` на одно сообщение | один индикатор на операцию |
| `status.drop()` + `delete_quietly(message)` | только `drop()` |
| `reply_parameters` на свою команду при медиа | без него, либо якорь на чужое сообщение |
| Кнопки в сообщении юзербота | панель помощника |
| `print()` для диагностики | `api.log("INFO", …)` — попадёт в консоль, БД и веб |
| Обрезка/правка `loader.snapshot()` | это копия для чтения, не источник правды |
| Хардкод ключа/модели в коде | `api.env(...)` + дефолт-константа в модуле |
| Чтение `os.environ` напрямую | `api.env(...)` — пространство имён и общий `SHARED_` |
| Свой `aiohttp.ClientSession()` в модуле | `api.http` — прокси, таймауты и закрытие сессии бесплатно |
| `await api.http.aclose()` в `teardown()` | ничего не делай, закроет загрузчик |

---

## 8. Гарантии ядра

- **Атомарная загрузка.** Новый модуль импортируется и проходит `setup()`
  до выгрузки старого. Ошибка в `.reload` — прежняя версия продолжает работать.
- **Атомарная установка.** Файл пишется через `os.replace`; при отказе
  загрузчика прежний файл возвращается на место.
- **Хендлеры и хуки публикуются после успешного `setup()`** — двойного
  перехвата команд во время загрузки нет.
- **Откат.** При падении `setup()` снимаются хендлеры/хуки, вызывается
  `teardown()` и закрывается HTTP-сессия модуля.
- **Исключение в команде** логируется с трейсбеком и превращается в
  `ui.error` в чате; ядро продолжает работать.
- **Свой блок групп Pyrogram** на модуль (64 группы), пересечений нет.
- **Проверка владельца** для callback/inline выполняется ядром до вызова хука.

---

## 9. Ограничения

1. **Не вызывай `loader.load_file/reload/unload/toggle` из `setup()`/`teardown()`** —
   вернётся ошибка `[contract]`. Нужна горячая операция — вынеси в фоновую задачу.
2. `__module_name__` ≠ имя файла → отказ загрузки.
3. Имя `system` зарезервировано; `.dlmod` дополнительно запрещает `visuals`, `__init__`.
4. `ast.parse` при установке — проверка синтаксиса, **не песочница**.
   Модуль исполняется с полными правами процесса. Ставь только свой код.
5. `teardown()` вызывается при выгрузке/перезагрузке/откате — делай идемпотентным.
6. Префикс команд: 1–3 символа, без пробелов и без `< > & " ' \` \`.
7. Файл, положенный в `modules/custom/` вручную, появится в списке до 5 секунд
   (кэш обнаружения). `.dlmod`/`.delmod` сбрасывают кэш немедленно.
8. `.env` читается один раз при старте — изменения требуют перезапуска.
9. `api.http` не делает авто-ретраев и не проверяет адреса на «внутренность» —
   это клиент для публичных API. Retry реализует модуль, если он нужен.

---

## 10. Файловая система и данные

Модуль не пишет в `modules/builtin/`. Свои данные — в `api.config.DATA_DIR`.
Изменяемые предпочтения — через `api.db.get_setting/set_setting` с ключом,
префиксованным именем модуля (`weather.units`). Секреты и стартовые
настройки — в `.env` через `api.env`.

---

## 11. Сводка сигнатур (для ассистента)

```python
# --- регистрация ---
api.on_command(cmd: str | list[str], help_text: str = "", outgoing_only: bool = True)
api.on_inline(prefix: str)      # async (payload: str) -> (title, desc, html, markup) | None
api.on_callback(prefix: str)    # async (client, query) -> None   [client = бот]
api.add_handler(handler, group: int | None = None)

# --- доступ ---
api.client; api.db; api.ui; api.loader; api.helper
api.name: str; api.meta: dict
api.env(key: str, default: str | None = None) -> str | None
    # <MODULE>_KEY → SHARED_KEY, поиск в .env_modules + переменные окружения.
    # Файл .env ядра НЕ читается.
api.env_declare(key: str, *, required: bool = False,
                default: str | None = None, help: str = "") -> str | None
    # Объявляет настройку; ядро допишет заготовку в .env_modules
    # при установке через .dlmod. Возвращает значение.
api.proxy_enabled: bool
await api.prefix() -> str
api.log(level: str, message: str) -> None

# --- сеть (прокси из .env подставляется сам) ---
await api.http.get_json(url, **kw) -> Any
await api.http.post_json(url, json=..., **kw) -> Any
await api.http.get_text(url, encoding="utf-8", **kw) -> str
await api.http.get_bytes(url, **kw) -> bytes
await api.http.request(method, url, *, params=None, headers=None, json=None, data=None,
                       timeout=None, max_bytes=None, check=True,
                       allow_redirects=True, max_redirects=5, **extra) -> HTTPResult
async with api.http.stream(method, url, **kw) as resp: ...   # aiohttp.ClientResponse
await api.http.session() -> aiohttp.ClientSession            # закрывать НЕ нужно
# HTTPResult: .status .url .headers .body .ok .text(enc) .json() .raise_for_status()
# ошибки: from core.net import HTTPError, HTTPStatusError
# дефолты: таймаут 30 с, лимит тела 8 МБ, check=True, редиректы до 5

# --- ui: конструкторы (sync, -> str) ---
ui.esc(obj) -> str                       # < > &, БЕЗ кавычек
ui.success(title, detail=None) -> str    # detail = сырой HTML
ui.error(title, detail=None) -> str      # detail = сырой HTML
ui.info(title, detail=None) -> str       # detail = сырой HTML
ui.panel(title, fields, footer=None) -> str   # footer = сырой HTML; ключи/значения авто-esc
ui.processing(op, elapsed=None) -> str
ui.bar(ratio: float, width: int = 8) -> str

# --- ui: отправка (async) ---
await ui.respond(message, html, reply_markup=None) -> Message | None   # edit -> reply
await ui.edit(message, html, reply_markup=None) -> Message | None      # None = мёртвое
await ui.reply(message, html, reply_markup=None) -> Message | None
await ui.delete_quietly(message | None) -> None
await ui.safe_send(method, *args, max_flood_wait=60, **kwargs)

# --- ui: индикатор ---
async with ui.StatusIndicator(message, op, delay=1.2, refresh=3.0) as status:
    await status.finish(html, reply_markup=None)   # финальный ответ
    await status.drop()                            # удалить команду (медиа)

@ui.with_status(op, delay=1.2)   # fn(client, message, ...) -> str HTML

# --- PNG (ядро, async, не блокирует loop) ---
from core.renderer import render_user_card, render_system_card, status_label
await render_user_card(user_data: dict, avatar_bytes: bytes | None) -> bytes
await render_system_card(stats: dict) -> bytes
status_label(status, is_bot=False) -> str
```

**Инварианты, которые нельзя нарушать:**
1. Клиент `parse_mode=DISABLED` → HTML только через `ui.*` или явный `parse_mode`.
2. Внешний текст → `ui.esc()`; в `panel` значения экранируются сами.
3. `detail` и `footer` — сырой HTML, экранируй вручную.
4. Один ответ на команду: `respond` ИЛИ `finish` ИЛИ (`send` + `drop`).
5. Медиа — без `reply_parameters` на свою команду.
6. Кнопки — через помощника, с текстовым фолбэком при его отсутствии.
7. Никаких обращений к загрузчику из `setup()`/`teardown()`.
8. Настройки — `api.env`, дефолты — константы в модуле; в ядро имена
   провайдеров и моделей не добавляются.
9. Сеть — `api.http`, не свои сессии; прокси в коде модуля не хардкодится.
10. Настройки модуля — только в .env_modules; .env ядра модулям не виден.
    .reload перечитывает значения; прокси в .env требует полного рестарта.
11. Модуль обязан сам показать понятную ошибку при отсутствии настройки:
    интерфейс ядра не подсказывает незаполненные значения.