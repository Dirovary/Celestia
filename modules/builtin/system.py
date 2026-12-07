"""Системные команды Celestia.

.ping .dlmod .reload .unload .delmod .modules .prefix .stop
Все текстовые ответы редактируют исходное сообщение команды.
.dlmod умеет ставить модуль ответом на .py файл ИЛИ по https-ссылке.
Модуль защищён от выгрузки и удаления.
"""

from __future__ import annotations

import ast
import asyncio
import random
import re
import time
from pathlib import Path
from urllib.parse import urlparse, urlunparse

import aiohttp
from pyrogram import Client, raw
from pyrogram.types import Message

from core.loader import ModuleAPI, ModuleLoadError
from core.logs import broker, log_event

__module_name__ = "system"

NAME_RE = re.compile(r"^[A-Za-z_]\w{0,63}$")
URL_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)

MAX_MODULE_BYTES = 512 * 1024          # лимит для файла из Telegram
MAX_URL_BYTES = 2 * 1024 * 1024        # лимит для скачивания по ссылке
URL_TIMEOUT = 15                       # секунд на весь запрос
URL_CHUNK = 64 * 1024

# Имена, которые нельзя перекрывать кастомным модулем.
RESERVED_NAMES = frozenset({"system", "visuals", "__init__"})

_api: ModuleAPI | None = None


class SourceError(Exception):
    """Понятная ошибка источника модуля — показывается как ui.error."""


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
    """Только https; страницы GitHub blob/raw → raw.githubusercontent.com."""
    url = (raw_url or "").strip().strip("<>")
    parsed = urlparse(url)

    if parsed.scheme.lower() != "https":
        raise SourceError("Поддерживаются только https:// ссылки.")

    host = (parsed.netloc or "").lower()
    if not host:
        raise SourceError("В ссылке не указан хост.")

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

    return urlunparse(("https", host, path, "", parsed.query, ""))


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
        raise SourceError(
            f"Это не Python-код (строка {exc.lineno}): {exc.msg}"
        ) from None
    return code


async def _download_url(url: str) -> bytes:
    """Скачивание по ссылке: статус 200, лимит 2 МБ, таймаут 15 с."""
    timeout = aiohttp.ClientTimeout(total=URL_TIMEOUT)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(url, allow_redirects=True, max_redirects=5) as response:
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
    except asyncio.TimeoutError:
        raise SourceError(f"Сервер не ответил за {URL_TIMEOUT} секунд.") from None
    except aiohttp.ClientError as exc:
        raise SourceError(f"Сеть недоступна: {type(exc).__name__}") from None


async def _install(loader, name: str, code: str) -> tuple[str, str]:
    """Запись в custom/ → загрузка → БД → LogBroker/веб. Возвращает (name, команды)."""
    target = loader.config.CUSTOM_DIR / f"{name}.py"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(code, encoding="utf-8")

    try:
        record = await loader.load_file(target, kind="custom")
    except ModuleLoadError as exc:
        target.unlink(missing_ok=True)
        raise SourceError(f"Модуль отклонён [{exc.stage}]: {exc.detail}") from None

    await loader.db.set_module_enabled(name, True)
    await loader.push_state()
    broker.publish({"type": "state", "modules": loader.snapshot(), "ts": time.time()})

    helper = getattr(loader.client, "celestia_helper", None)
    if helper is not None:
        try:
            await helper._push_web_state()
        except Exception:  # noqa: BLE001 — веб не должен ронять установку
            pass

    return record.name, ", ".join(record.commands) or "—"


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

        # --- 1. Определяем источник: аргумент-ссылка → ссылка в реплае → файл ---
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
            buffer = await client.download_media(reply, in_memory=True)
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
                await status.finish(ui.error(f"Сбой [{exc.stage}]", ui.esc(exc.detail)))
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
            broker.publish({"type": "state", "modules": loader.snapshot(), "ts": time.time()})
            log_event("INFO", f"Модуль удалён: {name}", source="system")

            detail = "Выгружен, запись в БД и файл удалены." if removed_file \
                else "Выгружен, запись в БД удалена (файл отсутствовал)."
            await status.finish(ui.success(f"Модуль {name} удалён", detail))

    @api.on_command("modules", "Список модулей и их состояние")
    async def modules_list(client: Client, message: Message) -> None:
        ui = api.ui
        loader = client.celestia_loader
        snapshot = loader.snapshot()
        fields = {}
        for mod in snapshot:
            mark = "🟢" if mod["loaded"] else "🔴"
            cmds = ", ".join(c["name"] for c in mod["commands"]) or "—"
            fields[f"{mark} {mod['name']}"] = cmds
        active = sum(1 for m in snapshot if m["loaded"])
        await ui.respond(message, ui.panel(
            "Модули", fields or {"пусто": "нет модулей"},
            footer=f"активно {active} из {len(snapshot)}"))

    @api.on_command("prefix", "Показать или сменить префикс (1–3 символа)")
    async def prefix_cmd(client: Client, message: Message) -> None:
        ui = api.ui
        args = message.command[1:]
        current = await api.db.get_prefix()
        if not args:
            await ui.respond(message, ui.panel("Префикс", {
                "Текущий": current,
                "Смена": f"{current}prefix <новый>",
            }))
            return

        value = args[0]
        if not 1 <= len(value) <= 3 or any(ch.isspace() for ch in value):
            await ui.respond(message, ui.error(
                "Неверный префикс", "Допустимо 1–3 символа без пробелов."))
            return

        await api.db.set_setting("prefix", value)
        broker.publish({"type": "prefix", "prefix": value})
        helper = getattr(client, "celestia_helper", None)
        if helper is not None:
            try:
                await helper._push_web_state()
            except Exception:  # noqa: BLE001
                pass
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