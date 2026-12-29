"""Визуальные команды Celestia: .info .status .help.

Результат — PNG или инлайн-карточка; исходное сообщение команды удаляется.
Поэтому результат отправляется БЕЗ reply_parameters на саму команду:
иначе в чате висит плашка «В ответ на удалённое сообщение».
Исключение — .info ответом на чужое сообщение: привязываемся к нему,
оно остаётся в чате и показывает, чей профиль запрошен.

Шаг 4:
• .info 123456 трактуется как числовой ID, а не как юзернейм;
• status.drop() уже удаляет сообщение команды — повторного удаления нет;
• psutil-процесс создаётся один раз и прогревается на setup(), поэтому
  первый .status показывает реальный CPU, а не 0%;
• если рендер PNG упал, команда отдаёт текстовую панель, а не ошибку.
"""
from __future__ import annotations

import contextlib
import io
import random
import time
from typing import Any

from pyrogram import Client, raw
from pyrogram.types import Message, ReplyParameters, User

from core.loader import ModuleAPI
from core.logs import log_event
from core.renderer import render_system_card, render_user_card, status_label

__module_name__ = "visuals"

_api: ModuleAPI | None = None
_PROC: Any = None


def _process() -> Any:
    """Единый psutil.Process: cpu_percent(interval=None) считает дельту
    между вызовами, поэтому первый вызов нужно сделать заранее."""
    global _PROC
    if _PROC is None:
        import psutil
        _PROC = psutil.Process()
        _PROC.cpu_percent(interval=None)
    return _PROC


def _reply_anchor(message: Message) -> ReplyParameters | None:
    """Якорь для ответа: только чужое сообщение, на которое ответили командой."""
    replied = message.reply_to_message
    if replied is not None and getattr(replied, "id", None):
        return ReplyParameters(message_id=replied.id)
    return None


def _parse_target(raw: str) -> int | str:
    """'123456' → int (ID), '@name'/'name' → username, 'me' → myself."""
    value = (raw or "").strip()
    if value.startswith("@"):
        value = value[1:]
    if value.lstrip("-").isdigit():
        with contextlib.suppress(ValueError):
            return int(value)
    return value


async def _resolve_target(client: Client, message: Message) -> User | None:
    """Цель .info: реплай → аргумент → я. Возвращает свежий User (со status)."""
    args = message.command[1:]
    replied = message.reply_to_message

    if replied is not None and replied.from_user is not None:
        target: int | str = replied.from_user.id
    elif args:
        target = _parse_target(args[0])
    else:
        target = "me"

    # get_users даёт актуальные status/last_online_date; в реплае они устаревшие.
    try:
        fresh = await client.get_users(target)
    except Exception as exc:  # noqa: BLE001
        log_event("DEBUG", f".info: get_users({target}) не удался: {exc}", source="visuals")
        fresh = None

    if fresh is not None:
        return fresh
    if replied is not None and replied.from_user is not None:
        return replied.from_user
    return None


async def _fetch_avatar(client: Client, user: User) -> bytes | None:
    """Аватар в память: personal_photo → photo → public_photo → фото из get_chat."""
    file_id = None
    for attr in ("personal_photo", "photo", "public_photo"):
        photo = getattr(user, attr, None)
        file_id = getattr(photo, "big_file_id", None) or getattr(photo, "small_file_id", None)
        if file_id:
            break

    if not file_id:
        try:
            chat = await client.get_chat(user.id)
            for attr in ("personal_photo", "photo", "public_photo"):
                photo = getattr(chat, attr, None)
                file_id = getattr(photo, "big_file_id", None) or getattr(photo, "small_file_id", None)
                if file_id:
                    break
        except Exception as exc:  # noqa: BLE001
            log_event("DEBUG", f".info: аватар недоступен: {exc}", source="visuals")

    if not file_id:
        return None
    try:
        buffer = await client.download_media(file_id, in_memory=True)
    except Exception as exc:  # noqa: BLE001
        log_event("DEBUG", f".info: скачивание аватара не удалось: {exc}", source="visuals")
        return None
    if buffer is None:
        return None
    return bytes(buffer.getbuffer())


