"""Логирование Celestia: компактная rich-консоль + БД + брокер для WS.

Никаких ASCII-баннеров: только короткие строки вида
    12:04:31  INFO     core       текст сообщения
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from typing import TYPE_CHECKING, Any

from rich.console import Console
from rich.text import Text

if TYPE_CHECKING:
    from core.database import Database

console = Console(highlight=False, soft_wrap=True)

_LEVEL_STYLE = {
    "DEBUG": "dim",
    "INFO": "cyan",
    "WARNING": "yellow",
    "ERROR": "red",
    "CRITICAL": "bold red",
}


class LogBroker:
    """Pub/sub поверх asyncio.Queue: медленный клиент теряет старые события."""

    MAXSIZE = 256

    def __init__(self) -> None:
        self._subscribers: set[asyncio.Queue] = set()
        self._recent: deque[dict[str, Any]] = deque(maxlen=200)

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=self.MAXSIZE)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._subscribers.discard(q)

    def publish(self, event: dict[str, Any]) -> None:
        if event.get("type") == "log":
            self._recent.append(event)
        for q in tuple(self._subscribers):
            try:
                q.put_nowait(event)
            except asyncio.QueueFull:
                # выбрасываем самое старое, кладём свежее
                with __import__("contextlib").suppress(asyncio.QueueEmpty):
                    q.get_nowait()
                with __import__("contextlib").suppress(asyncio.QueueFull):
                    q.put_nowait(event)

    def recent(self, limit: int = 50) -> list[dict[str, Any]]:
        return list(self._recent)[-limit:]


broker = LogBroker()

_db: Database | None = None


def setup_logging(db: Database) -> None:
    """Подключает БД к логам и глушит болтливые логгеры библиотек."""
    global _db
    _db = db

    root = logging.getLogger()
    root.setLevel(logging.WARNING)
    for noisy in ("pyrogram", "aiosqlite", "uvicorn", "uvicorn.error", "uvicorn.access",
                  "fastapi", "aiohttp", "asyncio"):
        logging.getLogger(noisy).setLevel(logging.ERROR)

    handler = DatabaseLogHandler()
    handler.setLevel(logging.WARNING)
    root.addHandler(handler)


def console_line(text: str, style: str = "white") -> None:
    """Одна компактная строка в консоль — используется при старте/останове."""
    console.print(Text(text, style=style))


def log_event(level: str, message: str, source: str = "core") -> None:
    """Единая точка логирования: консоль + БД (nowait) + WS-брокер."""
    level = (level or "INFO").upper()
    ts = time.time()
    stamp = time.strftime("%H:%M:%S", time.localtime(ts))

    line = Text()
    line.append(f"{stamp}  ", style="dim")
    line.append(f"{level:<8} ", style=_LEVEL_STYLE.get(level, "white"))
    line.append(f"{source:<10} ", style="magenta")
    line.append(str(message))
    console.print(line)

    event = {
        "type": "log",
        "ts": ts,
        "level": level,
        "source": source,
        "message": str(message),
    }
    broker.publish(event)

    if _db is not None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is not None and loop.is_running():
            loop.create_task(_db.log_nowait(ts, level, source, str(message)))


class DatabaseLogHandler(logging.Handler):
    """Пишет WARNING+ сторонних библиотек в нашу шину логов."""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            log_event(record.levelname, record.getMessage(), source=record.name)
        except Exception:  # noqa: BLE001 — логгер не имеет права падать
            pass


class BrokerLogHandler(logging.Handler):
    """Только шина (без консоли) — для точечного подключения."""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            broker.publish({
                "type": "log",
                "ts": record.created,
                "level": record.levelname,
                "source": record.name,
                "message": record.getMessage(),
            })
        except Exception:  # noqa: BLE001
            pass