"""◈ Celestia Dashboard — локальная веб-панель (FastAPI + uvicorn).

Поднимается фоновой задачей в том же event loop, что и юзербот.
Слушает ТОЛЬКО 127.0.0.1:8080. Все мутации идут через ModuleLoader/БД
и мгновенно рассылаются всем вкладкам через WebSocket-шину LogBroker.
"""

from __future__ import annotations

import asyncio
import contextlib
import random
import time
from typing import TYPE_CHECKING, Any

import psutil
import uvicorn
from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from core import __version__
from core.config import WEB_DIR
from core.database import Database
from core.logs import broker, log_event

if TYPE_CHECKING:
    from core.loader import ModuleLoader

METRICS_INTERVAL = 2.0
_process: psutil.Process | None = None


def _get_process() -> psutil.Process | None:
    """Ленивый Process(): в экзотических окружениях /proc может быть недоступен."""
    global _process
    if _process is None:
        try:
            _process = psutil.Process()
            _process.cpu_percent(interval=None)  # прайминг: первый вызов всегда 0
        except Exception:
            return None
    return _process


class PrefixPayload(BaseModel):
    prefix: str = Field(min_length=1, max_length=3)


def _fmt_uptime(started_at: float) -> str:
    seconds = int(time.monotonic() - started_at)
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    if days:
        return f"{days}д {hours:02}:{minutes:02}:{secs:02}"
    return f"{hours:02}:{minutes:02}:{secs:02}"


