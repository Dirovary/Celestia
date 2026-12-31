from __future__ import annotations

import asyncio
import contextlib
import signal
import sys
import time

from pyrogram import Client, enums

from core import APP_NAME, __version__
from core.bot_setup import ensure_helper_token
from core.config import Config, ConfigError
from core.database import Database
from core.inline_bot import InlineBot
from core.loader import ModuleLoader
from core.logs import console_line, detach_logging, flush_logs, log_event, setup_logging
from core.web import Dashboard

HEARTBEAT_INTERVAL = 300.0
PROXY_CHECK_TIMEOUT = 3.0


class Runtime:
    """Общее состояние процесса: событие мягкого останова для .stop / Ctrl+C."""

    def __init__(self) -> None:
        self.stop_event: asyncio.Event = asyncio.Event()
        self.started_at: float = time.time()
        self.reason: str = "сигнал завершения"

    def request_stop(self, reason: str = "команда .stop") -> None:
        if not self.stop_event.is_set():
            self.reason = reason
            self.stop_event.set()


def _install_signal_handlers(runtime: Runtime) -> None:
    """Сигналы через getattr — на Termux/Windows часть сигналов отсутствует."""
    loop = asyncio.get_running_loop()
    for name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        sig = getattr(signal, name, None)
        if sig is None:
            continue
        with contextlib.suppress(NotImplementedError, RuntimeError, ValueError):
            loop.add_signal_handler(sig, runtime.request_stop, f"сигнал {name}")


async def _heartbeat(db: Database, runtime: Runtime) -> None:
    """Фоновый пульс ядра: пишет отметку в БД раз в 5 минут."""
    while not runtime.stop_event.is_set():
        try:
            await db.set_setting("core.heartbeat", str(time.time()))
        except Exception as exc:  # noqa: BLE001 — пульс не должен ронять ядро
            log_event("WARNING", f"Heartbeat: {exc}", source="core")
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(runtime.stop_event.wait(), timeout=HEARTBEAT_INTERVAL)


async def _check_proxy(cfg: Config) -> None:
    """TCP-проба прокси до старта клиента: понятный WARNING вместо зависания.

    Только TCP-соединение, без SOCKS-рукопожатия: проверяем, что порт слушает.
    Неудача не прерывает запуск — прокси может подняться позже.
    """
    if not cfg.PROXY:
        return
    host = cfg.PROXY["hostname"]
    port = int(cfg.PROXY["port"])
    try:
        _reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port), timeout=PROXY_CHECK_TIMEOUT
        )
    except Exception as exc:  # noqa: BLE001
        log_event(
            "WARNING",
            f"Прокси {cfg.proxy_label} недоступен: {type(exc).__name__}. "
            f"Проверь, что клиент запущен и порт верный — Telegram может не подключиться.",
            source="core",
        )
        return
    writer.close()
    with contextlib.suppress(Exception):
        await writer.wait_closed()


def _is_token_error(exc: BaseException) -> bool:
    """Похоже ли падение помощника на негодный/отозванный токен."""
    if type(exc).__name__ in {
        "AccessTokenInvalid", "AccessTokenExpired", "BotTokenInvalid",
        "BotInvalid", "Unauthorized",
    }:
        return True
    text = str(exc).upper()
    return "ACCESS_TOKEN" in text or "BOT_TOKEN" in text or "401" in text


