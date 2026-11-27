"""InlineBot Celestia: меню владельца, модули, префикс, логи + реестры хуков.

Изменения:
  • статус «Юзербот: Запущен», подпись «синхронизировано с ядром»;
  • команда меню /help через set_bot_commands;
  • /start и /help в ЛС отвечают приветствием + кнопка главного меню.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from typing import Any, Awaitable, Callable

from pyrogram import Client, enums, filters
from pyrogram.handlers import CallbackQueryHandler, InlineQueryHandler, MessageHandler
from pyrogram.types import (
    BotCommand,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQuery,
    InlineQueryResultArticle,
    InputTextMessageContent,
    Message,
    ReplyParameters,
)

from core import APP_NAME, __version__
from core.config import Config
from core.database import Database
from core.loader import ModuleLoader
from core.logs import broker, log_event

PAGE_SIZE = 6
HTML = enums.ParseMode.HTML

STATUS_TEXT = "Юзербот: Запущен"
SYNC_TEXT = "синхронизировано с ядром"

InlineHook = Callable[[str], Awaitable[tuple[str, str, str, InlineKeyboardMarkup | None] | None]]
CallbackHook = Callable[[Client, CallbackQuery], Awaitable[None]]


def _fmt_uptime(seconds: float) -> str:
    seconds = int(max(0, seconds))
    d, rem = divmod(seconds, 86400)
    h, rem = divmod(rem, 3600)
    m, s = divmod(rem, 60)
    if d:
        return f"{d}д {h}ч {m}м"
    if h:
        return f"{h}ч {m}м"
    return f"{m}м {s}с"


class InlineBot:
    def __init__(
        self,
        db: Database,
        loader: ModuleLoader,
        config: Config,
        bot_token: str,
        owner_id: int,
        started_at: float | None = None,
    ) -> None:
        self.db = db
        self.loader = loader
        self.config = config
        self.owner_id = int(owner_id)
        self.started_at = started_at or time.time()
        self.dashboard: Any = None

        self.client = Client(
            "celestia_bot",
            bot_token=bot_token,
            api_id=config.API_ID,
            api_hash=config.API_HASH,
            workdir=str(config.DATA_DIR),
            parse_mode=enums.ParseMode.DISABLED,
            sleep_threshold=30,
        )

        self.username: str | None = None
        self.inline_handlers: dict[str, InlineHook] = {}
        self.callback_handlers: dict[str, CallbackHook] = {}
        self._prefix_wait: dict[int, float] = {}
        self._handlers: list[tuple[Any, int]] = []

    # ---------- жизненный цикл ----------

    async def start(self) -> None:
        await self.client.start()
        me = await self.client.get_me()
        self.username = me.username

        with contextlib.suppress(Exception):
            await self.client.set_bot_commands([
                BotCommand("help", "Открыть панель управления Celestia"),
            ])

        self._add(MessageHandler(self._on_private, filters.private & filters.command(["start", "help"])), 1)
        self._add(MessageHandler(self._on_prefix_text, filters.private & filters.text), 2)
        self._add(CallbackQueryHandler(self._on_callback), 3)
        self._add(InlineQueryHandler(self._on_inline), 4)

        log_event("INFO", f"Помощник запущен: @{self.username}", source="inline")

    def _add(self, handler: Any, group: int) -> None:
        self.client.add_handler(handler, group)
        self._handlers.append((handler, group))

    async def stop(self) -> None:
        for handler, group in self._handlers:
            with contextlib.suppress(Exception):
                self.client.remove_handler(handler, group)
        self._handlers.clear()
        with contextlib.suppress(Exception):
            await self.client.stop()

    # ---------- приветствие в ЛС ----------

    async def _on_private(self, client: Client, message: Message) -> None:
        sender = message.from_user
        if sender is None or sender.id != self.owner_id:
            with contextlib.suppress(Exception):
                await client.send_message(
                    message.chat.id,
                    "Этот помощник обслуживает только своего владельца.",
                    reply_parameters=ReplyParameters(message_id=message.id),
                )
            return

        handle = f"@{sender.username}" if sender.username else (sender.first_name or "владелец")
        text = (
            f"<blockquote><b>✦ {APP_NAME} Helper</b>\n"
            f"Привет, {handle}, Я — твой персональный бот-помощник юзербота Celestia!\n"
            f"<i>⊹ {SYNC_TEXT}</i></blockquote>"
        )
        kb = InlineKeyboardMarkup([[
            InlineKeyboardButton("◈ Панель управления", callback_data="menu:main"),
        ]])
        with contextlib.suppress(Exception):
            await client.send_message(
                message.chat.id,
                text,
                parse_mode=HTML,
                reply_markup=kb,
                reply_parameters=ReplyParameters(message_id=message.id),
            )

    # ---------- карточки ----------

    async def _main_card(self) -> tuple[str, InlineKeyboardMarkup]:
        prefix = await self.db.get_prefix()
        modules = self.loader.snapshot()
        active = sum(1 for m in modules if m["loaded"])
        uptime = _fmt_uptime(time.time() - self.started_at)
        text = (
            f"<blockquote><b>✦ {APP_NAME} v{__version__}</b>\n"
            f"▸ Статус: <code>{STATUS_TEXT}</code>\n"
            f"▸ Аптайм: <code>{uptime}</code>\n"
            f"▸ Модули: <code>{active}/{len(modules)}</code>\n"
            f"▸ Префикс: <code>{prefix}</code>\n"
            f"<i>⊹ {SYNC_TEXT}</i></blockquote>"
        )
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("◈ Модули", callback_data="mods:0")],
            [
                InlineKeyboardButton("⌘ Префикс", callback_data="pref:menu"),
                InlineKeyboardButton("≡ Логи", callback_data="logs:0"),
            ],
            [InlineKeyboardButton("⟳ Обновить", callback_data="menu:main")],
        ])
        return text, kb

    async def _modules_card(self, page: int) -> tuple[str, InlineKeyboardMarkup]:
        modules = self.loader.snapshot()
        total = len(modules)
        pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
        page = max(0, min(page, pages - 1))
        chunk = modules[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]

        lines = [f"<blockquote><b>◈ Модули</b> · стр. <code>{page + 1}/{pages}</code>"]
        rows: list[list[InlineKeyboardButton]] = []
        for mod in chunk:
            mark = "🟢" if mod["loaded"] else "🔴"
            lines.append(f"▸ {mark} <code>{mod['name']}</code> · {mod['kind']}")
            label = f"{mark} {mod['name']}"
            if len(label.encode("utf-8")) + len(b"toggle:") <= 64:
                rows.append([InlineKeyboardButton(label, callback_data=f"toggle:{mod['name']}")])
            else:
                lines[-1] += " <i>(имя слишком длинное для кнопки)</i>"

        nav: list[InlineKeyboardButton] = []
        if page > 0:
            nav.append(InlineKeyboardButton("←", callback_data=f"mods:{page - 1}"))
        nav.append(InlineKeyboardButton("✦ Меню", callback_data="menu:main"))
        if page < pages - 1:
            nav.append(InlineKeyboardButton("→", callback_data=f"mods:{page + 1}"))
        rows.append(nav)
        lines.append(f"<i>⊹ {SYNC_TEXT}</i></blockquote>")
        return "\n".join(lines), InlineKeyboardMarkup(rows)

    async def _prefix_card(self) -> tuple[str, InlineKeyboardMarkup]:
        prefix = await self.db.get_prefix()
        text = (
            f"<blockquote><b>⌘ Префикс команд</b>\n"
            f"▸ Текущий: <code>{prefix}</code>\n"
            f"<i>⊹ выбери кнопкой или отправь свой сообщением</i></blockquote>"
        )
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton(p, callback_data=f"pref:set:{p}") for p in (".", "!", "/", "?")],
            [InlineKeyboardButton("✎ Ввести свой", callback_data="pref:wait")],
            [InlineKeyboardButton("✦ Меню", callback_data="menu:main")],
        ])
        return text, kb

    async def _logs_card(self) -> tuple[str, InlineKeyboardMarkup]:
        rows = await self.db.recent_logs(8)
        lines = ["<blockquote><b>≡ Последние события</b>"]
        for row in rows:
            stamp = time.strftime("%H:%M:%S", time.localtime(row["ts"]))
            msg = str(row["message"])[:120]
            lines.append(f"▸ <code>{stamp}</code> {row['level']}: {msg}")
        if not rows:
            lines.append("⊹ пусто")
        lines.append("</blockquote>")
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("⟳ Обновить", callback_data="logs:0")],
            [InlineKeyboardButton("✦ Меню", callback_data="menu:main")],
        ])
        return "\n".join(lines), kb

    # ---------- inline ----------

    async def _on_inline(self, client: Client, query: InlineQuery) -> None:
        user = query.from_user
        if user is None or user.id != self.owner_id:
            with contextlib.suppress(Exception):
                await client.answer_inline_query(
                    query.id, results=[], cache_time=1, is_personal=True,
                    switch_pm_text="Доступно только владельцу", switch_pm_parameter="denied",
                )
            return

        raw = (query.query or "").strip()

        # хуки модулей: "<prefix>:<payload>"
        if ":" in raw:
            hook_prefix, payload = raw.split(":", 1)
            hook = self.inline_handlers.get(hook_prefix.strip())
            if hook is not None:
                try:
                    result = await hook(payload.strip())
                except Exception as exc:  # noqa: BLE001
                    log_event("ERROR", f"inline-хук {hook_prefix}: {exc}", source="inline")
                    result = None
                if result is not None:
                    title, description, text_html, markup = result
                    article = InlineQueryResultArticle(
                        title=title,
                        description=description,
                        input_message_content=InputTextMessageContent(
                            text_html, parse_mode=HTML),
                        reply_markup=markup,
                    )
                    with contextlib.suppress(Exception):
                        await client.answer_inline_query(
                            query.id, results=[article], cache_time=0, is_personal=True)
                    return

        text, kb = await self._main_card()
        article = InlineQueryResultArticle(
            title=f"{APP_NAME} · панель управления",
            description=STATUS_TEXT,
            input_message_content=InputTextMessageContent(text, parse_mode=HTML),
            reply_markup=kb,
        )
        with contextlib.suppress(Exception):
            await client.answer_inline_query(
                query.id, results=[article], cache_time=0, is_personal=True)

    # ---------- callbacks ----------

    async def _on_callback(self, client: Client, query: CallbackQuery) -> None:
        data = query.data or ""

        # хуки модулей вызываются ДО общего owner-guard
        if ":" in data:
            prefix = data.split(":", 1)[0]
            hook = self.callback_handlers.get(prefix)
            if hook is not None:
                try:
                    await hook(client, query)
                except Exception as exc:  # noqa: BLE001
                    log_event("ERROR", f"callback-хук {prefix}: {exc}", source="inline")
                    with contextlib.suppress(Exception):
                        await query.answer("Ошибка обработчика", show_alert=True)
                return

        user = query.from_user
        if user is None or user.id != self.owner_id:
            with contextlib.suppress(Exception):
                await query.answer("Доступно только владельцу", show_alert=True)
            return

        try:
            if data == "menu:main":
                text, kb = await self._main_card()
            elif data.startswith("mods:"):
                text, kb = await self._modules_card(int(data.split(":")[1]))
            elif data.startswith("logs:"):
                text, kb = await self._logs_card()
            elif data == "pref:menu":
                text, kb = await self._prefix_card()
            elif data == "pref:wait":
                self._prefix_wait[user.id] = time.time()
                await query.answer("Отправь новый префикс сообщением (1–3 символа)")
                return
            elif data.startswith("pref:set:"):
                new_prefix = data.split(":", 2)[2]
                await self._apply_prefix(new_prefix)
                await query.answer(f"Префикс: {new_prefix}")
                text, kb = await self._prefix_card()
            elif data.startswith("toggle:"):
                name = data.split(":", 1)[1]
                if name == "system":
                    await query.answer("Системный модуль защищён", show_alert=True)
                    return
                state = await self.loader.toggle(name)
                await self._push_web_state()
                await query.answer(f"{name}: {'включён' if state else 'выключен'}")
                text, kb = await self._modules_card(0)
            else:
                await query.answer()
                return

            await self._edit_query_message(query, text, kb)
            with contextlib.suppress(Exception):
                await query.answer()

        except Exception as exc:  # noqa: BLE001
            log_event("ERROR", f"callback {data}: {exc}", source="inline")
            with contextlib.suppress(Exception):
                await query.answer("Ошибка обработки", show_alert=True)

    async def _edit_query_message(self, query: CallbackQuery, text: str, kb: InlineKeyboardMarkup) -> None:
        if query.inline_message_id:
            with contextlib.suppress(Exception):
                await self.client.edit_inline_text(
                    query.inline_message_id, text=text, parse_mode=HTML, reply_markup=kb)
        elif query.message is not None:
            with contextlib.suppress(Exception):
                await query.message.edit_text(text, parse_mode=HTML, reply_markup=kb)

    # ---------- префикс ----------

    async def _on_prefix_text(self, client: Client, message: Message) -> None:
        sender = message.from_user
        if sender is None or sender.id != self.owner_id:
            return
        started = self._prefix_wait.pop(sender.id, None)
        if started is None or time.time() - started > 120:
            return
        value = (message.text or "").strip()
        if not 1 <= len(value) <= 3 or any(ch.isspace() for ch in value):
            with contextlib.suppress(Exception):
                await client.send_message(
                    message.chat.id,
                    "Префикс: 1–3 символа без пробелов.",
                    reply_parameters=ReplyParameters(message_id=message.id),
                )
            return
        await self._apply_prefix(value)
        text, kb = await self._prefix_card()
        with contextlib.suppress(Exception):
            await client.send_message(
                message.chat.id, text, parse_mode=HTML, reply_markup=kb,
                reply_parameters=ReplyParameters(message_id=message.id),
            )

    async def _apply_prefix(self, value: str) -> None:
        await self.db.set_setting("prefix", value)
        broker.publish({"type": "prefix", "prefix": value})
        log_event("INFO", f"Префикс изменён: {value}", source="inline")
        await self._push_web_state()

    async def _push_web_state(self) -> None:
        if self.dashboard is not None:
            with contextlib.suppress(Exception):
                await self.dashboard._broadcast_state()