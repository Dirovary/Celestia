"""Авторегистрация помощника через @BotFather при первом запуске.

В kurigram нет Client.ask/listen, поэтому диалог построен на временном
MessageHandler + asyncio.Queue: ждём ВХОДЯЩЕЕ сообщение от @BotFather,
между шагами держим паузу 3–4 секунды.

Любая неудача (лимит 20 ботов, таймаут, коллизии юзернейма) — это WARNING
в консоль и работа юзербота без помощника, а не падение ядра.
"""
from __future__ import annotations

import asyncio
import contextlib
import random
import re
import time
from typing import Any

from pyrogram import Client, filters
from pyrogram.handlers import MessageHandler
from pyrogram.types import Message

from core.config import Config
from core.database import Database
from core.logs import log_event

BOTFATHER = "BotFather"
BOTFATHER_ID = 93372553
STEP_PAUSE = 3.5          # пауза между шагами диалога (3–4 с)
ANSWER_TIMEOUT = 30.0     # сколько ждём ответ BotFather
USERNAME_ATTEMPTS = 5

TOKEN_RE = re.compile(r"\b(\d{6,12}:[A-Za-z0-9_-]{30,})\b")
_TOKEN_SHAPE = re.compile(r"^\d{5,16}:[A-Za-z0-9_-]{20,}$")

LIMIT_MARKERS = (
    "too many bots",
    "you have too many",
    "limit of 20",
    "20 bots",
    "bot limit",
    "sorry, too many",
)

USERNAME_BUSY_MARKERS = (
    "already taken",
    "already in use",
    "is already",
    "occupied",
    "sorry, this username",
)


class _FatherDialog:
    """Временный слушатель входящих сообщений от @BotFather."""

    def __init__(self, client: Client) -> None:
        self.client = client
        self.queue: asyncio.Queue[Message] = asyncio.Queue(maxsize=32)
        self._handler: MessageHandler | None = None
        self._group = 90

    async def __aenter__(self) -> "_FatherDialog":
        async def on_message(client: Client, message: Message) -> None:
            sender = message.from_user
            if sender is None:
                return
            if sender.id != BOTFATHER_ID and (sender.username or "").lower() != "botfather":
                return
            with contextlib.suppress(asyncio.QueueFull):
                self.queue.put_nowait(message)

        flt = filters.incoming & filters.private & filters.user(BOTFATHER_ID)
        self._handler = MessageHandler(on_message, flt)
        self.client.add_handler(self._handler, self._group)
        return self

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        if self._handler is not None:
            with contextlib.suppress(Exception):
                self.client.remove_handler(self._handler, self._group)
            self._handler = None
        return False

    async def send(self, text: str) -> None:
        await self.client.send_message(BOTFATHER, text)

    async def wait(self, timeout: float = ANSWER_TIMEOUT) -> Message | None:
        try:
            return await asyncio.wait_for(self.queue.get(), timeout=timeout)
        except asyncio.TimeoutError:
            return None

    async def ask(self, text: str, timeout: float = ANSWER_TIMEOUT) -> Message | None:
        # сбрасываем хвост прошлых ответов, чтобы не поймать чужую реплику
        while not self.queue.empty():
            with contextlib.suppress(asyncio.QueueEmpty):
                self.queue.get_nowait()
        await self.send(text)
        return await self.wait(timeout)


def _text_of(message: Message | None) -> str:
    if message is None:
        return ""
    return (message.text or message.caption or "") or ""


def _is_limit(text: str) -> bool:
    low = text.lower()
    return any(marker in low for marker in LIMIT_MARKERS)


def _is_username_busy(text: str) -> bool:
    low = text.lower()
    return any(marker in low for marker in USERNAME_BUSY_MARKERS)


def _random_username() -> str:
    return f"celestia_{random.randint(100000, 999999999)}_bot"


