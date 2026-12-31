"""Системные команды Celestia.

.ping .dlmod .reload .unload .delmod .modules .prefix .stop

Все текстовые ответы редактируют исходное сообщение команды.
.modules открывает ту же интерактивную панель, что кнопка «◈ Модули» в .help
(инлайн-запрос «mods:0»); без помощника — текстовый фолбэк.
.dlmod умеет ставить модуль ответом на .py файл ИЛИ по https-ссылке.

Безопасность загрузки по ссылке:
• только https, только порт 443, без логина/пароля в URL;
• редиректы вручную (allow_redirects=False): каждый хоп проходит check_url;
• DNS проверяется в момент подключения (_GuardedResolver) — внутренние
  адреса недоступны, окно для DNS rebinding закрыто;
• trust_env=False: переменные HTTP(S)_PROXY не могут увести запрос в обход
  проверок;
• лимиты 512 КБ (файл) / 2 МБ (ссылка), UTF-8, ast.parse.

Установка атомарна: файл подменяется через os.replace, при отказе загрузчика
прежняя версия возвращается на место, а рабочий модуль остаётся в памяти.
После успешной установки загрузчик дописывает заготовки настроек модуля
в .env_modules (install=True).

Помни: ast.parse — проверка синтаксиса, не песочница. Установленный модуль
исполняется с полными правами процесса; ставь только свой код.
"""
from __future__ import annotations

import ast
import asyncio
import contextlib
import os
import random
import re
import time
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse, urlunparse

import aiohttp
from aiohttp.resolver import AbstractResolver
from pyrogram import Client, raw
from pyrogram.types import Message

from core.loader import ModuleAPI, ModuleLoadError
from core.logs import log_event
from core.security import (
    MAX_REDIRECTS,
    UnsafeURL,
    check_url,
    normalize_prefix,
    resolve_public,
)

__module_name__ = "system"

NAME_RE = re.compile(r"^[A-Za-z_]\w{0,63}$")
URL_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)

MAX_MODULE_BYTES = 512 * 1024          # лимит для файла из Telegram
MAX_URL_BYTES = 2 * 1024 * 1024        # лимит для скачивания по ссылке
URL_TIMEOUT = 15                       # секунд на всю цепочку редиректов
URL_CHUNK = 64 * 1024
REDIRECT_CODES = frozenset({301, 302, 303, 307, 308})

# Инлайн-запрос интерактивной панели модулей (см. InlineBot._inline_card).
MODULES_INLINE_QUERY = "mods:0"

# Имена, которые нельзя перекрывать кастомным модулем.
RESERVED_NAMES = frozenset({"system", "visuals", "__init__"})

_api: ModuleAPI | None = None


class SourceError(Exception):
    """Понятная ошибка источника модуля — показывается как ui.error."""


class _GuardedResolver(AbstractResolver):
    """Резолвер aiohttp: подключаемся только к проверенным публичным IP."""

    async def resolve(self, host: str, port: int = 0, family: int = 0) -> list[dict[str, Any]]:
        records = await resolve_public(host, port)
        if family:
            filtered = [r for r in records if r["family"] == family]
            if filtered:
                records = filtered
        return records

    async def close(self) -> None:
        return None


# --------------------------------------------------------------------------
# Хелперы разбора ссылки
# --------------------------------------------------------------------------
def _find_url(text: str | None) -> str | None:
    """Первая http(s)-ссылка в тексте (для реплая без файла)."""
    if not text:
        return None
    match = URL_RE.search(str(text))
    if match is None:
        return None
    return match.group(0).rstrip(").,;:!?'\"")


def _normalize_url(raw_url: str) -> str:
    """Политика безопасности + страницы GitHub blob/raw → raw.githubusercontent.com."""
    url = (raw_url or "").strip().strip("<>")
    try:
        check_url(url)
    except UnsafeURL as exc:
        raise SourceError(str(exc)) from None

    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    path = parsed.path

    if host in {"github.com", "www.github.com"}:
        parts = [part for part in path.split("/") if part]
        if len(parts) >= 5 and parts[2] in {"blob", "raw"}:
            owner, repo, _kind, ref = parts[:4]
            rest = "/".join(parts[4:])
            host = "raw.githubusercontent.com"
            path = f"/{owner}/{repo}/{ref}/{rest}"
        else:
            raise SourceError(
                "Нужна ссылка на сам файл (…/blob/… или …/raw/…), "
                "а не на страницу репозитория."
            )
    elif host in {"githubusercontent.com", "www.githubusercontent.com"}:
        host = "raw.githubusercontent.com"

    final = urlunparse(("https", host, path, "", parsed.query, ""))
    try:
        check_url(final)
    except UnsafeURL as exc:
        raise SourceError(str(exc)) from None
    return final


