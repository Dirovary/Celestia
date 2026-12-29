"""Фирменный HTML-движок ответов Celestia.

Текстовые ответы редактируют ИСХОДНОЕ сообщение команды (message.edit_text).
Отправка нового сообщения — только безопасный откат.
StatusIndicator при долгих операциях тоже правит исходное сообщение.

Обрезка HTML безопасна: считается в UTF-16 code units (как у Telegram),
не рвёт теги и сущности, закрывает всё, что осталось открытым.
"""
from __future__ import annotations

import asyncio
import contextlib
import functools
import html
import re
import time
import traceback
from typing import Any, Awaitable, Callable, Iterable, Mapping

from pyrogram import enums
from pyrogram.errors import FloodWait, MessageIdInvalid, MessageNotModified
from pyrogram.types import InlineKeyboardMarkup, Message

from core.logs import log_event

PARSE_MODE = enums.ParseMode.HTML
MAX_LEN = 4096

BRAND = "✦"
PANEL = "◈"
DETAIL = "⊹"
FIELD = "▸"

# Ошибки, при которых правка бессмысленна — уходим в reply или молча стоп.
_EDIT_DEAD = ("MESSAGE_ID_INVALID", "MESSAGE_DELETE", "MESSAGE_TOO_OLD",
              "MESSAGE_EDIT_TIME_EXPIRED", "MESSAGE_AUTHOR_REQUIRED")

_TAG_RE = re.compile(r"<(/?)([a-zA-Z][a-zA-Z0-9]*)(?:\s[^<>]*)?(/?)>")
_TRUNC_NOTE = "\n<i>⊹ обрезано</i>"
_TRUNC_RESERVE = 128          # запас под хвост-примечание и закрывающие теги


def esc(obj: Any) -> str:
    """Экранирование внешнего текста — ОБЯЗАТЕЛЬНО для всего пользовательского."""
    return html.escape(str(obj if obj is not None else ""), quote=False)


def bar(ratio: float, width: int = 8) -> str:
    ratio = max(0.0, min(1.0, float(ratio)))
    filled = int(round(ratio * width))
    return "[" + "█" * filled + "░" * (width - filled) + "]"


def _utf16_len(text: str) -> int:
    """Telegram считает лимит в UTF-16 code units, а не в символах Python."""
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


def _open_tags(text: str) -> list[str]:
    stack: list[str] = []
    for match in _TAG_RE.finditer(text):
        closing, tag, self_closing = match.group(1), match.group(2).lower(), match.group(3)
        if self_closing or tag in {"br", "hr"}:
            continue
        if closing:
            if tag in stack:
                while stack and stack.pop() != tag:
                    pass
        else:
            stack.append(tag)
    return stack


def _clip(text: str, limit: int = MAX_LEN) -> str:
    if _utf16_len(text) <= limit:
        return text

    budget = max(0, limit - _TRUNC_RESERVE)
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if _utf16_len(text[:mid]) <= budget:
            lo = mid
        else:
            hi = mid - 1

    head = text[:lo]
    # не оставляем половинку тега
    if head.rfind("<") > head.rfind(">"):
        head = head[: head.rfind("<")]
    # не оставляем половинку HTML-сущности (&amp без ';')
    amp = head.rfind("&")
    if amp != -1 and ";" not in head[amp:]:
        head = head[:amp]
    head = head.rstrip()

    closers = "".join(f"</{tag}>" for tag in reversed(_open_tags(head)))
    return head + _TRUNC_NOTE + closers


def _card(symbol: str, title: str, detail: str | None = None) -> str:
    body = f"<b>{symbol} {esc(title)}</b>"
    if detail:
        body += f"\n{DETAIL} {detail}"
    return _clip(f"<blockquote>{body}</blockquote>")


def success(title: str, detail: str | None = None) -> str:
    return _card(BRAND, title, detail)


def error(title: str, detail: str | None = None) -> str:
    return _card("✖", title, detail)


def info(title: str, detail: str | None = None) -> str:
    return _card(PANEL, title, detail)


def processing(op: str, elapsed: float | None = None) -> str:
    tail = f" · <code>{elapsed:.1f}s</code>" if elapsed is not None else ""
    return _clip(
        f"<blockquote><b>{BRAND} {esc(op)}</b>{tail}\n{DETAIL} выполняется…</blockquote>"
    )


def panel(
    title: str,
    fields: Mapping[str, Any] | Iterable[tuple[str, Any]],
    footer: str | None = None,
) -> str:
    pairs = fields.items() if isinstance(fields, Mapping) else fields
    lines = [f"<b>{PANEL} {esc(title)}</b>"]
    for key, value in pairs:
        lines.append(f"{FIELD} {esc(key)}: <code>{esc(value)}</code>")
    body = "\n".join(lines)
    if footer:
        body += f"\n<i>{DETAIL} {footer}</i>"
    return _clip(f"<blockquote>{body}</blockquote>")


