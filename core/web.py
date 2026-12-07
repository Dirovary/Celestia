"""Dashboard Celestia: FastAPI + uvicorn в общем event loop.

Только локаль (127.0.0.1). Совместим с текущим ModuleLoader:
состояние читается через loader.snapshot() / loader.records,
переключение — через await loader.toggle(name), префикс — через БД + broker.

Формат команд единый для REST и WS:
    commands: [{"name": "ai", "help": "Вопрос к AI"}, ...]
Поле "cmd" НЕ используется — фронт читает c.name и рисует "<prefix><name>".

Контракт для main.py:
    dashboard = Dashboard(db=..., loader=..., client=..., config=..., started_at=...)
    task = asyncio.create_task(dashboard.serve())
    await dashboard.shutdown()      # затем task.cancel()
InlineBot дергает await dashboard._broadcast_state().
"""

from __future__ import annotations

import asyncio
import contextlib
import random
import time
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field
from pyrogram import Client, raw

from core import APP_NAME, __version__
from core.config import Config
from core.database import Database
from core.loader import ModuleLoader, ModuleLoadError
from core.logs import broker, log_event

METRICS_INTERVAL = 2.0
LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


class PrefixPayload(BaseModel):
    prefix: str = Field(..., min_length=1, max_length=3)


def _is_closed(exc: BaseException) -> bool:
    """Закрытие вкладки: имена классов вместо хрупких импортов websockets."""
    return type(exc).__name__ in {
        "WebSocketDisconnect", "ConnectionClosedOK", "ConnectionClosedError",
        "ClientDisconnected", "WebSocketDisconnected",
    }


def _normalize_commands(raw: Any) -> list[dict[str, str]]:
    """Приводит команды модуля к [{"name": str, "help": str}].

    Принимает то, что реально отдаёт загрузчик:
      • dict {"ping": "описание"}      — record.commands
      • list [{"name":..,"help":..}]   — loader.snapshot()
      • list ["ping", "info"]          — просто имена
    Никогда не возвращает None и не выдумывает поле "cmd".
    """
    items: list[tuple[Any, Any]] = []
    if isinstance(raw, dict):
        items = list(raw.items())
    elif isinstance(raw, (list, tuple, set)):
        for entry in raw:
            if isinstance(entry, dict):
                name = entry.get("name") or entry.get("cmd") or entry.get("command")
                items.append((name, entry.get("help") or entry.get("description") or ""))
            elif isinstance(entry, (list, tuple)) and entry:
                items.append((entry[0], entry[1] if len(entry) > 1 else ""))
            else:
                items.append((entry, ""))

    result: list[dict[str, str]] = []
    seen: set[str] = set()
    for name, help_text in items:
        name = str(name or "").strip().lstrip(".")
        if not name or name in seen:
            continue
        seen.add(name)
        result.append({"name": name, "help": str(help_text or "").strip()})
    return sorted(result, key=lambda c: c["name"])