class Dashboard:
    """REST + WebSocket поверх общего состояния ядра."""

    def __init__(self, db: Database, loader: "ModuleLoader",
                 user_client: Any, started_at: float,
                 host: str = "127.0.0.1", port: int = 8080) -> None:
        self.db = db
        self.loader = loader
        self.user_client = user_client
        self.started_at = started_at
        self.host = host
        self.port = port
        self.app = FastAPI(title="Celestia Dashboard", docs_url=None, redoc_url=None)
        self._server: uvicorn.Server | None = None
        self._metrics_task: asyncio.Task[None] | None = None
        self._register_routes()

    # ---------- данные ----------

    async def _ping_ms(self) -> float | None:
        if self.user_client is None or not getattr(self.user_client, "is_connected", False):
            return None
        try:
            from pyrogram import raw
            started = time.perf_counter()
            await self.user_client.invoke(raw.functions.Ping(ping_id=random.getrandbits(63)))
            return round((time.perf_counter() - started) * 1000, 1)
        except Exception:
            return None

    def _metrics(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "uptime": _fmt_uptime(self.started_at),
            "ram_percent": 0.0, "ram_used_mb": 0.0, "cpu_percent": 0.0,
        }
        try:
            data["ram_percent"] = psutil.virtual_memory().percent
        except Exception:
            pass
        proc = _get_process()
        if proc is not None:
            try:
                data["ram_used_mb"] = round(proc.memory_info().rss / (1024 * 1024), 1)
                data["cpu_percent"] = proc.cpu_percent(interval=None)
            except Exception:
                pass
        return data

    async def _modules_list(self) -> list[dict[str, Any]]:
        state = await self.db.all_modules_state()
        names = sorted(set(state) | set(self.loader.loaded))
        result = []
        for name in names:
            record = self.loader.loaded.get(name)
            enabled = await self.db.is_module_enabled(name)
            result.append({
                "name": name,
                "enabled": enabled,
                "loaded": record is not None,
                "kind": record.kind if record else "custom",
                "commands": [
                    {"cmd": cmd, "help": text}
                    for cmd, text in sorted(record.commands.items())
                ] if record else [],
                "protected": name == "system",
            })
        return result

    async def _state(self) -> dict[str, Any]:
        return {
            "online": bool(getattr(self.user_client, "is_connected", False)),
            "ping_ms": await self._ping_ms(),
            "prefix": await self.db.get_prefix(),
            "owner_id": await self.db.get_setting("owner_id"),
            "version": __version__,
            "modules": await self._modules_list(),
            "logs": await self.db.recent_logs(50),
            **self._metrics(),
        }

    # ---------- маршруты ----------

    def _register_routes(self) -> None:
        app = self.app

        @app.get("/", include_in_schema=False)
        async def index() -> FileResponse:
            page = WEB_DIR / "index.html"
            if not page.is_file():
                raise HTTPException(404, "web/index.html не найден")
            return FileResponse(page, media_type="text/html")

        @app.get("/api/state")
        async def api_state() -> dict[str, Any]:
            return await self._state()

        @app.post("/api/modules/{name}/toggle")
        async def api_toggle(name: str) -> dict[str, Any]:
            known = set(await self.db.all_modules_state()) | set(self.loader.loaded)
            if name not in known and self.loader.resolve(name) is None:
                raise HTTPException(404, f"Модуль '{name}' не найден")
            enabled = await self.db.is_module_enabled(name)
            if enabled:
                if name == "system":
                    raise HTTPException(403, "Системный модуль защищён от отключения")
                if name in self.loader.loaded:
                    await self.loader.unload(name)
                else:
                    await self.db.set_module_enabled(name, False)
                new_state = False
            else:
                located = self.loader.resolve(name)
                if located is None:
                    raise HTTPException(404, f"Файл модуля '{name}' не найден на диске")
                path, kind = located
                try:
                    await self.loader.load_file(path, kind)
                except Exception as exc:
                    raise HTTPException(422, f"Не удалось загрузить: {exc}") from exc
                new_state = True
            log_event("INFO", f"[dashboard] модуль {name} → {'вкл' if new_state else 'выкл'}")
            await self._broadcast_state()
            return {"name": name, "enabled": new_state}

        @app.post("/api/settings/prefix")
        async def api_prefix(payload: PrefixPayload) -> dict[str, str]:
            await self.db.set_setting("prefix", payload.prefix)
            log_event("INFO", f"[dashboard] префикс изменён на '{payload.prefix}'")
            broker.publish({"type": "prefix", "prefix": payload.prefix})
            await self._broadcast_state()
            return {"prefix": payload.prefix}

        @app.websocket("/ws")
        async def ws_endpoint(ws: WebSocket) -> None:
            await ws.accept()
            queue = broker.subscribe()
            try:
                await ws.send_json({"type": "state", "data": await self._state()})
                while True:
                    event = await queue.get()
                    await ws.send_json(event)
            except (WebSocketDisconnect, RuntimeError):
                pass
            except Exception as exc:
                # штатное закрытие вкладки: starlette/uvicorn оборачивают
                # ConnectionClosed(OK) по-разному в разных версиях
                if type(exc).__name__ not in ("ConnectionClosedOK", "ConnectionClosedError",
                                              "ClientDisconnected"):
                    raise
            finally:
                broker.unsubscribe(queue)

    async def _broadcast_state(self) -> None:
        broker.publish({"type": "state", "data": await self._state()})

    # ---------- метрики-цикл ----------

    async def _metrics_loop(self) -> None:
        while True:
            await asyncio.sleep(METRICS_INTERVAL)
            try:
                payload = self._metrics()
                payload["ping_ms"] = await self._ping_ms()
                payload["online"] = bool(getattr(self.user_client, "is_connected", False))
                broker.publish({"type": "metrics", "data": payload})
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log_event("WARNING", f"[dashboard] metrics: {exc}")

    # ---------- жизненный цикл ----------

    async def serve(self) -> None:
        config = uvicorn.Config(
            self.app, host=self.host, port=self.port,
            log_level="warning", lifespan="on", loop="asyncio",
        )
        self._server = uvicorn.Server(config)
        self._metrics_task = asyncio.create_task(self._metrics_loop())
        try:
            await self._server.serve()
        finally:
            if self._metrics_task:
                self._metrics_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await self._metrics_task

    async def shutdown(self) -> None:
        if self._server is not None:
            self._server.should_exit = True