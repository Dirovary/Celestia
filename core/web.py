"""Dashboard Celestia: FastAPI + uvicorn в общем event loop.

Доступ (шаг 2): токен + проверка Host/Origin, cookie HttpOnly/SameSite=Strict.
Токен печатается ТОЛЬКО в консоль и не попадает в таблицу logs.
О запуске сообщает одна строка в сводке main.py; здесь на успешном старте
дополнительных INFO нет — только ссылка с токеном в консоль. Ошибки логируются.

Производительность (шаг 3):
• ОДИН глобальный broker-pump на процесс вместо pump на каждое WS-соединение;
• всплеск событий state склеивается в один пересчёт за STATE_COALESCE;
• GET /api/state и первое сообщение WS берут снимок из кэша STATE_TTL;
• psutil.Process создаётся один раз, cpu_percent прогрет.

Метаданные: _modules_view() пропускает title/author/version/description/tags
из snapshot() — иначе фронт их не увидит.

Формат команд единый для REST и WS:
    commands: [{"name": "ai", "help": "Вопрос к AI"}, ...]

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
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from pydantic import BaseModel, Field
from pyrogram import Client, raw

from core import APP_NAME, __version__
from core.config import Config
from core.database import Database
from core.loader import NAME_RE, ModuleLoader, ModuleLoadError
from core.logs import broker, console_line, log_event
from core.security import (
    COOKIE_NAME,
    DashboardAccess,
    new_token,
    normalize_prefix,
    token_matches,
)

METRICS_INTERVAL = 2.0
STATE_COALESCE = 0.15            # окно склейки всплеска событий state
STATE_TTL = 1.0                  # кэш снимка для GET /api/state и первого WS-кадра
LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
COOKIE_MAX_AGE = 7 * 24 * 3600


class PrefixPayload(BaseModel):
    prefix: str = Field(..., min_length=1, max_length=3)


def _is_closed(exc: BaseException) -> bool:
    """Закрытие вкладки: имена классов вместо хрупких импортов websockets."""
    return type(exc).__name__ in {
        "WebSocketDisconnect", "ConnectionClosedOK", "ConnectionClosedError",
        "ClientDisconnected", "WebSocketDisconnected",
    }


def _normalize_commands(raw: Any) -> list[dict[str, str]]:
    """Приводит команды модуля к [{"name": str, "help": str}]."""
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
        self._pump_task: asyncio.Task | None = None
        self._server: uvicorn.Server | None = None
        self._closing = False
        self._access: DashboardAccess | None = None

        self._state_cache: dict[str, Any] | None = None
        self._state_ts: float = 0.0
        self._state_lock = asyncio.Lock()
        self._proc: Any = None

        self.app = FastAPI(title=f"{APP_NAME} Dashboard", docs_url=None, redoc_url=None)
        self._routes()
        self._install_guard()

    # ------------------------------------------------------------------
    # Доступ
    # ------------------------------------------------------------------
    async def _ensure_access(self) -> DashboardAccess:
        if self._access is not None:
            return self._access

        token = self.config.WEB_TOKEN
        if not token:
            token = (await self.db.get_setting("web_token", "")) or ""
        if not token:
            token = new_token()
            await self.db.set_setting("web_token", token)

        self._access = DashboardAccess(token=token, port=int(self.config.WEB_PORT))
        # Адрес уже объявлен в сводке main.py — здесь не дублируем INFO.
        # Ссылка с токеном: только консоль, никогда через log_event (БД/WS).
        console_line(f"  ⟶ открой в браузере: {self.access_url}", style="green")
        return self._access

    @property
    def access_url(self) -> str:
        """Ссылка с токеном. Не логировать через log_event — только консоль."""
        if self._access is None:
            return self.config.dashboard_url
        return f"{self.config.dashboard_url}/?token={self._access.token}"

    def _install_guard(self) -> None:
        app = self.app

        @app.middleware("http")
        async def access_guard(request: Request, call_next: Any) -> Response:
            access = self._access
            if access is None:
                return JSONResponse({"error": "Dashboard ещё не запущен"}, status_code=503)

            host_header = request.headers.get("host")
            if not access.host_ok(host_header):
                log_event("WARNING", f"Dashboard: отклонён Host={host_header!r}", source="web")
                return JSONResponse({"error": "Недопустимый Host"}, status_code=403)

            origin = request.headers.get("origin")
            if request.method in MUTATING_METHODS and not access.origin_ok(origin):
                log_event("WARNING", f"Dashboard: отклонён Origin={origin!r}", source="web")
                return JSONResponse({"error": "Недопустимый Origin"}, status_code=403)

            token, _source = access.pick_token(
                request.headers, request.query_params, request.cookies
            )
            if not token_matches(token, access.token):
                return JSONResponse(
                    {"error": "Нет доступа: открой ссылку с токеном из консоли Celestia"},
                    status_code=401,
                )

            response = await call_next(request)
            response.headers.setdefault("Referrer-Policy", "no-referrer")
            response.headers.setdefault("X-Content-Type-Options", "nosniff")
            response.headers.setdefault("X-Frame-Options", "DENY")
            if request.url.path.startswith("/api/"):
                response.headers.setdefault("Cache-Control", "no-store")
            return response

    # ------------------------------------------------------------------
    # Состояние
    # ------------------------------------------------------------------
    def _modules_view(self) -> list[dict[str, Any]]:
        """Единый источник правды — snapshot(); records только как фолбэк.

        Метаданные шапки (title/author/version/description/tags) пробрасываются
        насквозь: без них фронт видит только имя и команды.
        """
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
                    "title": getattr(record, "title", ""),
                    "author": getattr(record, "author", ""),
                    "version": getattr(record, "version", ""),
                    "description": getattr(record, "description", ""),
                    "tags": getattr(record, "tags", []),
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
                "enabled": bool(item.get("enabled", loaded)),
                "protected": bool(item.get("protected", name == "system")),
                "title": str(item.get("title") or name),
                "author": str(item.get("author") or ""),
                "version": str(item.get("version") or ""),
                "description": str(item.get("description") or ""),
                "tags": [str(t) for t in (item.get("tags") or [])],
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
            if self._proc is None:
                self._proc = psutil.Process()
                self._proc.cpu_percent(interval=None)   # прогрев счётчика
            return {
                "ram_percent": float(psutil.virtual_memory().percent),
                "ram_used_mb": round(self._proc.memory_info().rss / (1024 * 1024), 1),
                "cpu_percent": float(self._proc.cpu_percent(interval=None)),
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
        state = {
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
        self._state_cache = state
        self._state_ts = time.monotonic()
        return state

    async def _state_cached(self) -> dict[str, Any]:
        """Снимок не старше STATE_TTL: защищает от шторма при открытии вкладок."""
        now = time.monotonic()
        if self._state_cache is not None and now - self._state_ts <= STATE_TTL:
            return self._state_cache
        async with self._state_lock:
            now = time.monotonic()
            if self._state_cache is not None and now - self._state_ts <= STATE_TTL:
                return self._state_cache
            return await self._state()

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
        """Единственный на процесс: LogBroker → все WS-вкладки.

        Всплеск событий state склеивается в один пересчёт.
        """
        queue = broker.subscribe()
        loop = asyncio.get_running_loop()
        try:
            while not self._closing:
                event = await queue.get()
                if not (isinstance(event, dict) and event.get("type") == "state"):
                    self._fanout(event)
                    continue

                deadline = loop.time() + STATE_COALESCE
                while True:
                    remaining = deadline - loop.time()
                    if remaining <= 0:
                        break
                    try:
                        nxt = await asyncio.wait_for(queue.get(), timeout=remaining)
                    except asyncio.TimeoutError:
                        break
                    if isinstance(nxt, dict) and nxt.get("type") == "state":
                        continue        # ещё одно state — ждём дальше
                    self._fanout(nxt)
                await self._broadcast_state()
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
        async def index(request: Request) -> Any:
            access = self._access
            if access is not None and request.query_params.get("token"):
                response = RedirectResponse(url="/", status_code=303)
                response.set_cookie(
                    COOKIE_NAME, access.token,
                    max_age=COOKIE_MAX_AGE, httponly=True,
                    samesite="strict", path="/",
                )
                return response
            if not index_path.is_file():
                return JSONResponse(
                    {"error": "web/index.html не найден", "path": str(index_path)},
                    status_code=500,
                )
            return FileResponse(index_path, media_type="text/html; charset=utf-8")

        @app.get("/api/state")
        async def api_state() -> dict[str, Any]:
            return await self._state_cached()

        @app.post("/api/modules/{name}/toggle")
        async def api_toggle(name: str) -> dict[str, Any]:
            if not NAME_RE.match(name):
                raise HTTPException(status_code=422, detail="Недопустимое имя модуля")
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

            state = await self._state()      # свежий снимок, кэш обновлён
            self._fanout(state)
            log_event("INFO", f"Модуль {name}: {'включён' if enabled else 'выключен'} (веб)",
                      source="web")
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
            try:
                value = normalize_prefix(payload.prefix)
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            await self.db.set_setting("prefix", value)   # обновит кэш префикса в БД
            broker.publish({"type": "prefix", "prefix": value})
            await self._broadcast_state()
            log_event("INFO", f"Префикс изменён: {value} (веб)", source="web")
            return {"ok": True, "prefix": value}

        @app.websocket("/ws")
        async def ws_endpoint(websocket: WebSocket) -> None:
            # BaseHTTPMiddleware не покрывает WS — проверяем всё вручную ДО accept().
            access = self._access
            headers = websocket.headers
            if access is None or not access.host_ok(headers.get("host")):
                await websocket.close(code=4403)
                return
            if not access.origin_ok(headers.get("origin")):
                log_event("WARNING",
                          f"WS: отклонён Origin={headers.get('origin')!r}", source="web")
                await websocket.close(code=4403)
                return
            token, _source = access.pick_token(
                headers, websocket.query_params, websocket.cookies
            )
            if not token_matches(token, access.token):
                await websocket.close(code=4401)
                return

            await websocket.accept()
            queue: asyncio.Queue = asyncio.Queue(maxsize=256)
            self._clients.add(queue)
            # Свой pump больше НЕ создаём: события раздаёт один глобальный.
            try:
                await websocket.send_json(await self._state_cached())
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
                with contextlib.suppress(Exception):
                    await websocket.close()

    # ------------------------------------------------------------------
    # Жизненный цикл
    # ------------------------------------------------------------------
    async def serve(self) -> None:
        await self._ensure_access()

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
        server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
        if hasattr(server, "capture_signals"):
            server.capture_signals = contextlib.nullcontext  # type: ignore[method-assign]
        self._server = server

        self._pump_task = asyncio.create_task(self._broker_pump(), name="celestia-broker-pump")
        self._metrics_task = asyncio.create_task(self._metrics_loop(), name="celestia-metrics")
        # Успешный старт не логируем: адрес уже объявлен в сводке main.py.
        # Неудача (порт занят и т.п.) даст ERROR ниже — тишина = всё поднялось.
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
        for attr in ("_metrics_task", "_pump_task"):
            task = getattr(self, attr, None)
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
                setattr(self, attr, None)

    async def shutdown(self) -> None:
        """Мягкая остановка: гасим uvicorn, pump, метрики и закрываем вкладки."""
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