class Dashboard:
    def __init__(
        self,
        db: Database,
        loader: ModuleLoader,
        client: Client,
        config: Config,
        started_at: float | None = None,
    ) -> None:
        self.db = db
        self.loader = loader
        self.client = client
        self.config = config
        self.started_at = started_at or time.time()

        self._clients: set[asyncio.Queue] = set()
        self._metrics_task: asyncio.Task | None = None
        self._server: uvicorn.Server | None = None
        self._closing = False

        self.app = FastAPI(title=f"{APP_NAME} Dashboard", docs_url=None, redoc_url=None)
        self._routes()

    # ------------------------------------------------------------------
    # Состояние
    # ------------------------------------------------------------------

    def _modules_view(self) -> list[dict[str, Any]]:
        """Единый источник правды — snapshot(); records только как фолбэк."""
        raw_modules: list[dict[str, Any]] = []
        snapshot = getattr(self.loader, "snapshot", None)
        if callable(snapshot):
            try:
                raw_modules = [dict(item) for item in snapshot()]
            except Exception as exc:  # noqa: BLE001
                log_event("ERROR", f"snapshot() не удался: {exc}", source="web")

        if not raw_modules:
            for name, record in getattr(self.loader, "records", {}).items():
                raw_modules.append({
                    "name": name,
                    "kind": getattr(record, "kind", "custom"),
                    "loaded": bool(getattr(record, "loaded", False)),
                    "protected": bool(getattr(record, "protected", name == "system")),
                    "commands": getattr(record, "commands", {}),
                })

        modules: list[dict[str, Any]] = []
        for item in raw_modules:
            name = str(item.get("name") or "").strip()
            if not name:
                continue
            loaded = bool(item.get("loaded", False))
            modules.append({
                "name": name,
                "kind": str(item.get("kind") or "custom"),
                "loaded": loaded,
                # enabled mirrors loaded: снимок отражает реальное состояние ядра
                "enabled": bool(item.get("enabled", loaded)),
                "protected": bool(item.get("protected", name == "system")),
                "commands": _normalize_commands(item.get("commands")),
            })
        return sorted(modules, key=lambda m: (m["kind"] != "builtin", m["name"]))

    async def _ping_ms(self) -> float | None:
        try:
            started = time.perf_counter()
            await self.client.invoke(raw.functions.Ping(ping_id=random.getrandbits(63)))
            return round((time.perf_counter() - started) * 1000, 1)
        except Exception:  # noqa: BLE001 — клиент может быть ещё не поднят
            return None

    def _resources(self) -> dict[str, float]:
        try:
            import psutil

            proc = psutil.Process()
            return {
                "ram_percent": float(psutil.virtual_memory().percent),
                "ram_used_mb": round(proc.memory_info().rss / (1024 * 1024), 1),
                "cpu_percent": float(proc.cpu_percent(interval=None)),
            }
        except Exception:  # noqa: BLE001 — экзотические /proc
            return {"ram_percent": 0.0, "ram_used_mb": 0.0, "cpu_percent": 0.0}

    async def _state(self) -> dict[str, Any]:
        modules = self._modules_view()
        owner_raw = await self.db.get_setting("owner_id", "")
        try:
            owner_id = int(owner_raw) if owner_raw else None
        except (TypeError, ValueError):
            owner_id = None

        online = bool(getattr(self.client, "is_connected", False))
        return {
            "type": "state",
            "online": online,
            "ping_ms": await self._ping_ms() if online else None,
            "uptime": int(time.time() - self.started_at),
            "prefix": await self.db.get_prefix(),
            "owner_id": owner_id,
            "version": __version__,
            "app_name": APP_NAME,
            "modules": modules,
            "modules_active": sum(1 for m in modules if m.get("loaded")),
            "logs": await self.db.recent_logs(50),
            **self._resources(),
        }

    def _metrics(self) -> dict[str, Any]:
        return {
            "type": "metrics",
            "ts": time.time(),
            "uptime": int(time.time() - self.started_at),
            "online": bool(getattr(self.client, "is_connected", False)),
            **self._resources(),
        }

    # ------------------------------------------------------------------
    # Рассылка
    # ------------------------------------------------------------------

    def _fanout(self, event: dict[str, Any]) -> None:
        for queue in tuple(self._clients):
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                with contextlib.suppress(asyncio.QueueEmpty):
                    queue.get_nowait()
                with contextlib.suppress(asyncio.QueueFull):
                    queue.put_nowait(event)

    async def _broadcast_state(self) -> None:
        """Публичная точка для InlineBot/загрузчика: свежий state во все вкладки."""
        try:
            self._fanout(await self._state())
        except Exception as exc:  # noqa: BLE001
            log_event("ERROR", f"broadcast state: {exc}", source="web")

    async def _broker_pump(self) -> None:
        """LogBroker → WS.

        События state из брокера обогащаются до полного снимка: фронт всегда
        получает один и тот же формат, что и GET /api/state.
        """
        queue = broker.subscribe()
        try:
            while not self._closing:
                event = await queue.get()
                if isinstance(event, dict) and event.get("type") == "state":
                    await self._broadcast_state()
                else:
                    self._fanout(event)
        except asyncio.CancelledError:
            raise
        finally:
            broker.unsubscribe(queue)

    async def _metrics_loop(self) -> None:
        while not self._closing:
            await asyncio.sleep(METRICS_INTERVAL)
            self._fanout(self._metrics())

    # ------------------------------------------------------------------
    # Маршруты
    # ------------------------------------------------------------------

    def _routes(self) -> None:
        app = self.app
        index_path = Path(self.config.WEB_DIR) / "index.html"

        @app.get("/", include_in_schema=False)
        async def index() -> Any:
            if not index_path.is_file():
                return JSONResponse(
                    {"error": "web/index.html не найден", "path": str(index_path)},
                    status_code=500,
                )
            return FileResponse(index_path, media_type="text/html; charset=utf-8")

        @app.get("/api/state")
        async def api_state() -> dict[str, Any]:
            return await self._state()

        @app.post("/api/modules/{name}/toggle")
        async def api_toggle(name: str) -> dict[str, Any]:
            known = {m["name"]: m for m in self._modules_view()}
            if name not in known and name not in getattr(self.loader, "records", {}):
                raise HTTPException(status_code=404, detail=f"Модуль не найден: {name}")
            if name == "system" or known.get(name, {}).get("protected"):
                raise HTTPException(status_code=403, detail="Системный модуль защищён")

            try:
                enabled = await self.loader.toggle(name)
            except ModuleLoadError as exc:
                log_event("ERROR", f"toggle {name}: {exc}", source="web")
                raise HTTPException(status_code=422, detail=f"[{exc.stage}] {exc.detail}") from exc
            except Exception as exc:  # noqa: BLE001
                log_event("ERROR", f"toggle {name}: {exc}", source="web")
                raise HTTPException(status_code=422, detail=str(exc)) from exc

            await self.loader.push_state()
            state = await self._state()
            self._fanout(state)
            log_event("INFO", f"Модуль {name}: {'включён' if enabled else 'выключен'} (веб)",
                      source="web")
            # module — карточка в том же формате, что и state.modules[]
            module = next((m for m in state["modules"] if m["name"] == name), None)
            return {
                "ok": True,
                "name": name,
                "enabled": bool(enabled),
                "module": module,
                "prefix": state["prefix"],
                "modules": state["modules"],
                "modules_active": state["modules_active"],
            }

        @app.post("/api/settings/prefix")
        async def api_prefix(payload: PrefixPayload) -> dict[str, Any]:
            value = payload.prefix.strip()
            if not 1 <= len(value) <= 3 or any(ch.isspace() for ch in value):
                raise HTTPException(status_code=422, detail="Префикс: 1–3 символа без пробелов")

            await self.db.set_setting("prefix", value)
            broker.publish({"type": "prefix", "prefix": value})
            await self._broadcast_state()
            log_event("INFO", f"Префикс изменён: {value} (веб)", source="web")
            return {"ok": True, "prefix": value}

        @app.websocket("/ws")
        async def ws_endpoint(websocket: WebSocket) -> None:
            await websocket.accept()
            queue: asyncio.Queue = asyncio.Queue(maxsize=256)
            self._clients.add(queue)
            pump = asyncio.create_task(self._broker_pump(), name="celestia-ws-pump")
            try:
                await websocket.send_json(await self._state())
                while True:
                    event = await queue.get()
                    await websocket.send_json(event)
            except WebSocketDisconnect:
                pass
            except Exception as exc:  # noqa: BLE001
                if not _is_closed(exc):
                    log_event("DEBUG", f"WS закрыт: {exc}", source="web")
            finally:
                self._clients.discard(queue)
                pump.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await pump
                with contextlib.suppress(Exception):
                    await websocket.close()

    # ------------------------------------------------------------------
    # Жизненный цикл
    # ------------------------------------------------------------------

    async def serve(self) -> None:
        host = self.config.WEB_HOST
        if host not in LOCAL_HOSTS:
            log_event("WARNING", f"WEB_HOST={host} не локальный — принудительно 127.0.0.1",
                      source="web")
            host = "127.0.0.1"

        config = uvicorn.Config(
            self.app,
            host=host,
            port=int(self.config.WEB_PORT),
            log_level="error",
            access_log=False,
            lifespan="off",
            loop="asyncio",
        )
        server = uvicorn.Server(config)
        # Сигналами владеет main.py: uvicorn не должен перехватывать Ctrl+C.
        server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
        if hasattr(server, "capture_signals"):
            server.capture_signals = contextlib.nullcontext  # type: ignore[method-assign]
        self._server = server

        self._metrics_task = asyncio.create_task(self._metrics_loop(), name="celestia-metrics")
        log_event("INFO", f"Dashboard слушает http://{host}:{self.config.WEB_PORT}", source="web")
        try:
            await server.serve()
        except asyncio.CancelledError:
            raise
        except SystemExit as exc:  # порт занят — не роняем весь процесс
            log_event("ERROR", f"Dashboard не поднялся (порт занят?): {exc}", source="web")
        except Exception as exc:  # noqa: BLE001
            log_event("ERROR", f"Dashboard: {exc}", source="web")
        finally:
            await self._stop_tasks()

    async def _stop_tasks(self) -> None:
        if self._metrics_task is not None:
            self._metrics_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._metrics_task
            self._metrics_task = None

    async def shutdown(self) -> None:
        """Мягкая остановка: гасим uvicorn, метрики и закрываем вкладки."""
        if self._closing:
            return
        self._closing = True

        if self._server is not None:
            self._server.should_exit = True
            for _ in range(50):  # до 5 секунд на graceful shutdown
                if not getattr(self._server, "started", False):
                    break
                await asyncio.sleep(0.1)

        await self._stop_tasks()

        for queue in tuple(self._clients):
            with contextlib.suppress(asyncio.QueueFull):
                queue.put_nowait({"type": "shutdown"})
        self._clients.clear()