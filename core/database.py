"""Единая БД Celestia (WAL): settings / modules_state / logs.

Шаг 3: кэш префикса (get_prefix без I/O), add_logs_batch, атомарный toggle.
Шаг 4: ротация logs — prune_logs() режет и по возрасту, и по числу строк,
       иначе таблица растёт неограниченно и тормозит recent_logs().
"""
from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any, Sequence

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

LogRow = tuple[float, str, str, str]

LOG_MAX_ROWS = 5000        # жёсткий потолок строк
LOG_KEEP_DAYS = 7.0        # и максимум возраста


class Database:
    PREFIX_TTL = 30.0            # страховка от правки БД сторонним процессом

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._conn: aiosqlite.Connection | None = None
        self._lock = asyncio.Lock()
        self._prefix: str = "."
        self._prefix_ts: float = 0.0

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
                self._prefix = "."
            else:
                self._prefix = row["value"] or "."
            self._prefix_ts = time.monotonic()

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.commit()
            await self._conn.close()
            self._conn = None
        self._prefix_ts = 0.0

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("База данных не открыта")
        return self._conn

    def invalidate_cache(self) -> None:
        """Сброс кэша префикса: следующее чтение пойдёт в БД."""
        self._prefix_ts = 0.0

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
            if key == "prefix":
                self._prefix = value or "."
                self._prefix_ts = time.monotonic()

    async def delete_setting(self, key: str) -> None:
        async with self._lock:
            await self.conn.execute("DELETE FROM settings WHERE key=?", (key,))
            await self.conn.commit()
            if key == "prefix":
                self._prefix = "."
                self._prefix_ts = 0.0

    async def get_prefix(self) -> str:
        """Горячий путь: без await-точек, пока кэш свежий."""
        now = time.monotonic()
        if self._prefix_ts and now - self._prefix_ts < self.PREFIX_TTL:
            return self._prefix
        value = (await self.get_setting("prefix", ".")) or "."
        self._prefix = value
        self._prefix_ts = now
        return value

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
        """Атомарный тумблер состояния в БД (чтение+запись под одним локом)."""
        async with self._lock:
            cur = await self.conn.execute(
                "SELECT enabled FROM modules_state WHERE name=?", (name,))
            row = await cur.fetchone()
            await cur.close()
            current = True if row is None else bool(row["enabled"])
            new_state = not current
            await self.conn.execute(
                "INSERT INTO modules_state(name, enabled, updated_at) VALUES(?, ?, ?) "
                "ON CONFLICT(name) DO UPDATE SET enabled=excluded.enabled, "
                "updated_at=excluded.updated_at",
                (name, 1 if new_state else 0, time.time()),
            )
            await self.conn.commit()
            return new_state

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

    async def add_logs_batch(self, rows: Sequence[LogRow]) -> int:
        """Пачка логов одной транзакцией. Основной путь записи из core/logs.py."""
        if not rows:
            return 0
        async with self._lock:
            await self.conn.executemany(
                "INSERT INTO logs(ts, level, source, message) VALUES(?, ?, ?, ?)",
                tuple(rows),
            )
            await self.conn.commit()
        return len(rows)

    async def log_nowait(self, ts: float, level: str, source: str, message: str) -> None:
        """Совместимость: одиночная запись, ошибки не всплывают наружу."""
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

    async def logs_count(self) -> int:
        async with self._lock:
            cur = await self.conn.execute("SELECT COUNT(*) AS n FROM logs")
            row = await cur.fetchone()
            await cur.close()
            return int(row["n"]) if row else 0

    async def prune_logs(
        self,
        max_rows: int = LOG_MAX_ROWS,
        keep_days: float = LOG_KEEP_DAYS,
    ) -> int:
        """Ротация: сначала по возрасту, затем оставляем новейшие max_rows.

        Возвращает число удалённых строк. Вызывается писателем логов
        раз в PRUNE_INTERVAL, а не на каждую вставку.
        """
        if self._conn is None:
            return 0
        removed = 0
        async with self._lock:
            if keep_days > 0:
                cutoff = time.time() - keep_days * 86400
                cur = await self.conn.execute("DELETE FROM logs WHERE ts < ?", (cutoff,))
                removed += max(0, cur.rowcount or 0)
                await cur.close()
            if max_rows > 0:
                # id (max_rows+1)-й сверху: всё, что старее него, удаляем
                cur = await self.conn.execute(
                    "SELECT id FROM logs ORDER BY id DESC LIMIT 1 OFFSET ?", (int(max_rows),))
                row = await cur.fetchone()
                await cur.close()
                if row is not None:
                    cur = await self.conn.execute("DELETE FROM logs WHERE id <= ?", (row["id"],))
                    removed += max(0, cur.rowcount or 0)
                    await cur.close()
            if removed:
                await self.conn.commit()
        return removed