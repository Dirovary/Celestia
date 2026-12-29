"""InlineBot Celestia: меню владельца, модули, префикс, логи + хуки модулей.

Безопасность (шаг 2):
• проверка владельца — ПЕРВОЙ строкой в callback, до хуков модулей;
• весь внешний текст проходит через ui.esc;
• префикс валидируется общим normalize_prefix.

Шаг 3:
• реестры хуков берутся у загрузчика ПО ССЫЛКЕ: api.on_inline/on_callback
  работают и до старта помощника, и при горячей перезагрузке модуля;
• маршруты самой панели защищены от перекрытия.

Список модулей:
• нумерация сквозная и позиционная: стр. 2 начинается с 7;
• одна кнопка на модуль: «имя ℹ (N)» → карточка модуля;
• переключение модуля ТОЛЬКО из карточки — в списке кнопок вкл/выкл нет;
• в callback_data всегда ИМЯ модуля, не номер: на устаревшей панели
  (нумерация сдвинулась после установки модуля) действие не уедет на соседа.

Служебные inline-запросы: «mods:0», «menu:main», «logs:0», «pref:menu»,
«info:<имя>» — их использует команда .modules и любые внешние вызовы.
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
    User,
)

from core import APP_NAME, __version__
from core.config import Config
from core.database import Database
from core.loader import NAME_RE, ModuleLoader
from core.logs import broker, log_event
from core.security import normalize_prefix
from core.ui import esc

PAGE_SIZE = 6
HTML = enums.ParseMode.HTML
STATUS_TEXT = "Юзербот: Запущен"
SYNC_TEXT = "синхронизировано с ядром"
PREFIX_WAIT_TTL = 120.0
LOG_LINE_LIMIT = 120
DESC_LIMIT = 300                 # описание модуля в карточке
CMDS_SHOWN = 16                  # команд в карточке до «+N»
CALLBACK_LIMIT = 64              # байт на callback_data у Telegram
BUTTON_NAME_LIMIT = 28           # символов имени на кнопке, дальше многоточие
ARTICLE_TITLE_LIMIT = 64

# Маршруты собственной панели: модуль не может их перехватить.
CORE_CALLBACK_PREFIXES = frozenset({"menu", "mods", "logs", "pref", "toggle", "info"})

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


def _page_of(data: str) -> int:
    try:
        return max(0, int(data.split(":", 1)[1]))
    except (IndexError, ValueError):
        return 0


def _fits(payload: str) -> bool:
    return len(payload.encode("utf-8")) <= CALLBACK_LIMIT


def _info_label(name: str, number: int) -> str:
    """Подпись кнопки списка: «weather ℹ (3)». Payload несёт полное имя."""
    shown = name if len(name) <= BUTTON_NAME_LIMIT else name[: BUTTON_NAME_LIMIT - 1] + "…"
    return f"{shown} ℹ ({number})"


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

        # Общие словари с загрузчиком: горячая перезагрузка модуля сразу
        # обновляет хуки, пересоздавать помощника не нужно.
        inline_registry = getattr(loader, "inline_hooks", None)
        callback_registry = getattr(loader, "callback_hooks", None)
        self.inline_handlers: dict[str, InlineHook] = (
            inline_registry if isinstance(inline_registry, dict) else {}
        )
        self.callback_handlers: dict[str, CallbackHook] = (
            callback_registry if isinstance(callback_registry, dict) else {}
        )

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
        self._add(MessageHandler(self._on_private,
                                 filters.private & filters.command(["start", "help"])), 1)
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

    def _is_owner(self, user: User | None) -> bool:
        return user is not None and int(user.id) == self.owner_id

    # ---------- приветствие в ЛС ----------
    async def _on_private(self, client: Client, message: Message) -> None:
        sender = message.from_user
        if not self._is_owner(sender):
            with contextlib.suppress(Exception):
                await client.send_message(
                    message.chat.id,
                    "Этот помощник обслуживает только своего владельца.",
                    reply_parameters=ReplyParameters(message_id=message.id),
                )
            message.stop_propagation()
            return

        handle = f"@{sender.username}" if sender.username else (sender.first_name or "владелец")
        text = (
            f"<blockquote><b>✦ {APP_NAME} Helper</b>\n"
            f"Привет, {esc(handle)}, Я — твой персональный бот-помощник юзербота Celestia!\n"
            f"<i>⊹ {SYNC_TEXT}</i></blockquote>"
        )
        kb = InlineKeyboardMarkup([[
            InlineKeyboardButton("◈ Панель управления", callback_data="menu:main"),
        ]])
        with contextlib.suppress(Exception):
            await client.send_message(
                message.chat.id, text, parse_mode=HTML, reply_markup=kb,
                reply_parameters=ReplyParameters(message_id=message.id),
            )
        message.stop_propagation()

    # ---------- карточки ----------
    async def _main_card(self) -> tuple[str, InlineKeyboardMarkup]:
        prefix = await self.db.get_prefix()
        modules = self.loader.snapshot()
        active = sum(1 for m in modules if m["loaded"])
        uptime = _fmt_uptime(time.time() - self.started_at)
        hooks = len(self.inline_handlers) + len(self.callback_handlers)
        text = (
            f"<blockquote><b>✦ {APP_NAME} v{esc(__version__)}</b>\n"
            f"▸ Статус: <code>{STATUS_TEXT}</code>\n"
            f"▸ Аптайм: <code>{esc(uptime)}</code>\n"
            f"▸ Модули: <code>{active}/{len(modules)}</code>\n"
            f"▸ Префикс: <code>{esc(prefix)}</code>\n"
            f"▸ Хуки: <code>{hooks}</code>\n"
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
        """Список модулей: нумерация сквозная, кнопка «имя ℹ (N)» на модуль.

        Кнопок включения/выключения здесь НЕТ — переключение только внутри
        карточки модуля, чтобы не нажать соседний тумблер вслепую.
        """
        modules = self.loader.snapshot()
        total = len(modules)
        pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
        page = max(0, min(page, pages - 1))
        start = page * PAGE_SIZE
        chunk = modules[start:start + PAGE_SIZE]

        lines = [
            f"<blockquote><b>◈ Модули</b> · стр. <code>{page + 1}/{pages}</code>"
            f" · всего <code>{total}</code>"
        ]
        rows: list[list[InlineKeyboardButton]] = []

        for offset, mod in enumerate(chunk):
            number = start + offset + 1          # сквозная нумерация
            mark = "🟢" if mod["loaded"] else "🔴"
            name = str(mod["name"])
            version = str(mod.get("version") or "")
            ver = f" v{esc(version)}" if version else ""
            line = (f"<b>{number}.</b> {mark} <code>{esc(name)}</code>{ver}"
                    f" · {esc(mod.get('kind') or 'custom')}")
            if mod.get("protected"):
                line += " <i>(защищён)</i>"
            lines.append(line)

            payload = f"info:{name}:{page}"
            if NAME_RE.match(name) and _fits(payload):
                rows.append([InlineKeyboardButton(
                    _info_label(name, number), callback_data=payload)])
            else:
                lines[-1] += " <i>(имя слишком длинное для кнопки)</i>"

        if not chunk:
            lines.append("⊹ модулей нет")

        nav: list[InlineKeyboardButton] = []
        if page > 0:
            nav.append(InlineKeyboardButton("←", callback_data=f"mods:{page - 1}"))
        nav.append(InlineKeyboardButton("✦ Меню", callback_data="menu:main"))
        if page < pages - 1:
            nav.append(InlineKeyboardButton("→", callback_data=f"mods:{page + 1}"))
        rows.append(nav)
        lines.append(f"<i>⊹ нажми на модуль, чтобы открыть карточку и переключить его</i>")
        lines.append(f"<i>⊹ {SYNC_TEXT}</i></blockquote>")
        return "\n".join(lines), InlineKeyboardMarkup(rows)

    async def _module_card(self, name: str, page: int) -> tuple[str, InlineKeyboardMarkup]:
        """Карточка одного модуля: метаданные из шапки + команды + переключение."""
        back = InlineKeyboardMarkup([
            [InlineKeyboardButton("← К списку", callback_data=f"mods:{page}"),
             InlineKeyboardButton("✦ Меню", callback_data="menu:main")],
        ])
        modules = self.loader.snapshot()
        index = next((i for i, m in enumerate(modules) if str(m.get("name")) == name), None)
        if index is None:
            return (
                f"<blockquote><b>◈ Модуль не найден</b>\n"
                f"⊹ <code>{esc(name)}</code> исчез из списка — обнови панель.</blockquote>",
                back,
            )
        mod = modules[index]
        number = index + 1

        prefix = await self.db.get_prefix()
        title = str(mod.get("title") or name)
        loaded = bool(mod.get("loaded"))
        mark = "🟢" if loaded else "🔴"

        lines = [f"<blockquote><b>◈ #{number} · {esc(title)}</b>",
                 f"▸ ID: <code>{esc(name)}</code>"]
        if mod.get("version"):
            lines.append(f"▸ Версия: <code>{esc(mod['version'])}</code>")
        if mod.get("author"):
            lines.append(f"▸ Автор: {esc(mod['author'])}")
        lines.append(f"▸ Тип: <code>{esc(mod.get('kind') or 'custom')}</code>")
        state = "загружен" if loaded else "выключен"
        if mod.get("protected"):
            state += " · защищён"
        lines.append(f"▸ Состояние: {mark} {state}")

        description = str(mod.get("description") or "")
        if description:
            lines.append(f"\n{esc(description[:DESC_LIMIT])}")

        tags = [str(t) for t in (mod.get("tags") or [])]
        if tags:
            lines.append("\n⊹ " + " · ".join(f"#{esc(t)}" for t in tags[:12]))

        commands = mod.get("commands") or []
        if commands:
            shown = commands[:CMDS_SHOWN]
            cmd_line = ", ".join(f"{prefix}{c['name']}" for c in shown)
            if len(commands) > len(shown):
                cmd_line += f" +{len(commands) - len(shown)}"
            lines.append(f"\n▸ Команды: <code>{esc(cmd_line)}</code>")
        else:
            lines.append("\n▸ Команды: <code>—</code>")
        lines.append(f"<i>⊹ {SYNC_TEXT}</i></blockquote>")

        rows: list[list[InlineKeyboardButton]] = []
        toggle_payload = f"info:{name}:{page}:toggle"
        if not mod.get("protected") and NAME_RE.match(name) and _fits(toggle_payload):
            label = "⏻ Выключить" if loaded else "▶ Включить"
            rows.append([InlineKeyboardButton(label, callback_data=toggle_payload)])
        rows.append([InlineKeyboardButton("← К списку", callback_data=f"mods:{page}"),
                     InlineKeyboardButton("✦ Меню", callback_data="menu:main")])
        return "\n".join(lines), InlineKeyboardMarkup(rows)

    async def _prefix_card(self) -> tuple[str, InlineKeyboardMarkup]:
        prefix = await self.db.get_prefix()
        text = (
            f"<blockquote><b>⌘ Префикс команд</b>\n"
            f"▸ Текущий: <code>{esc(prefix)}</code>\n"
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
            # Обрезаем СЫРОЙ текст, экранируем ПОСЛЕ.
            msg = esc(str(row["message"])[:LOG_LINE_LIMIT])
            lines.append(f"▸ <code>{stamp}</code> {esc(row['level'])}: {msg}")
        if not rows:
            lines.append("⊹ пусто")
        lines.append("</blockquote>")
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("⟳ Обновить", callback_data="logs:0")],
            [InlineKeyboardButton("✦ Меню", callback_data="menu:main")],
        ])
        return "\n".join(lines), kb

    # ---------- служебные inline-маршруты ----------
    async def _inline_card(
        self, raw: str
    ) -> tuple[str, InlineKeyboardMarkup, str] | None:
        """Карточка по служебному запросу: mods:0 / menu:main / logs:0 / pref:menu / info:name.

        Команда .modules шлёт «mods:0» и получает ровно ту же панель,
        что кнопка «◈ Модули» в .help. Префиксы заняты ядром, модуль
        их перехватить не может (см. RESERVED_HOOK_PREFIXES в загрузчике).
        """
        head, _sep, rest = (raw or "").partition(":")
        head = head.strip().lower()
        rest = rest.strip()

        if head == "mods":
            page = int(rest) if rest.isdigit() else 0
            text, kb = await self._modules_card(page)
            return text, kb, "◈ Модули"
        if head == "menu":
            text, kb = await self._main_card()
            return text, kb, f"{APP_NAME} · панель управления"
        if head == "logs":
            text, kb = await self._logs_card()
            return text, kb, "≡ Последние события"
        if head == "pref":
            text, kb = await self._prefix_card()
            return text, kb, "⌘ Префикс команд"
        if head == "info" and rest:
            name = rest.split(":", 1)[0]
            if NAME_RE.match(name):
                text, kb = await self._module_card(name, 0)
                return text, kb, f"◈ {name}"
        return None

    # ---------- inline ----------
    async def _on_inline(self, client: Client, query: InlineQuery) -> None:
        if not self._is_owner(query.from_user):
            with contextlib.suppress(Exception):
                await client.answer_inline_query(
                    query.id, results=[], cache_time=1, is_personal=True,
                    switch_pm_text="Доступно только владельцу", switch_pm_parameter="denied",
                )
            return

        raw = (query.query or "").strip()

        # 1. Служебные маршруты панели (.modules → "mods:0")
        try:
            routed = await self._inline_card(raw)
        except Exception as exc:  # noqa: BLE001
            log_event("ERROR", f"inline-маршрут {raw!r}: {exc}", source="inline")
            routed = None
        if routed is not None:
            text, kb, title = routed
            article = InlineQueryResultArticle(
                title=title[:ARTICLE_TITLE_LIMIT],
                description=STATUS_TEXT,
                input_message_content=InputTextMessageContent(text, parse_mode=HTML),
                reply_markup=kb,
            )
            with contextlib.suppress(Exception):
                await client.answer_inline_query(
                    query.id, results=[article], cache_time=0, is_personal=True)
            return

        # 2. Хуки модулей: "<prefix>:<payload>" — только для владельца (guard выше)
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

        # 3. Главное меню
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
        # OWNER-GUARD ПЕРВЫМ: инлайн-панель живёт в чате, кнопку может нажать любой.
        user = query.from_user
        if not self._is_owner(user):
            with contextlib.suppress(Exception):
                await query.answer("Доступно только владельцу", show_alert=True)
            return

        data = query.data or ""
        head = data.split(":", 1)[0]

        # Хуки модулей — только вне пространства имён самой панели.
        if head and head not in CORE_CALLBACK_PREFIXES:
            hook = self.callback_handlers.get(head)
            if hook is not None:
                try:
                    await hook(client, query)
                except Exception as exc:  # noqa: BLE001
                    log_event("ERROR", f"callback-хук {head}: {exc}", source="inline")
                    with contextlib.suppress(Exception):
                        await query.answer("Ошибка обработчика", show_alert=True)
                return

        try:
            if data == "menu:main":
                text, kb = await self._main_card()
            elif data.startswith("mods:"):
                text, kb = await self._modules_card(_page_of(data))
            elif data.startswith("logs:"):
                text, kb = await self._logs_card()
            elif data == "pref:menu":
                text, kb = await self._prefix_card()
            elif data == "pref:wait":
                self._prune_prefix_wait()
                self._prefix_wait[self.owner_id] = time.time()
                await query.answer("Отправь новый префикс сообщением (1–3 символа)")
                return
            elif data.startswith("pref:set:"):
                try:
                    new_prefix = normalize_prefix(data.split(":", 2)[2])
                except ValueError as exc:
                    await query.answer(str(exc), show_alert=True)
                    return
                await self._apply_prefix(new_prefix)
                await query.answer(f"Префикс: {new_prefix}")
                text, kb = await self._prefix_card()
            elif data.startswith("info:"):
                parts = data.split(":")
                name = parts[1] if len(parts) > 1 else ""
                page = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
                action = parts[3] if len(parts) > 3 else ""
                if not NAME_RE.match(name):
                    await query.answer("Недопустимое имя модуля", show_alert=True)
                    return
                if action == "toggle":
                    if name == "system":
                        await query.answer("Системный модуль защищён", show_alert=True)
                        return
                    state = await self.loader.toggle(name)
                    await self._push_web_state()
                    await query.answer(f"{name}: {'включён' if state else 'выключен'}")
                text, kb = await self._module_card(name, page)
            elif data.startswith("toggle:"):
                # Совместимость со старыми панелями, где тумблер был в списке.
                parts = data.split(":")
                name = parts[1] if len(parts) > 1 else ""
                page = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
                if not NAME_RE.match(name):
                    await query.answer("Недопустимое имя модуля", show_alert=True)
                    return
                if name == "system":
                    await query.answer("Системный модуль защищён", show_alert=True)
                    return
                state = await self.loader.toggle(name)
                await self._push_web_state()
                await query.answer(f"{name}: {'включён' if state else 'выключен'}")
                text, kb = await self._modules_card(page)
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

    async def _edit_query_message(
        self, query: CallbackQuery, text: str, kb: InlineKeyboardMarkup
    ) -> None:
        try:
            if query.inline_message_id:
                await self.client.edit_inline_text(
                    query.inline_message_id, text=text, parse_mode=HTML, reply_markup=kb)
            elif query.message is not None:
                await query.message.edit_text(text, parse_mode=HTML, reply_markup=kb)
        except Exception as exc:  # noqa: BLE001 — MESSAGE_NOT_MODIFIED и т.п.
            log_event("DEBUG", f"edit inline: {exc}", source="inline")

    # ---------- префикс ----------
    def _prune_prefix_wait(self) -> None:
        now = time.time()
        for uid, started in list(self._prefix_wait.items()):
            if now - started > PREFIX_WAIT_TTL:
                self._prefix_wait.pop(uid, None)

    async def _on_prefix_text(self, client: Client, message: Message) -> None:
        sender = message.from_user
        if not self._is_owner(sender):
            return
        started = self._prefix_wait.pop(self.owner_id, None)
        if started is None or time.time() - started > PREFIX_WAIT_TTL:
            return

        try:
            value = normalize_prefix(message.text or "")
        except ValueError as exc:
            with contextlib.suppress(Exception):
                await client.send_message(
                    message.chat.id, str(exc),
                    reply_parameters=ReplyParameters(message_id=message.id),
                )
            message.stop_propagation()
            return

        await self._apply_prefix(value)
        text, kb = await self._prefix_card()
        with contextlib.suppress(Exception):
            await client.send_message(
                message.chat.id, text, parse_mode=HTML, reply_markup=kb,
                reply_parameters=ReplyParameters(message_id=message.id),
            )
        message.stop_propagation()

    async def _apply_prefix(self, value: str) -> None:
        value = normalize_prefix(value)
        await self.db.set_setting("prefix", value)   # кэш префикса обновится сам
        broker.publish({"type": "prefix", "prefix": value})
        log_event("INFO", f"Префикс изменён: {value}", source="inline")
        await self._push_web_state()

    async def _push_web_state(self) -> None:
        if self.dashboard is not None:
            with contextlib.suppress(Exception):
                await self.dashboard._broadcast_state()