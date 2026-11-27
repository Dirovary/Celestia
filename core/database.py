"""Единая БД Celestia (WAL): settings / modules_state / logs.

Все публичные методы async под одним asyncio.Lock — читатели: юзербот, бот, веб.
Добавлено: delete_module_state() для команды .delmod.
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any

import aiosqlite

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS modules_state (
    name       TEXT PRIMARY KEY,
    enabled    INTEGER DEFAULT 1,
    updated_at REAL
);
CREATE TABLE IF NOT EXISTS logs (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    ts      REAL,
    level   TEXT,
    source  TEXT,
    message TEXT
);
CREATE INDEX IF NOT EXISTS idx_logs_ts ON logs(ts);
"""


class Database:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._conn: aiosqlite.Connection | None = None
        self._lock = asyncio.Lock()

    async def open(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(self.path)
        self._conn.row_factory = aiosqlite.Row
        await self._conn.execute("PRAGMA journal_mode=WAL")
        await self._conn.execute("PRAGMA synchronous=NORMAL")
        await self._conn.executescript(SCHEMA)
        await self._conn.commit()
        async with self._lock:
            cur = await self._conn.execute("SELECT value FROM settings WHERE key='prefix'")
            row = await cur.fetchone()
            await cur.close()
            if row is None:
                await self._conn.execute(
                    "INSERT INTO settings(key, value) VALUES('prefix', '.')")
                await self._conn.commit()

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.commit()
            await self._conn.close()
            self._conn = None

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("База данных не открыта")
        return self._conn

    # ---------- settings ----------

    async def get_setting(self, key: str, default: str | None = None) -> str | None:
        async with self._lock:
            cur = await self.conn.execute("SELECT value FROM settings WHERE key=?", (key,))
            row = await cur.fetchone()
            await cur.close()
            return row["value"] if row else default

    async def set_setting(self, key: str, value: str) -> None:
        value = str(value)
        async with self._lock:
            await self.conn.execute(
                "INSERT INTO settings(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )
            await self.conn.commit()

    async def delete_setting(self, key: str) -> None:
        async with self._lock:
            await self.conn.execute("DELETE FROM settings WHERE key=?", (key,))
            await self.conn.commit()

    async def get_prefix(self) -> str:
        return (await self.get_setting("prefix", ".")) or "."

    # ---------- modules_state ----------

    async def is_module_enabled(self, name: str) -> bool:
        async with self._lock:
            cur = await self.conn.execute(
                "SELECT enabled FROM modules_state WHERE name=?", (name,))
            row = await cur.fetchone()
            await cur.close()
            return True if row is None else bool(row["enabled"])

    async def set_module_enabled(self, name: str, enabled: bool) -> None:
        async with self._lock:
            await self.conn.execute(
                "INSERT INTO modules_state(name, enabled, updated_at) VALUES(?, ?, ?) "
                "ON CONFLICT(name) DO UPDATE SET enabled=excluded.enabled, "
                "updated_at=excluded.updated_at",
                (name, 1 if enabled else 0, time.time()),
            )
            await self.conn.commit()

    async def toggle_module(self, name: str) -> bool:
        current = await self.is_module_enabled(name)
        await self.set_module_enabled(name, not current)
        return not current

    async def delete_module_state(self, name: str) -> None:
        """Полностью убирает запись о модуле (используется .delmod)."""
        async with self._lock:
            await self.conn.execute("DELETE FROM modules_state WHERE name=?", (name,))
            await self.conn.commit()

    async def all_modules_state(self) -> dict[str, bool]:
        async with self._lock:
            cur = await self.conn.execute("SELECT name, enabled FROM modules_state")
            rows = await cur.fetchall()
            await cur.close()
            return {r["name"]: bool(r["enabled"]) for r in rows}

    # ---------- logs ----------

    async def add_log(self, ts: float, level: str, source: str, message: str) -> None:
        async with self._lock:
            await self.conn.execute(
                "INSERT INTO logs(ts, level, source, message) VALUES(?, ?, ?, ?)",
                (ts, level, source, message),
            )
            await self.conn.commit()

    async def log_nowait(self, ts: float, level: str, source: str, message: str) -> None:
        """То же, но ошибки записи не всплывают наружу."""
        try:
            await self.add_log(ts, level, source, message)
        except Exception:  # noqa: BLE001
            pass

    async def recent_logs(self, limit: int = 50) -> list[dict[str, Any]]:
        async with self._lock:
            cur = await self.conn.execute(
                "SELECT ts, level, source, message FROM logs ORDER BY ts DESC LIMIT ?",
                (int(limit),),
            )
            rows = await cur.fetchall()
            await cur.close()
            return [dict(r) for r in reversed(rows)]