async def _create_bot(dialog: _FatherDialog) -> tuple[str, str] | None:
    """/newbot → имя → юзернейм → токен. Возвращает (token, username) либо None."""
    answer = await dialog.ask("/newbot")
    text = _text_of(answer)
    if not text:
        log_event("WARNING", "BotFather не ответил на /newbot — помощник не создан.",
                  source="bot_setup")
        return None
    if _is_limit(text):
        log_event("WARNING",
                  "BotFather: достигнут лимит ботов (20). Помощник не создан, "
                  "юзербот продолжает работу.",
                  source="bot_setup")
        return None

    await asyncio.sleep(STEP_PAUSE)
    answer = await dialog.ask("Celestia Helper")
    text = _text_of(answer)
    if _is_limit(text):
        log_event("WARNING", "BotFather: лимит ботов исчерпан — продолжаем без помощника.",
                  source="bot_setup")
        return None
    if not text:
        log_event("WARNING", "BotFather не запросил юзернейм — помощник не создан.",
                  source="bot_setup")
        return None

    token: str | None = None
    username: str | None = None

    for attempt in range(1, USERNAME_ATTEMPTS + 1):
        candidate = _random_username()
        await asyncio.sleep(STEP_PAUSE)
        answer = await dialog.ask(candidate)
        text = _text_of(answer)

        if not text:
            log_event("WARNING", "BotFather молчит на этапе юзернейма.", source="bot_setup")
            return None
        if _is_limit(text):
            log_event("WARNING", "BotFather: лимит ботов исчерпан — помощник не создан.",
                      source="bot_setup")
            return None

        match = TOKEN_RE.search(text)
        if match:
            token = match.group(1)
            username = candidate
            break

        if _is_username_busy(text):
            log_event("INFO",
                      f"Юзернейм @{candidate} занят (попытка {attempt}/{USERNAME_ATTEMPTS}), "
                      f"пробуем другой.",
                      source="bot_setup")
            continue

        log_event("WARNING", f"BotFather вернул неожиданный ответ: {text[:160]}",
                  source="bot_setup")
        return None

    if token is None or username is None:
        log_event("WARNING",
                  "Не удалось подобрать свободный юзернейм бота — помощник не создан.",
                  source="bot_setup")
        return None
    if not _TOKEN_SHAPE.match(token):
        log_event("WARNING", "BotFather вернул токен странного формата — помощник не создан.",
                  source="bot_setup")
        return None
    return token, username


async def _enable_inline(dialog: _FatherDialog, username: str) -> bool:
    """/setinline → выбор бота → placeholder 'help'."""
    answer = await dialog.ask("/setinline")
    if not _text_of(answer):
        log_event("WARNING", "BotFather не ответил на /setinline.", source="bot_setup")
        return False

    await asyncio.sleep(STEP_PAUSE)
    answer = await dialog.ask(f"@{username}")
    if not _text_of(answer):
        log_event("WARNING", "BotFather не принял выбор бота для inline.", source="bot_setup")
        return False

    await asyncio.sleep(STEP_PAUSE)
    answer = await dialog.ask("help")
    if not _text_of(answer):
        log_event("WARNING", "BotFather не подтвердил inline-режим.", source="bot_setup")
        return False
    return True


async def ensure_helper_token(
    client: Client,
    db: Database,
    config: Config,
) -> tuple[str | None, str | None, bool]:
    """Возвращает (token, username, freshly_created).

    Приоритет: .env → settings.bot_token → авторегистрация у @BotFather.
    Токен из BotFather сохраняется в settings.bot_token.
    """
    if config.BOT_TOKEN:
        username = await _resolve_username(client, config.BOT_TOKEN)
        return config.BOT_TOKEN, username, False

    stored = await db.get_setting("bot_token", "")
    if stored:
        if not _TOKEN_SHAPE.match(stored):
            log_event("WARNING",
                      "Токен помощника в БД повреждён — очищаю и создаю нового.",
                      source="bot_setup")
            with contextlib.suppress(Exception):
                await db.delete_setting("bot_token")
                await db.delete_setting("bot_username")
        else:
            username = await db.get_setting("bot_username", "") or None
            if username is None:
                username = await _resolve_username(client, stored)
            return stored, username, False

    log_event("INFO", "BOT_TOKEN не задан — создаю помощника через @BotFather…",
              source="bot_setup")
    try:
        async with _FatherDialog(client) as dialog:
            created = await _create_bot(dialog)
            if created is None:
                return None, None, False
            token, username = created
            await asyncio.sleep(STEP_PAUSE)
            await _enable_inline(dialog, username)

        await db.set_setting("bot_token", token)
        await db.set_setting("bot_username", username)
        await db.set_setting("bot_created_at", str(time.time()))
        log_event("INFO", f"Помощник создан: @{username}, токен сохранён в БД.",
                  source="bot_setup")
        return token, username, True
    except Exception as exc:  # noqa: BLE001 — ядро не должно падать
        log_event("WARNING", f"Автосоздание бота не удалось: {exc}. Работаем без помощника.",
                  source="bot_setup")
        return None, None, False


async def _resolve_username(client: Client, token: str) -> str | None:
    """Достаёт username бота по токену без запуска второго клиента."""
    try:
        bot_id = int(token.split(":", 1)[0])
    except (ValueError, IndexError):
        return None
    with contextlib.suppress(Exception):
        user: Any = await client.get_users(bot_id)
        return getattr(user, "username", None)
    return None