async def setup(api: ModuleAPI) -> None:
    global _api
    _api = api
    with contextlib.suppress(Exception):
        _process()      # прогрев счётчика CPU до первой команды

    @api.on_command("info", "Карточка пользователя: .info [@user|id|ответом|без args]")
    async def info(client: Client, message: Message) -> None:
        ui = api.ui
        target = await _resolve_target(client, message)
        if target is None:
            await ui.respond(message, ui.error(
                "Пользователь не найден", "Проверь юзернейм/ID или ответь на сообщение."))
            return

        anchor = _reply_anchor(message)
        async with ui.StatusIndicator(message, "Рисую карточку") as status:
            me = client.me or await client.get_me()
            avatar_bytes = await _fetch_avatar(client, target)
            full_name = " ".join(
                part for part in (target.first_name, target.last_name) if part
            ) or "Deleted Account"

            dc_id = getattr(target, "dc_id", None)
            if dc_id is None:
                with contextlib.suppress(Exception):
                    dc_id = getattr(await client.get_chat(target.id), "dc_id", None)

            is_bot = bool(getattr(target, "is_bot", False))
            user_data = {
                "name": full_name,
                "username": target.username,
                "id": target.id,
                "dc_id": dc_id,
                "is_premium": bool(getattr(target, "is_premium", False)),
                "is_bot": is_bot,
                "is_owner": target.id == me.id,
                "status": status_label(getattr(target, "status", None), is_bot=is_bot),
            }

            try:
                png = await render_user_card(user_data, avatar_bytes)
            except Exception as exc:  # noqa: BLE001 — нет шрифта/сбой Pillow
                api.log("ERROR", f".info: рендер не удался: {exc}")
                await status.finish(ui.panel("Профиль", {
                    "Имя": user_data["name"],
                    "Юзернейм": f"@{target.username}" if target.username else "—",
                    "ID": user_data["id"],
                    "DC": user_data["dc_id"] or "—",
                    "Статус": user_data["status"],
                }, footer="PNG недоступен, текстовый режим"))
                return

            bio = io.BytesIO(png)
            bio.name = "celestia_info.png"
            send_kwargs: dict[str, Any] = {}
            if anchor is not None:
                send_kwargs["reply_parameters"] = anchor
            await ui.safe_send(client.send_photo, message.chat.id, bio, **send_kwargs)
            await status.drop()      # удаляет и служебный статус, и саму команду

    @api.on_command("status", "Системная карточка Celestia (PNG)")
    async def status_cmd(client: Client, message: Message) -> None:
        ui = api.ui
        loader = client.celestia_loader
        runtime = getattr(client, "celestia_runtime", None)
        started_at = getattr(runtime, "started_at", time.time())

        async with ui.StatusIndicator(message, "Собираю метрики") as status:
            started = time.perf_counter()
            await client.invoke(raw.functions.Ping(ping_id=random.getrandbits(63)))
            ping_ms = (time.perf_counter() - started) * 1000

            uptime_s = int(time.time() - started_at)
            hours, rem = divmod(uptime_s, 3600)
            minutes, seconds = divmod(rem, 60)

            ram_percent = ram_used_mb = cpu_percent = 0.0
            try:
                import psutil
                proc = _process()
                ram_used_mb = proc.memory_info().rss / (1024 * 1024)
                ram_percent = float(psutil.virtual_memory().percent)
                cpu_percent = float(proc.cpu_percent(interval=None))
            except Exception:  # noqa: BLE001 — экзотические окружения
                pass

            from core import __version__
            stats = {
                "uptime": f"{hours:02d}:{minutes:02d}:{seconds:02d}",
                "ping_ms": round(ping_ms),
                "modules_active": sum(1 for item in loader.snapshot() if item["loaded"]),
                "prefix": await api.db.get_prefix(),
                "version": __version__,
                "ram_percent": ram_percent,
                "ram_used_mb": ram_used_mb,
                "cpu_percent": cpu_percent,
                "online": True,
            }

            try:
                png = await render_system_card(stats)
            except Exception as exc:  # noqa: BLE001
                api.log("ERROR", f".status: рендер не удался: {exc}")
                await status.finish(ui.panel("Celestia", {
                    "Аптайм": stats["uptime"],
                    "Задержка": f"{stats['ping_ms']} ms",
                    "Модули": stats["modules_active"],
                    "Префикс": stats["prefix"],
                    "Память": f"{ram_used_mb:.1f} MB",
                    "CPU": f"{cpu_percent:.0f}%",
                }, footer="PNG недоступен, текстовый режим"))
                return

            bio = io.BytesIO(png)
            bio.name = "celestia_status.png"
            # Без reply_parameters: команда будет удалена.
            await ui.safe_send(client.send_photo, message.chat.id, bio)
            await status.drop()

    @api.on_command("help", "Панель управления и список команд")
    async def help_cmd(client: Client, message: Message) -> None:
        ui = api.ui
        helper = getattr(client, "celestia_helper", None)
        loader = client.celestia_loader

        if helper is not None and helper.username:
            try:
                results = await client.get_inline_bot_results(helper.username, "help")
                if results is not None and getattr(results, "results", None):
                    await ui.safe_send(
                        client.send_inline_bot_result,
                        message.chat.id,
                        results.query_id,
                        results.results[0].id,
                    )
                    await ui.delete_quietly(message)
                    return
            except Exception as exc:  # noqa: BLE001
                api.log("DEBUG", f".help: инлайн недоступен: {exc}")

        # Фолбэк: текстовая панель правкой самой команды (её не удаляем).
        prefix = await api.db.get_prefix()
        fields: dict[str, str] = {}
        for mod in loader.snapshot():
            if not mod["loaded"]:
                continue
            for cmd in mod["commands"]:
                fields[f"{prefix}{cmd['name']}"] = cmd["help"] or "—"
        await ui.respond(message, ui.panel(
            "Команды Celestia", fields or {"пусто": "команд нет"},
            footer="инлайн-панель недоступна"))


async def teardown() -> None:
    global _api, _PROC
    _api = None
    _PROC = None