def _name_from_url(url: str) -> str:
    """Безопасное имя модуля из конца пути ссылки."""
    file_name = Path(urlparse(url).path).name
    if not file_name.lower().endswith(".py"):
        raise SourceError("Ссылка должна вести на файл с расширением .py")
    stem = file_name[:-3]
    if not NAME_RE.match(stem):
        raise SourceError("Имя модуля: буквы, цифры и _ (до 64 символов).")
    if stem in RESERVED_NAMES:
        raise SourceError(f"Имя {stem} защищено — выбери другое.")
    return stem


def _decode_code(data: bytes, limit: int) -> str:
    """Размер → UTF-8 → непустой → ast.parse (отсекает HTML-страницы 404)."""
    if len(data) > limit:
        raise SourceError(f"Файл слишком большой (лимит {limit // 1024} КБ).")
    try:
        code = data.decode("utf-8")
    except UnicodeDecodeError:
        raise SourceError("Файл не в кодировке UTF-8.") from None

    code = code.lstrip("\ufeff")  # BOM ломает ast.parse
    if not code.strip():
        raise SourceError("Файл пустой.")
    try:
        ast.parse(code)
    except SyntaxError as exc:
        raise SourceError(f"Это не Python-код (строка {exc.lineno}): {exc.msg}") from None
    return code


async def _download_url(url: str) -> bytes:
    """Скачивание: проверка каждого редиректа, публичные IP, лимит 2 МБ."""
    timeout = aiohttp.ClientTimeout(total=URL_TIMEOUT)
    connector = aiohttp.TCPConnector(
        resolver=_GuardedResolver(), limit=2, ttl_dns_cache=0
    )
    current = url
    try:
        async with asyncio.timeout(URL_TIMEOUT):
            async with aiohttp.ClientSession(
                timeout=timeout, connector=connector, trust_env=False
            ) as session:
                for hop in range(MAX_REDIRECTS + 1):
                    try:
                        check_url(current)
                    except UnsafeURL as exc:
                        raise SourceError(str(exc)) from None

                    async with session.get(current, allow_redirects=False) as response:
                        if response.status in REDIRECT_CODES:
                            location = response.headers.get("Location")
                            if not location:
                                raise SourceError(
                                    f"HTTP {response.status} без заголовка Location.")
                            if hop >= MAX_REDIRECTS:
                                raise SourceError(
                                    f"Слишком много редиректов (больше {MAX_REDIRECTS}).")
                            current = urljoin(current, location)
                            continue

                        if response.status != 200:
                            raise SourceError(f"Сервер ответил HTTP {response.status}.")

                        declared = response.headers.get("Content-Length")
                        if declared and declared.isdigit() and int(declared) > MAX_URL_BYTES:
                            raise SourceError("Файл больше 2 МБ (по Content-Length).")

                        chunks: list[bytes] = []
                        total = 0
                        async for chunk in response.content.iter_chunked(URL_CHUNK):
                            total += len(chunk)
                            if total > MAX_URL_BYTES:
                                raise SourceError("Файл больше 2 МБ.")
                            chunks.append(chunk)
                        return b"".join(chunks)
                raise SourceError(f"Слишком много редиректов (больше {MAX_REDIRECTS}).")
    except TimeoutError:
        raise SourceError(f"Сервер не ответил за {URL_TIMEOUT} секунд.") from None
    except UnsafeURL as exc:
        raise SourceError(str(exc)) from None
    except aiohttp.ClientError as exc:
        raise SourceError(f"Сеть недоступна: {type(exc).__name__}") from None


async def _install(loader, name: str, code: str) -> tuple[str, str]:
    """Атомарная запись в custom/ → загрузка → состояние.

    Возвращает (name, команды). При отказе загрузчика прежний файл
    возвращается на место, а уже загруженный модуль остаётся работать.
    install=True: после успешной загрузки ядро допишет заготовки настроек
    модуля в .env_modules.
    """
    target = loader.config.CUSTOM_DIR / f"{name}.py"
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")   # не попадает в glob("*.py")

    previous: bytes | None = None
    if target.exists():
        try:
            previous = target.read_bytes()
        except OSError:
            previous = None

    try:
        tmp.write_text(code, encoding="utf-8")
        os.replace(tmp, target)
    except OSError as exc:
        tmp.unlink(missing_ok=True)
        raise SourceError(f"Не удалось записать файл модуля: {exc}") from None

    try:
        record = await loader.load_file(target, kind="custom", install=True)
    except ModuleLoadError as exc:
        restored = False
        if previous is not None:
            try:
                tmp.write_bytes(previous)
                os.replace(tmp, target)
                restored = True
            except OSError:
                restored = False
        else:
            target.unlink(missing_ok=True)
        detail = f"Модуль отклонён [{exc.stage}]: {exc.detail}"
        if restored:
            detail += "\nПрежняя версия файла сохранена, рабочий модуль не тронут."
        raise SourceError(detail) from None
    finally:
        tmp.unlink(missing_ok=True)

    await loader.push_state()
    return record.name, ", ".join(record.commands) or "—"