async def run() -> None:
    cfg = Config.load()
    cfg.ensure_dirs()

    db = Database(cfg.DB_PATH)
    runtime = Runtime()

    client = Client(
        "celestia",
        api_id=cfg.API_ID,
        api_hash=cfg.API_HASH,
        session_string=cfg.SESSION_STRING or None,
        workdir=str(cfg.DATA_DIR),
        parse_mode=enums.ParseMode.DISABLED,        # HTML задаём точечно в ui
        sleep_threshold=30,
        proxy=cfg.PROXY,                            # None = прямое соединение
    )

    loader: ModuleLoader | None = None
    dashboard: Dashboard | None = None
    helper: InlineBot | None = None
    heartbeat_task: asyncio.Task | None = None
    dashboard_task: asyncio.Task | None = None

    try:
        await db.open()
        setup_logging(db)
        _install_signal_handlers(runtime)

        await _check_proxy(cfg)
        await client.start()
        me = await client.get_me()
        await db.set_setting("owner_id", str(me.id))
        prefix = await db.get_prefix()

        loader = ModuleLoader(client=client, db=db, config=cfg)
        client.celestia_loader = loader          # доступ модулям к загрузчику
        client.celestia_runtime = runtime        # доступ модулям к событию останова
        client.celestia_helper = None

        loaded = await loader.load_all()

        # --- помощник: токен из .env → БД → авторегистрация у @BotFather ---
        bot_token, bot_username, freshly_created = await ensure_helper_token(
            client=client, db=db, config=cfg
        )
        if bot_token:
            candidate = InlineBot(
                db=db,
                loader=loader,
                config=cfg,
                bot_token=bot_token,
                owner_id=me.id,
                started_at=runtime.started_at,
            )
            try:
                await candidate.start()
                helper = candidate
                client.celestia_helper = helper
            except Exception as exc:  # noqa: BLE001 — помощник опционален
                log_event("WARNING",
                          f"Помощник не запустился: {exc}. Работаем без него.",
                          source="core")
                with contextlib.suppress(Exception):
                    await candidate.stop()
                helper = None
                client.celestia_helper = None
                # токен из БД протух/отозван — убираем, чтобы следующий старт создал нового
                if not cfg.BOT_TOKEN and _is_token_error(exc):
                    with contextlib.suppress(Exception):
                        await db.delete_setting("bot_token")
                        await db.delete_setting("bot_username")
                        log_event("INFO",
                                  "Негодный токен помощника удалён из БД — "
                                  "при следующем запуске будет создан новый.",
                                  source="core")
        else:
            helper = None

        # --- Dashboard (только локаль) ---
        dashboard = Dashboard(
            db=db,
            loader=loader,
            config=cfg,
            client=client,
            started_at=runtime.started_at,
        )
        if helper is not None:
            helper.dashboard = dashboard

        dashboard_task = asyncio.create_task(dashboard.serve(), name="celestia-dashboard")
        heartbeat_task = asyncio.create_task(_heartbeat(db, runtime), name="celestia-heartbeat")

        # --- компактный вывод о запуске ---
        account = f"@{me.username}" if me.username else (me.first_name or str(me.id))
        modules_line = ", ".join(sorted(r.name for r in loaded)) or "—"
        helper_line = f"@{helper.username}" if helper is not None else "отключён"

        log_event("INFO", f"{APP_NAME} v{__version__} · ядро запущено", source="core")
        log_event("INFO", f"Аккаунт: {account} (id {me.id})", source="core")
        log_event("INFO", f"Прокси: {cfg.proxy_label}", source="core")
        log_event("INFO", f"Помощник: {helper_line}", source="core")
        log_event("INFO", f"Dashboard: {cfg.dashboard_url}", source="core")
        log_event("INFO", f"Префикс: {prefix} · Модули: {modules_line}", source="core")

        # --- единственный /start созданному боту ---
        if helper is not None and freshly_created and helper.username:
            with contextlib.suppress(Exception):
                await client.send_message(helper.username, "/start")
                log_event("INFO", f"Отправлен /start @{helper.username}", source="core")

        await runtime.stop_event.wait()

    except KeyboardInterrupt:
        runtime.request_stop("KeyboardInterrupt")
    except Exception as exc:  # noqa: BLE001
        log_event("ERROR", f"Фатальная ошибка запуска: {exc}", source="core")
        raise
    finally:
        # Обратный порядок останова, каждый шаг изолирован.
        if heartbeat_task is not None:
            heartbeat_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await heartbeat_task

        if dashboard is not None:
            with contextlib.suppress(Exception):
                await dashboard.shutdown()
        if dashboard_task is not None:
            dashboard_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await dashboard_task

        if helper is not None:
            with contextlib.suppress(Exception):
                await helper.stop()

        if loader is not None:
            with contextlib.suppress(Exception):
                await loader.unload_all()

        with contextlib.suppress(Exception):
            await client.stop()

        # Хвост логов дописываем ДО закрытия БД, иначе события останова теряются.
        with contextlib.suppress(Exception):
            await flush_logs(timeout=3.0)
        detach_logging()

        with contextlib.suppress(Exception):
            await db.close()

        console_line(f"{APP_NAME} остановлена ({runtime.reason}).")


def main() -> None:
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        pass
    except ConfigError as exc:
        console_line(str(exc), style="red")
        sys.exit(1)


if __name__ == "__main__":
    main()