async def safe_send(
    method: Callable[..., Awaitable[Any]],
    *args: Any,
    max_flood_wait: int = 60,
    **kwargs: Any,
) -> Any:
    """Обёртка для нестандартных Telegram-вызовов: один повтор после FloodWait."""
    try:
        return await method(*args, **kwargs)
    except FloodWait as exc:
        wait = int(getattr(exc, "value", 0) or 0)
        if wait > max_flood_wait:
            raise
        await asyncio.sleep(wait + 0.5)
        return await method(*args, **kwargs)


def _is_dead_edit(exc: BaseException) -> bool:
    if isinstance(exc, MessageIdInvalid):
        return True
    name = type(exc).__name__
    text = str(exc).upper()
    if name in {"MessageDelete", "MessageDeleteForbidden", "MessageTooOld"}:
        return True
    return any(marker in text for marker in _EDIT_DEAD)


async def edit(
    message: Message,
    html_text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> Message | None:
    """Правит исходное сообщение команды. MessageNotModified глотается."""
    kwargs: dict[str, Any] = {"text": _clip(html_text), "parse_mode": PARSE_MODE}
    if reply_markup is not None:
        kwargs["reply_markup"] = reply_markup
    try:
        return await safe_send(message.edit_text, **kwargs)
    except MessageNotModified:
        return message
    except Exception as exc:  # noqa: BLE001
        if _is_dead_edit(exc):
            return None
        raise


async def reply(
    message: Message,
    html_text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> Message | None:
    """Ответ новым сообщением (легальный quote=True у Message.reply_text)."""
    return await safe_send(
        message.reply_text,
        text=_clip(html_text),
        parse_mode=PARSE_MODE,
        quote=True,
        reply_markup=reply_markup,
    )


async def respond(
    message: Message,
    html_text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> Message | None:
    """Основной путь текстовых команд: edit → при невозможности reply."""
    edited = await edit(message, html_text, reply_markup=reply_markup)
    if edited is not None:
        return edited
    return await reply(message, html_text, reply_markup=reply_markup)


async def delete_quietly(message: Message | None) -> None:
    """Тихое удаление исходной команды (для .info/.status/.help)."""
    if message is None:
        return
    with contextlib.suppress(Exception):
        await safe_send(message.delete, revoke=True)


class StatusIndicator:
    """Индикатор долгой операции, редактирующий САМО сообщение команды.

    Быстрые операции (< delay) не моргают вообще.
    Для медиа-результата: отправить фото самому, затем удалить status.message.
    """

    def __init__(self, message: Message, op: str, delay: float = 1.2, refresh: float = 3.0) -> None:
        self.message = message
        self.op = op
        self.delay = delay
        self.refresh = refresh
        self._started = time.perf_counter()
        self._task: asyncio.Task | None = None
        self._shown = False
        self._finished = False
        # совместимость со старым паттерном модулей
        self._status_msg: Message | None = None

    async def _loop(self) -> None:
        await asyncio.sleep(self.delay)
        elapsed = time.perf_counter() - self._started
        try:
            result = await edit(self.message, processing(self.op, elapsed))
        except Exception as exc:  # noqa: BLE001
            log_event("DEBUG", f"StatusIndicator: {exc}", source="ui")
            return
        if result is None:
            return
        self._shown = True
        self._status_msg = self.message
        while True:
            await asyncio.sleep(self.refresh)
            elapsed = time.perf_counter() - self._started
            with contextlib.suppress(Exception):
                await edit(self.message, processing(self.op, elapsed))

    async def _cancel_task(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    async def __aenter__(self) -> "StatusIndicator":
        self._started = time.perf_counter()
        self._task = asyncio.create_task(self._loop(), name="celestia-status")
        return self

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        await self._cancel_task()
        if exc is None or self._finished:
            return False
        # Отмену задачи НЕ глотаем: иначе shutdown повиснет.
        if isinstance(exc, asyncio.CancelledError):
            return False
        log_event("ERROR", f"{self.op}: {exc}", source="ui")
        log_event("DEBUG", "".join(traceback.format_exception(exc_type, exc, tb)), source="ui")
        with contextlib.suppress(Exception):
            await self.finish(error("Сбой операции", esc(str(exc))))
        return True  # обычное исключение проглатывается, ядро живо

    async def finish(
        self,
        html_text: str,
        reply_markup: InlineKeyboardMarkup | None = None,
    ) -> Message | None:
        """Финальный ответ: правим то же сообщение; если нельзя — reply."""
        self._finished = True
        await self._cancel_task()
        return await respond(self.message, html_text, reply_markup=reply_markup)

    async def drop(self) -> None:
        """Медиа-сценарий: убрать служебное сообщение после отправки фото."""
        self._finished = True
        await self._cancel_task()
        await delete_quietly(self.message)


def with_status(op: str, delay: float = 1.2) -> Callable:
    """Декоратор для fn(client, message, ...) -> html."""
    def decorator(fn: Callable[..., Awaitable[str]]) -> Callable:
        @functools.wraps(fn)
        async def wrapper(client: Any, message: Message, *args: Any, **kwargs: Any) -> None:
            async with StatusIndicator(message, op, delay=delay) as status:
                html_text = await fn(client, message, *args, **kwargs)
                await status.finish(html_text)
        return wrapper
    return decorator