async def _send_inline_panel(client: Client, message: Message, ui, query: str) -> bool:
    """Отправляет инлайн-панель помощника и удаляет сообщение команды.

    True — панель ушла; False — помощника нет или инлайн недоступен,
    вызывающий должен показать текстовый фолбэк.
    """
    helper = getattr(client, "celestia_helper", None)
    if helper is None or not getattr(helper, "username", None):
        return False
    try:
        results = await client.get_inline_bot_results(helper.username, query)
        if results is None or not getattr(results, "results", None):
            return False
        # Без reply_parameters: сообщение команды будет удалено.
        await ui.safe_send(
            client.send_inline_bot_result,
            message.chat.id,
            results.query_id,
            results.results[0].id,
        )
    except Exception as exc:  # noqa: BLE001
        log_event("DEBUG", f"инлайн-панель {query!r} недоступна: {exc}", source="system")
        return False
    await ui.delete_quietly(message)
    return True


# --------------------------------------------------------------------------
# Команды
# --------------------------------------------------------------------------
async def setup(api: ModuleAPI) -> None:
    global _api
    _api = api

    @api.on_command("ping", "Задержка до Telegram, аптайм и память")
    async def ping(client: Client, message: Message) -> None:
        started = time.perf_counter()
        await client.invoke(raw.functions.Ping(ping_id=random.getrandbits(63)))
        ping_ms = (time.perf_counter() - started) * 1000

        runtime = getattr(client, "celestia_runtime", None)
        uptime_s = time.time() - getattr(runtime, "started_at", time.time())
        minutes, seconds = divmod(int(uptime_s), 60)
        hours, minutes = divmod(minutes, 60)

        ram_line = "н/д"
        try:
            import psutil
            proc = psutil.Process()
            ram_mb = proc.memory_info().rss / (1024 * 1024)
            ram_line = f"{ram_mb:.1f} MB"
        except Exception:  # noqa: BLE001 — экзотические окружения
            pass

        await api.ui.respond(message, api.ui.panel("Pong", {
            "Задержка": f"{ping_ms:.0f} ms",
            "Аптайм": f"{hours:02d}:{minutes:02d}:{seconds:02d}",
            "Память": ram_line,
        }, footer="Celestia core"))

    @api.on_command(
        "dlmod",
        "Установить модуль: ответом на .py файл или .dlmod <https-ссылка>",
    )
    async def dlmod(client: Client, message: Message) -> None:
        ui = api.ui
        loader = client.celestia_loader
        args = message.command[1:]
        reply = message.reply_to_message
        document = getattr(reply, "document", None) if reply else None

        # --- 1. Источник: аргумент-ссылка → ссылка в реплае → файл ---
        raw_url = None
        if args:
            raw_url = args[0] if URL_RE.match(args[0]) else None
            if raw_url is None:
                await ui.respond(message, ui.error(
                    "Неверный аргумент",
                    "Ожидается https-ссылка на .py или ответ на файл с .py",
                ))
                return
        elif document is None and reply is not None:
            raw_url = _find_url(reply.text or reply.caption)

        # --- 2a. Установка по ссылке ---
        if raw_url is not None:
            try:
                url = _normalize_url(raw_url)
                name = _name_from_url(url)
            except SourceError as exc:
                await ui.respond(message, ui.error("Ссылка не подходит", ui.esc(str(exc))))
                return

            if (loader.config.BUILTIN_DIR / f"{name}.py").exists():
                await ui.respond(message, ui.error(
                    "Имя занято", f"{ui.esc(name)} — встроенный модуль."))
                return

            async with ui.StatusIndicator(message, f"Скачиваю {name}") as status:
                try:
                    data = await _download_url(url)
                    code = _decode_code(data, MAX_URL_BYTES)
                    installed, commands = await _install(loader, name, code)
                except SourceError as exc:
                    await status.finish(ui.error("Установка не удалась", ui.esc(str(exc))))
                    return

                log_event("INFO", f"Модуль установлен по ссылке: {installed}", source="system")
                await status.finish(ui.success(
                    f"Модуль {installed} установлен",
                    f"Источник: {ui.esc(urlparse(url).netloc)} · Команды: {ui.esc(commands)}",
                ))
            return

        # --- 2b. Классический сценарий: ответом на .py файл ---
        if document is None:
            await ui.respond(message, ui.error(
                "Нет источника",
                "Ответь командой на .py файл или передай ссылку: .dlmod <https-ссылка>",
            ))
            return

        file_name = document.file_name or "module.py"
        if not file_name.lower().endswith(".py"):
            await ui.respond(message, ui.error("Неверный формат", "Ожидается файл .py"))
            return

        stem = Path(file_name).stem
        if not NAME_RE.match(stem):
            await ui.respond(message, ui.error(
                "Недопустимое имя", "Разрешены буквы, цифры и _ (до 64 символов)."))
            return
        if stem in RESERVED_NAMES:
            await ui.respond(message, ui.error("Имя занято", f"{ui.esc(stem)} — защищённое имя."))
            return
        if (loader.config.BUILTIN_DIR / f"{stem}.py").exists():
            await ui.respond(message, ui.error(
                "Имя занято", f"{ui.esc(stem)} — встроенный модуль."))
            return
        if (document.file_size or 0) > MAX_MODULE_BYTES:
            await ui.respond(message, ui.error("Файл слишком большой", "Лимит 512 КБ."))
            return

        async with ui.StatusIndicator(message, "Загрузка модуля") as status:
            try:
                buffer = await client.download_media(reply, in_memory=True)
            except Exception as exc:  # noqa: BLE001
                await status.finish(ui.error("Скачивание не удалось", ui.esc(str(exc))))
                return
            if buffer is None:
                await status.finish(ui.error(
                    "Скачивание не удалось", "Telegram вернул пустой файл."))
                return

            try:
                code = _decode_code(bytes(buffer.getbuffer()), MAX_MODULE_BYTES)
                installed, commands = await _install(loader, stem, code)
            except SourceError as exc:
                await status.finish(ui.error("Установка не удалась", ui.esc(str(exc))))
                return

            log_event("INFO", f"Модуль установлен из файла: {installed}", source="system")
            await status.finish(ui.success(
                f"Модуль {installed} установлен", f"Команды: {ui.esc(commands)}"))

    @api.on_command("reload", "Перезагрузить модуль: .reload <имя>")
    async def reload_module(client: Client, message: Message) -> None:
        ui = api.ui
        args = message.command[1:]
        if not args:
            await ui.respond(message, ui.error("Нет имени", "Использование: .reload <имя>"))
            return

        name = args[0]
        loader = client.celestia_loader
        async with ui.StatusIndicator(message, f"Перезагрузка {name}") as status:
            try:
                record = await loader.reload(name)
            except ModuleLoadError as exc:
                await status.finish(ui.error(
                    f"Сбой [{exc.stage}]",
                    ui.esc(exc.detail) + "\n<i>⊹ прежняя версия модуля не тронута.</i>",
                ))
                return
            await status.finish(ui.success(
                f"Модуль {name} перезагружен",
                f"Команды: {ui.esc(', '.join(record.commands) or '—')}"))

    @api.on_command("unload", "Выгрузить модуль: .unload <имя>")
    async def unload_module(client: Client, message: Message) -> None:
        ui = api.ui
        args = message.command[1:]
        if not args:
            await ui.respond(message, ui.error("Нет имени", "Использование: .unload <имя>"))
            return

        name = args[0]
        if name == "system":
            await ui.respond(message, ui.error("Защищено", "Системный модуль нельзя выгрузить."))
            return

        loader = client.celestia_loader
        ok = await loader.unload(name)
        await loader.push_state()
        if ok:
            await ui.respond(message, ui.success(f"Модуль {name} выключен",
                                                 "Состояние сохранено в БД."))
        else:
            await ui.respond(message, ui.error("Не найдено", f"Модуль {ui.esc(name)} не загружен."))

    @api.on_command("delmod", "Удалить custom-модуль с диска: .delmod <имя>")
    async def delmod(client: Client, message: Message) -> None:
        ui = api.ui
        args = message.command[1:]
        if not args:
            await ui.respond(message, ui.error(
                "Нет имени", "Использование: .delmod <имя_модуля>"))
            return

        name = args[0]
        loader = client.celestia_loader

        if name == "system":
            await ui.respond(message, ui.error(
                "Защищено", "Системный модуль удалить нельзя."))
            return
        if not NAME_RE.match(name):
            await ui.respond(message, ui.error(
                "Недопустимое имя", "Разрешены буквы, цифры и _ (до 64 символов)."))
            return

        builtin_path = loader.config.BUILTIN_DIR / f"{name}.py"
        record = loader.records.get(name)
        if builtin_path.exists() or (record is not None and record.kind == "builtin"):
            await ui.respond(message, ui.error(
                "Встроенный модуль защищён",
                f"{ui.esc(name)} лежит в modules/builtin/ — удаление запрещено."))
            return

        custom_path = loader.config.CUSTOM_DIR / f"{name}.py"
        if not custom_path.exists() and record is None:
            await ui.respond(message, ui.error(
                "Модуль не найден", f"{ui.esc(name)} отсутствует в modules/custom/."))
            return

        async with ui.StatusIndicator(message, f"Удаление {name}") as status:
            try:
                await loader.unload(name, keep_state=True)
            except Exception as exc:  # noqa: BLE001
                log_event("WARNING", f".delmod: выгрузка {name}: {exc}", source="system")

            # forget не вызывает teardown повторно, если модуль уже выгружен
            await loader.forget(name)
            await api.db.delete_module_state(name)

            removed_file = False
            try:
                if custom_path.exists():
                    custom_path.unlink()
                    removed_file = True
            except OSError as exc:
                await status.finish(ui.error("Файл не удалён", ui.esc(str(exc))))
                return

            await loader.push_state()
            log_event("INFO", f"Модуль удалён: {name}", source="system")
            detail = "Выгружен, запись в БД и файл удалены." if removed_file \
                else "Выгружен, запись в БД удалена (файл отсутствовал)."
            await status.finish(ui.success(f"Модуль {name} удалён", detail))

    @api.on_command("modules", "Интерактивный список модулей (карточки и переключение)")
    async def modules_list(client: Client, message: Message) -> None:
        ui = api.ui
        loader = client.celestia_loader

        # Основной режим: та же панель, что кнопка «◈ Модули» в .help.
        if await _send_inline_panel(client, message, ui, MODULES_INLINE_QUERY):
            return

        # Фолбэк: текстовая панель правкой самой команды (её не удаляем).
        snapshot = loader.snapshot()
        fields: dict[str, str] = {}
        for number, mod in enumerate(snapshot, start=1):
            mark = "🟢" if mod["loaded"] else "🔴"
            version = str(mod.get("version") or "")
            ver = f" v{version}" if version else ""
            cmds = ", ".join(c["name"] for c in mod["commands"]) or "—"
            fields[f"{number}. {mark} {mod['name']}{ver}"] = cmds
        active = sum(1 for m in snapshot if m["loaded"])
        await ui.respond(message, ui.panel(
            "Модули", fields or {"пусто": "нет модулей"},
            footer=f"активно {active} из {len(snapshot)} · помощник недоступен"))

    @api.on_command("prefix", "Показать или сменить префикс (1–3 символа)")
    async def prefix_cmd(client: Client, message: Message) -> None:
        ui = api.ui
        loader = client.celestia_loader
        args = message.command[1:]
        current = await api.db.get_prefix()

        if not args:
            await ui.respond(message, ui.panel("Префикс", {
                "Текущий": current,
                "Смена": f"{current}prefix <новый>",
            }))
            return

        try:
            value = normalize_prefix(args[0])
        except ValueError as exc:
            await ui.respond(message, ui.error("Неверный префикс", ui.esc(str(exc))))
            return

        await api.db.set_setting("prefix", value)
        await loader.push_state()
        helper = getattr(client, "celestia_helper", None)
        if helper is not None:
            with contextlib.suppress(Exception):
                await helper._push_web_state()
        log_event("INFO", f"Префикс изменён: {value}", source="system")
        await ui.respond(message, ui.success("Префикс обновлён", f"Новый: {ui.esc(value)}"))

    @api.on_command("stop", "Мягко остановить Celestia из чата")
    async def stop_cmd(client: Client, message: Message) -> None:
        ui = api.ui
        runtime = getattr(client, "celestia_runtime", None)
        if runtime is None:
            await ui.respond(message, ui.error(
                "Останов недоступен", "Ядро не передало событие завершения."))
            return

        await ui.respond(message, ui.success(
            "Celestia останавливается", "Ядро гасит сервисы в обратном порядке."))
        log_event("INFO", "Получена команда .stop — инициирую штатный shutdown.", source="system")
        runtime.request_stop("команда .stop")


async def teardown() -> None:
    global _api
    _api = None