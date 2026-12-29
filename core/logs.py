"""Логирование Celestia: rich-консоль + БД (пачками) + брокер для WS.

Гарантии:
• log_event() можно звать из любого потока — публикация в шину и постановка
  в очередь БД всегда выполняются в потоке основного event loop;
• запись в БД идёт батчами (окно FLUSH_INTERVAL, до BATCH_MAX строк);
• задача-писатель удерживается сильной ссылкой — GC не соберёт её посреди await;
• перед db.close() ядро обязано вызвать await flush_logs();
• шаг 4: писатель раз в PRUNE_INTERVAL запускает ротацию таблицы logs.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections import deque
from typing import TYPE_CHECKING, Any

from rich.console import Console
from rich.text import Text

if TYPE_CHECKING:
    from core.database import Database, LogRow

console = Console(highlight=False, soft_wrap=True)

FLUSH_INTERVAL = 0.25            # окно накопления пачки
BATCH_MAX = 50                   # строк за одну транзакцию
BUFFER_MAX = 2000                # предел очереди в памяти (старое вытесняется)
PRUNE_INTERVAL = 300.0           # как часто чистим таблицу logs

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
        self._loop: asyncio.AbstractEventLoop | None = None

    def bind_loop(self, loop: asyncio.AbstractEventLoop | None = None) -> None:
        if loop is None:
            with contextlib.suppress(RuntimeError):
                loop = asyncio.get_running_loop()
        self._loop = loop

    def _in_loop_thread(self) -> bool:
        if self._loop is None:
            return True
        try:
            return asyncio.get_running_loop() is self._loop
        except RuntimeError:
            return False

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=self.MAXSIZE)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._subscribers.discard(q)

    def publish(self, event: dict[str, Any]) -> None:
        if not self._in_loop_thread():
            loop = self._loop
            if loop is None or loop.is_closed():
                return
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(self.publish, event)
            return

        if event.get("type") == "log":
            self._recent.append(event)

        for q in tuple(self._subscribers):
            try:
                q.put_nowait(event)
            except asyncio.QueueFull:
                with contextlib.suppress(asyncio.QueueEmpty):
                    q.get_nowait()
                with contextlib.suppress(asyncio.QueueFull):
                    q.put_nowait(event)

    def recent(self, limit: int = 50) -> list[dict[str, Any]]:
        return list(self._recent)[-limit:]


broker = LogBroker()

_db: Database | None = None
_loop: asyncio.AbstractEventLoop | None = None
_buffer: deque[LogRow] = deque(maxlen=BUFFER_MAX)
_drain_task: asyncio.Task | None = None      # сильная ссылка на писателя
_handler_installed = False
_dropped = 0
_last_prune = 0.0


# --------------------------------------------------------------------------
# Писатель в БД
# --------------------------------------------------------------------------
async def _drain_once(db: Database) -> int:
    """Снимает с очереди до BATCH_MAX строк и пишет их одной транзакцией."""
    global _dropped
    rows: list[LogRow] = []
    while _buffer and len(rows) < BATCH_MAX:
        rows.append(_buffer.popleft())
    if not rows:
        return 0
    try:
        await db.add_logs_batch(rows)
    except Exception:  # noqa: BLE001 — логгер не имеет права падать
        _dropped += len(rows)
        return 0
    return len(rows)


async def _maybe_prune(db: Database) -> None:
    global _last_prune
    now = time.monotonic()
    if now - _last_prune < PRUNE_INTERVAL:
        return
    _last_prune = now
    try:
        removed = await db.prune_logs()
    except Exception:  # noqa: BLE001
        return
    if removed:
        log_event("DEBUG", f"Ротация логов: удалено {removed} строк", source="logs")


async def _drain_worker() -> None:
    """Живёт, пока есть что писать; следующая запись поднимет новую задачу."""
    try:
        while True:
            await asyncio.sleep(FLUSH_INTERVAL)
            db = _db
            if db is None:
                return
            if not _buffer:
                await _maybe_prune(db)
                return
            while _buffer:
                await _drain_once(db)
            await _maybe_prune(db)
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001
        pass


def _schedule_drain() -> None:
    """Только из потока event loop."""
    global _drain_task
    if _db is None:
        return
    if _drain_task is not None and not _drain_task.done():
        return
    _drain_task = asyncio.create_task(_drain_worker(), name="celestia-log-writer")


def _in_loop_thread() -> bool:
    if _loop is None:
        return False
    try:
        return asyncio.get_running_loop() is _loop
    except RuntimeError:
        return False


# --------------------------------------------------------------------------
# Публичное API
# --------------------------------------------------------------------------
def setup_logging(db: Database) -> None:
    """Подключает БД к логам и глушит болтливые логгеры библиотек."""
    global _db, _loop, _handler_installed, _last_prune
    _db = db
    _last_prune = time.monotonic()
    try:
        _loop = asyncio.get_running_loop()
    except RuntimeError:
        _loop = None
    broker.bind_loop(_loop)

    root = logging.getLogger()
    root.setLevel(logging.WARNING)
    for noisy in ("pyrogram", "aiosqlite", "uvicorn", "uvicorn.error", "uvicorn.access",
                  "fastapi", "aiohttp", "asyncio"):
        logging.getLogger(noisy).setLevel(logging.ERROR)

    if not _handler_installed:
        handler = DatabaseLogHandler()
        handler.setLevel(logging.WARNING)
        root.addHandler(handler)
        _handler_installed = True


def console_line(text: str, style: str = "white") -> None:
    """Одна компактная строка в консоль — используется при старте/останове."""
    console.print(Text(text, style=style))


def log_event(level: str, message: str, source: str = "core") -> None:
    """Единая точка логирования: консоль + БД (батч) + WS-брокер."""
    level = (level or "INFO").upper()
    text = str(message)
    ts = time.time()
    stamp = time.strftime("%H:%M:%S", time.localtime(ts))

    line = Text()
    line.append(f"{stamp}  ", style="dim")
    line.append(f"{level:<8} ", style=_LEVEL_STYLE.get(level, "white"))
    line.append(f"{source:<10} ", style="magenta")
    line.append(text)
    console.print(line)

    broker.publish({
        "type": "log",
        "ts": ts,
        "level": level,
        "source": source,
        "message": text,
    })

    if _db is None:
        return

    # deque.append атомарен: очередь можно пополнять и из чужого потока,
    # а вот создавать задачу обязан поток event loop.
    _buffer.append((ts, level, source, text))
    if _in_loop_thread():
        _schedule_drain()
        return

    loop = _loop
    if loop is not None and not loop.is_closed():
        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(_schedule_drain)


async def flush_logs(timeout: float = 3.0) -> None:
    """Дописать хвост логов. Вызывать ДО db.close()."""
    deadline = time.monotonic() + timeout
    db = _db
    while db is not None and _buffer and time.monotonic() < deadline:
        await _drain_once(db)

    task = _drain_task
    if task is not None and not task.done():
        remaining = max(0.05, deadline - time.monotonic())
        # shield: по таймауту не отменяем писателя, а просто перестаём ждать
        with contextlib.suppress(Exception):
            await asyncio.wait_for(asyncio.shield(task), timeout=remaining)


async def prune_logs_now() -> int:
    """Ручная ротация (диагностика/команда обслуживания)."""
    db = _db
    if db is None:
        return 0
    try:
        return await db.prune_logs()
    except Exception:  # noqa: BLE001
        return 0


def detach_logging() -> None:
    """Отвязывает БД после flush: поздние события идут только в консоль/шину."""
    global _db, _drain_task
    _db = None
    task = _drain_task
    if task is not None and not task.done():
        task.cancel()
    _drain_task = None
    _buffer.clear()


def dropped_logs() -> int:
    """Сколько строк не удалось записать в БД за жизнь процесса (диагностика)."""
    return _dropped


class DatabaseLogHandler(logging.Handler):
    """Пишет WARNING+ сторонних библиотек в нашу шину логов."""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            log_event(record.levelname, record.getMessage(), source=record.name)
        except Exception:  # noqa: BLE001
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