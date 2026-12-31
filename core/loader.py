"""Горячий загрузчик модулей Celestia.

Гарантии загрузки:
• атомарная замена: новый модуль импортируется и проходит setup() ДО выгрузки
  старого; при любой ошибке прежняя версия остаётся работать;
• хендлеры и хуки во время setup() только накапливаются и публикуются
  после успешного setup;
• имя модуля обязано совпадать с именем файла;
• каждому модулю выдаётся собственный блок групп Pyrogram;
• повторный вход в загрузчик из setup()/teardown() даёт понятную ошибку.

Настройки модулей (.env_modules):
• снимок строится ДО setup() — модуль может читать настройки сразу;
• .reload перечитывает файл свежим: правка значений не требует рестарта ядра;
• заготовки дописываются в файл ТОЛЬКО при установке через .dlmod,
  после успешной загрузки, и только дописыванием в конец;
• .env ядра модулям не виден; прокси по-прежнему требует полного рестарта.
"""
from __future__ import annotations

import ast
import asyncio
import contextlib
import importlib.util
import io
import re
import shlex
import sys
import time
import tokenize
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType
from typing import Any, Awaitable, Callable, Coroutine

from pyrogram import Client, filters
from pyrogram.handlers import Handler, MessageHandler
from pyrogram.types import CallbackQuery, InlineKeyboardMarkup, Message

from core import ui
from core.config import (
    CORE_SETTING_KEYS,
    ENV_KEY_RE,
    MAX_DECLARED_SETTINGS,
    SHARED_PREFIX,
    Config,
    ModuleConfig,
    ModuleSettings,
    SettingDeclaration,
    build_module_settings,
    norm_key,
    read_module_env_file,
)
from core.database import Database
from core.logs import broker, log_event
from core.net import ModuleHTTP

BUILTIN_GROUP_BASE = 101
CUSTOM_GROUP_BASE = 1001
GROUP_BLOCK = 64                      # столько групп резервируется под модуль
DISCOVERY_TTL = 5.0                   # секунд между сканированиями каталогов

NAME_RE = re.compile(r"^[A-Za-z_]\w{0,63}$")
HOOK_RE = re.compile(r"^[a-z][a-z0-9_]{0,15}$")
PROTECTED_NAMES = frozenset({"system"})

# Пространства имён, занятые самой панелью помощника.
RESERVED_HOOK_PREFIXES = frozenset({
    "menu", "mods", "logs", "pref", "toggle", "info", "core", "system", "help",
})

# Ключи шапки-комментариев → поля ModuleRecord.
META_KEYS = {
    "название": "title", "name": "title", "title": "title",
    "автор": "author", "author": "author",
    "версия": "version", "version": "version",
    "описание": "description", "description": "description",
    "команды": "declared_commands", "commands": "declared_commands",
    "теги": "tags", "tags": "tags",
}

META_LIMITS = {"title": 128, "author": 128, "version": 32, "description": 512}
MAX_TAGS = 12
TAG_MAX_LEN = 24
MAX_DECLARED_COMMANDS = 32

_HEADER_SKIP = frozenset({
    tokenize.ENCODING, tokenize.NL, tokenize.NEWLINE,
    tokenize.INDENT, tokenize.DEDENT, tokenize.STRING, tokenize.ENDMARKER,
})

InlineHookResult = tuple[str, str, str, InlineKeyboardMarkup | None]
InlineHook = Callable[[str], Awaitable[InlineHookResult | None]]
CallbackHook = Callable[[Client, CallbackQuery], Awaitable[None]]


class ModuleLoadError(Exception):
    def __init__(self, stage: str, detail: str) -> None:
        super().__init__(f"[{stage}] {detail}")
        self.stage = stage
        self.detail = detail


# --------------------------------------------------------------------------
# Шапка модуля
# --------------------------------------------------------------------------
def _split_list(raw: str, max_items: int = 32, max_len: int = 64) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for part in re.split(r"[,;\s]+", (raw or "").strip()):
        part = part.strip().strip("`\"'")[:max_len]
        if part and part not in seen:
            seen.add(part)
            out.append(part)
            if len(out) >= max_items:
                break
    return out


def _read_header(source: str) -> dict[str, str]:
    """Читает шапку-комментарии до первого настоящего кода."""
    meta: dict[str, str] = {}
    try:
        for tok in tokenize.generate_tokens(io.StringIO(source).readline):
            if tok.type == tokenize.COMMENT:
                key, sep, value = tok.string.lstrip("#").strip().partition(":")
                if not sep:
                    continue
                field_name = META_KEYS.get(key.strip().lower())
                if field_name and field_name not in meta:
                    meta[field_name] = value.strip()
            elif tok.type in _HEADER_SKIP:
                continue
            else:
                break
    except (tokenize.TokenError, IndentationError, SyntaxError):
        pass
    return meta


def _meta_text(header: dict[str, str], key: str) -> str:
    value = " ".join((header.get(key) or "").split())
    return value[: META_LIMITS.get(key, 128)]


@dataclass
class CommandInfo:
    name: str
    help_text: str


@dataclass
class ModuleRecord:
    name: str
    kind: str
    path: Path
    mod_name: str = ""
    module: ModuleType | None = None
    teardown: Callable[[], Coroutine[Any, Any, None]] | None = None
    handlers: list[tuple[Handler, int]] = field(default_factory=list)
    commands: dict[str, str] = field(default_factory=dict)
    # --- метаданные из шапки ---
    title: str = ""
    author: str = ""
    version: str = ""
    description: str = ""
    tags: list[str] = field(default_factory=list)
    declared_commands: list[str] = field(default_factory=list)
    # --- настройки (.env_modules) ---
    settings: ModuleSettings | None = None
    settings_declarations: dict[str, SettingDeclaration] = field(default_factory=dict)
    # --- хуки и сеть ---
    inline_hooks: dict[str, InlineHook] = field(default_factory=dict)
    callback_hooks: dict[str, CallbackHook] = field(default_factory=dict)
    http: ModuleHTTP | None = None
    group_base: int = 0
    group_idx: int = 0
    protected: bool = False
    loaded: bool = False
    live: bool = False


class ModuleAPI:
    """Публичный контракт модуля."""

    def __init__(self, loader: "ModuleLoader", record: ModuleRecord) -> None:
        self._loader = loader
        self._record = record
        self._module_config: ModuleConfig | None = None

    @property
    def client(self) -> Client:
        return self._loader.client

    @property
    def db(self) -> Database:
        return self._loader.db

    @property
    def ui(self) -> Any:
        return ui

    @property
    def config(self) -> ModuleConfig:
        """Пути и адрес Dashboard. Секретов ядра здесь нет — см. api.env()."""
        if self._module_config is None:
            self._module_config = self._loader.config.module_view()
        return self._module_config

    @property
    def http(self) -> ModuleHTTP:
        """HTTP-клиент с прокси из PROXY_URL. Сессию закрывает загрузчик."""
        if self._record.http is None:
            self._record.http = ModuleHTTP(
                self._record.name, getattr(self._loader.config, "PROXY", None)
            )
        return self._record.http

    @property
    def proxy_enabled(self) -> bool:
        return bool(getattr(self._loader.config, "PROXY", None))

    @property
    def loader(self) -> "ModuleLoader":
        return self._loader

    @property
    def helper(self) -> Any:
        return getattr(self._loader.client, "celestia_helper", None)

    @property
    def name(self) -> str:
        return self._record.name

    @property
    def meta(self) -> dict[str, Any]:
        r = self._record
        return {
            "name": r.name,
            "title": r.title or r.name,
            "author": r.author,
            "version": r.version,
            "description": r.description,
            "tags": list(r.tags),
            "commands": list(r.commands),
            "kind": r.kind,
        }

    @property
    def settings(self) -> ModuleSettings:
        """Снимок настроек модуля на момент загрузки (.env_modules)."""
        if self._record.settings is None:
            raise ModuleLoadError("contract", "снимок настроек не создан")
        return self._record.settings

    # ---------- настройки ----------
    def env(self, key: str, default: str | None = None) -> str | None:
        """Читает настройку из снимка модуля (.env_modules + окружение).

        Модуль weather: api.env("API_KEY") ищет
        WEATHER_API_KEY → SHARED_API_KEY → default.
        Файл .env ядра НЕ читается.
        """
        if self._record.settings is None:
            return default
        return self._record.settings.get(key, default)

    def env_declare(
        self,
        key: str,
        *,
        required: bool = False,
        default: str | None = None,
        help: str = "",
    ) -> str | None:
        """Объявляет настройку модуля и возвращает её значение.

        При установке через .dlmod ядро допишет пустую заготовку в
        .env_modules после успешной загрузки. Пользователю останется
        вписать значение и сделать .reload <имя>.

        Модуль ОБЯЗАН сам показать понятную ошибку, если значение не задано:
        интерфейс ядра не подсказывает незаполненные настройки.
        """
        if self._record.settings is None:
            return default

        norm = norm_key(key)
        if not norm or not ENV_KEY_RE.match(norm):
            raise ModuleLoadError(
                "contract",
                f"недопустимое имя настройки: {key!r} "
                f"(нужны латинские буквы, цифры и _, первый символ — буква)",
            )
        if norm in CORE_SETTING_KEYS:
            raise ModuleLoadError("contract", f"настройка {key!r} принадлежит ядру")
        if norm.startswith(SHARED_PREFIX):
            raise ModuleLoadError("contract", f"префикс SHARED_ зарезервирован: {key!r}")

        full_key = self._record.settings.prefix + norm

        if full_key in self._record.settings_declarations:
            # Повторное объявление того же ключа — не ошибка, берём первое.
            return self._record.settings.get(norm, default)

        if len(self._record.settings_declarations) >= MAX_DECLARED_SETTINGS:
            raise ModuleLoadError(
                "contract",
                f"слишком много объявлений настроек (лимит {MAX_DECLARED_SETTINGS})",
            )

        self._record.settings_declarations[full_key] = SettingDeclaration(
            key=norm,
            full_key=full_key,
            required=required,
            default=default,
            help=str(help or "").strip(),
        )
        return self._record.settings.get(norm, default)

    async def prefix(self) -> str:
        return await self.db.get_prefix()

    def log(self, level: str, message: str) -> None:
        log_event(level, message, source=self._record.name)

    def add_handler(self, handler: Handler, group: int | None = None) -> None:
        self._loader._register(self._record, handler, group)

    # ---------- команды ----------
    def on_command(
        self,
        cmd: str | list[str],
        help_text: str = "",
        outgoing_only: bool = True,
    ) -> Callable:
        names = [cmd] if isinstance(cmd, str) else list(cmd)
        lowered = {n.lower() for n in names}
        record = self._record
        loader = self._loader

        for n in names:
            record.commands[n] = help_text

        def decorator(fn: Callable[..., Coroutine[Any, Any, None]]) -> Callable:
            async def dynamic_filter(flt: Any, client: Client, message: Message) -> bool:
                text = message.text or message.caption
                if not text:
                    return False
                prefix = await loader.db.get_prefix()
                if not text.startswith(prefix):
                    return False
                body = text[len(prefix):]
                if not body or body[0].isspace():
                    return False
                try:
                    parts = shlex.split(body)
                except ValueError:
                    parts = body.split()
                if not parts:
                    return False
                head = parts[0].split("@", 1)[0].lower()
                if head not in lowered:
                    return False
                message.command = parts
                return True

            flt = filters.create(dynamic_filter, name=f"CelestiaCmd_{record.name}")
            if outgoing_only:
                flt = filters.me & flt

            async def guarded(client: Client, message: Message) -> None:
                try:
                    await fn(client, message)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    log_event("ERROR", f"{record.name}: {exc}", source=record.name)
                    log_event("DEBUG", traceback.format_exc(), source=record.name)
                    with contextlib.suppress(Exception):
                        await ui.respond(
                            message,
                            ui.error("Ошибка модуля", ui.esc(f"{record.name}: {exc}")),
                        )

            loader._register(record, MessageHandler(guarded, flt))
            return fn

        return decorator

    # ---------- inline-хуки ----------
    def on_inline(self, prefix: str, handler: InlineHook | None = None) -> Any:
        key = self._loader._check_hook("inline", prefix, self._record)
        record = self._record

        def register(fn: InlineHook) -> InlineHook:
            if not asyncio.iscoroutinefunction(fn):
                raise ModuleLoadError("contract", f"inline-хук {key!r} должен быть async")
            record.inline_hooks[key] = fn
            return fn

        if handler is not None:
            return register(handler)

        def decorator(fn: InlineHook) -> InlineHook:
            return register(fn)
        return decorator

    def on_callback(self, prefix: str, handler: CallbackHook | None = None) -> Any:
        key = self._loader._check_hook("callback", prefix, self._record)
        record = self._record

        def register(fn: CallbackHook) -> CallbackHook:
            if not asyncio.iscoroutinefunction(fn):
                raise ModuleLoadError("contract", f"callback-хук {key!r} должен быть async")
            record.callback_hooks[key] = fn
            return fn

        if handler is not None:
            return register(handler)

        def decorator(fn: CallbackHook) -> CallbackHook:
            return register(fn)
        return decorator


class ModuleLoader:
    def __init__(self, client: Client, db: Database, config: Config) -> None:
        self.client = client
        self.db = db
        self.config = config
        self.records: dict[str, ModuleRecord] = {}

        self.inline_hooks: dict[str, InlineHook] = {}
        self.callback_hooks: dict[str, CallbackHook] = {}
        self._hook_owners: dict[tuple[str, str], str] = {}

        self._lock = asyncio.Lock()
        self._lock_owner: asyncio.Task | None = None
        self._seq = 0
        self._block_cursor: dict[str, int] = {
            "builtin": BUILTIN_GROUP_BASE,
            "custom": CUSTOM_GROUP_BASE,
        }
        self._discover_cache: list[tuple[str, Path]] | None = None
        self._discover_ts: float = 0.0
        self._snapshot_cache: list[dict[str, Any]] | None = None

    # ---------- кэши ----------
    def invalidate_caches(self) -> None:
        self._discover_cache = None
        self._discover_ts = 0.0
        self._snapshot_cache = None

    # ---------- защита от повторного входа ----------
    def _guard_reentry(self, op: str) -> None:
        if self._lock.locked() and self._lock_owner is asyncio.current_task():
            raise ModuleLoadError(
                "contract",
                f"{op}() вызван из setup()/teardown() того же модуля — это привело бы "
                f"к взаимной блокировке загрузчика. Вынеси вызов в фоновую задачу.",
            )

    @contextlib.asynccontextmanager
    async def _critical(self, op: str):
        self._guard_reentry(op)
        async with self._lock:
            self._lock_owner = asyncio.current_task()
            try:
                yield
            finally:
                self._lock_owner = None

    # ---------- группы ----------
    def _alloc_block(self, kind: str) -> int:
        base = self._block_cursor.get(
            kind, BUILTIN_GROUP_BASE if kind == "builtin" else CUSTOM_GROUP_BASE)
        self._block_cursor[kind] = base + GROUP_BLOCK
        return base

    def next_group(self, record: ModuleRecord) -> int:
        if record.group_base == 0 or record.group_idx >= GROUP_BLOCK:
            record.group_base = self._alloc_block(record.kind)
            record.group_idx = 0
        group = record.group_base + record.group_idx
        record.group_idx += 1
        return group

    def _register(self, record: ModuleRecord, handler: Handler, group: int | None = None) -> None:
        grp = group if group is not None else self.next_group(record)
        record.handlers.append((handler, grp))
        if record.live:
            self.client.add_handler(handler, grp)

    # ---------- хуки ----------
    def _check_hook(self, kind: str, prefix: str, record: ModuleRecord) -> str:
        key = (prefix or "").strip().lower()
        if not HOOK_RE.match(key):
            raise ModuleLoadError(
                "contract",
                f"{kind}-префикс {prefix!r}: нужны 1–16 символов a-z, 0-9, _ "
                f"и первый символ — буква",
            )
        if key in RESERVED_HOOK_PREFIXES:
            raise ModuleLoadError("contract", f"{kind}-префикс {key!r} зарезервирован ядром")
        owner = self._hook_owners.get((kind, key))
        if owner is not None and owner != record.name:
            raise ModuleLoadError(
                "contract", f"{kind}-префикс {key!r} уже занят модулем {owner}")
        own = record.inline_hooks if kind == "inline" else record.callback_hooks
        if key in own:
            raise ModuleLoadError(
                "contract", f"повторная регистрация {kind}-префикса {key!r}")
        return key

    def _publish_hooks(self, record: ModuleRecord) -> None:
        for key, fn in record.inline_hooks.items():
            self.inline_hooks[key] = fn
            self._hook_owners[("inline", key)] = record.name
        for key, fn in record.callback_hooks.items():
            self.callback_hooks[key] = fn
            self._hook_owners[("callback", key)] = record.name

    def _withdraw_hooks(self, record: ModuleRecord) -> None:
        for kind, keys in (("inline", record.inline_hooks), ("callback", record.callback_hooks)):
            registry = self.inline_hooks if kind == "inline" else self.callback_hooks
            for key in keys:
                if self._hook_owners.get((kind, key)) == record.name:
                    registry.pop(key, None)
                    self._hook_owners.pop((kind, key), None)

    # ---------- ресурсы модуля ----------
    async def _close_http(self, record: ModuleRecord) -> None:
        http = record.http
        record.http = None
        if http is None:
            return
        try:
            await http.aclose()
        except Exception as exc:  # noqa: BLE001
            log_event("WARNING", f"{record.name}: закрытие HTTP: {exc}", source="loader")

    # ---------- настройки: запись заготовок ----------
    def _write_settings_template(self, record: ModuleRecord) -> None:
        """Дописывает отсутствующие ключи в .env_modules.

        Только при установке через .dlmod, после успешной загрузки.
        Дописывание в конец: существующие строки, комментарии и разделы
        не трогаем. Ошибка записи не отменяет установку.
        """
        if not record.settings_declarations:
            return

        path = self.config.MODULES_ENV_PATH
        try:
            existing_keys = set(read_module_env_file(path).keys())
        except Exception:  # noqa: BLE001
            existing_keys = set()

        lines: list[str] = []
        added = 0
        for decl in record.settings_declarations.values():
            if decl.full_key in existing_keys:
                continue
            if decl.help:
                lines.append(f"# {decl.help}")
            value = decl.default if decl.default is not None else ""
            lines.append(f"{decl.full_key}={value}")
            lines.append("")
            added += 1

        if not lines:
            return

        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a", encoding="utf-8") as f:
                f.write("\n".join(lines))
                if lines[-1] != "":
                    f.write("\n")
            log_event("INFO",
                      f"Настройки {record.name}: дописано заготовок: {added}",
                      source="loader")
        except OSError as exc:
            log_event("WARNING",
                      f"Настройки {record.name}: не удалось записать .env_modules: {exc}",
                      source="loader")

    # ---------- обнаружение ----------
    def discover(self) -> list[tuple[str, Path]]:
        now = time.monotonic()
        if self._discover_cache is not None and now - self._discover_ts < DISCOVERY_TTL:
            return list(self._discover_cache)

        found: list[tuple[str, Path]] = []
        for kind, directory in (("builtin", self.config.BUILTIN_DIR),
                                ("custom", self.config.CUSTOM_DIR)):
            try:
                if not directory.is_dir():
                    continue
                paths = sorted(directory.glob("*.py"))
            except OSError as exc:
                log_event("WARNING", f"Каталог {directory} недоступен: {exc}", source="loader")
                continue
            for path in paths:
                if path.stem.startswith("_"):
                    continue
                found.append((kind, path))

        self._discover_cache = found
        self._discover_ts = now
        return list(found)

    def find_path(self, name: str) -> tuple[str, Path] | None:
        for kind, path in self.discover():
            if path.stem == name:
                return kind, path
        return None

    # ---------- загрузка ----------
    async def load_all(self) -> list[ModuleRecord]:
        self.invalidate_caches()
        loaded: list[ModuleRecord] = []
        for kind, path in self.discover():
            name = path.stem
            if not await self.db.is_module_enabled(name):
                continue
            try:
                rec = await self.load_file(path, kind=kind)
                loaded.append(rec)
            except ModuleLoadError as exc:
                log_event("ERROR", f"Модуль {name}: {exc}", source="loader")
        await self.push_state()
        return loaded

    async def load_file(
        self, path: Path, kind: str | None = None, *, install: bool = False,
    ) -> ModuleRecord:
        async with self._critical("load_file"):
            return await self._load_file_locked(path, kind, install=install)

    async def _load_file_locked(
        self, path: Path, kind: str | None, *, install: bool = False,
    ) -> ModuleRecord:
        path = Path(path)
        if not path.is_file():
            raise ModuleLoadError("lookup", f"файл не найден: {path}")
        kind = kind or ("builtin" if path.parent == self.config.BUILTIN_DIR else "custom")

        try:
            source = path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError) as exc:
            raise ModuleLoadError("read", f"{type(exc).__name__}: {exc}") from exc

        try:
            tree = ast.parse(source, filename=str(path))
        except SyntaxError as exc:
            raise ModuleLoadError("syntax", f"{exc.msg} (строка {exc.lineno})") from exc

        header = _read_header(source)

        declared: str | None = None
        for node in tree.body:
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id == "__module_name__":
                        if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                            declared = node.value.value

        name = declared or path.stem
        if not NAME_RE.match(name):
            raise ModuleLoadError("contract", f"недопустимое имя модуля: {name!r}")
        if declared is not None and declared != path.stem:
            raise ModuleLoadError(
                "contract",
                f"__module_name__={declared!r} не совпадает с именем файла {path.stem!r}. "
                f"Переименуй файл или поправь __module_name__.",
            )
        if name in PROTECTED_NAMES and kind != "builtin":
            raise ModuleLoadError("contract", f"имя {name!r} зарезервировано ядром")

        existing = self.records.get(name)
        if existing is not None and existing.path != path:
            raise ModuleLoadError("name", f"имя {name!r} уже занято модулем {existing.path}")

        self._seq += 1
        mod_name = f"celestia_mod_{kind}_{path.stem}_{self._seq}"
        spec = importlib.util.spec_from_file_location(mod_name, path)
        if spec is None or spec.loader is None:
            raise ModuleLoadError("import", "не удалось создать spec")

        module = importlib.util.module_from_spec(spec)
        sys.modules[mod_name] = module
        try:
            spec.loader.exec_module(module)
        except Exception as exc:  # noqa: BLE001
            sys.modules.pop(mod_name, None)
            raise ModuleLoadError("import", f"{type(exc).__name__}: {exc}") from exc

        setup = getattr(module, "setup", None)
        if setup is None or not asyncio.iscoroutinefunction(setup):
            sys.modules.pop(mod_name, None)
            raise ModuleLoadError("contract", "нет async def setup(api)")

        teardown = getattr(module, "teardown", None)
        if teardown is not None and not asyncio.iscoroutinefunction(teardown):
            sys.modules.pop(mod_name, None)
            raise ModuleLoadError("contract", "teardown должен быть async без аргументов")

        # --- снимок настроек ДО setup(): модуль читает их сразу ---
        file_values = read_module_env_file(self.config.MODULES_ENV_PATH)
        settings = build_module_settings(self.config.env_prefix(name), file_values)

        record = ModuleRecord(
            name=name,
            kind=kind,
            path=path,
            mod_name=mod_name,
            module=module,
            teardown=teardown,
            protected=(name in PROTECTED_NAMES),
            title=_meta_text(header, "title") or name,
            author=_meta_text(header, "author"),
            version=_meta_text(header, "version"),
            description=_meta_text(header, "description"),
            tags=[t.lower() for t in _split_list(header.get("tags", ""), MAX_TAGS, TAG_MAX_LEN)],
            declared_commands=_split_list(
                header.get("declared_commands", ""), MAX_DECLARED_COMMANDS, 64),
            settings=settings,
        )
        api = ModuleAPI(self, record)
        try:
            await setup(api)
        except asyncio.CancelledError:
            await self._rollback(record)
            sys.modules.pop(mod_name, None)
            raise
        except ModuleLoadError:
            await self._rollback(record)
            sys.modules.pop(mod_name, None)
            raise
        except Exception as exc:  # noqa: BLE001
            await self._rollback(record)
            sys.modules.pop(mod_name, None)
            raise ModuleLoadError("setup", f"{type(exc).__name__}: {exc}") from exc

        # --- точка невозврата: старый модуль трогаем только после успеха ---
        if existing is not None:
            await self._unload_locked(name, keep_state=True)

        self.records[name] = record
        for handler, group in record.handlers:
            self.client.add_handler(handler, group)
        self._publish_hooks(record)
        record.live = True
        record.loaded = True

        await self.db.set_module_enabled(name, True)
        self.invalidate_caches()
        self._warn_command_conflicts(record)
        self._warn_header_mismatch(record)

        # Заготовки настроек — только при установке, после успешной загрузки.
        if install:
            self._write_settings_template(record)

        version_part = f" v{record.version}" if record.version else ""
        log_event("INFO", f"Модуль загружен: {name}{version_part} ({kind})", source="loader")
        return record

    def _warn_command_conflicts(self, record: ModuleRecord) -> None:
        for cmd in record.commands:
            for other in self.records.values():
                if other is record or not other.loaded:
                    continue
                if cmd in other.commands:
                    log_event(
                        "WARNING",
                        f"Команда '{cmd}' есть и в {other.name}, и в {record.name}: "
                        f"сработает модуль с меньшей группой ({other.name}).",
                        source="loader",
                    )

    def _warn_header_mismatch(self, record: ModuleRecord) -> None:
        if not record.declared_commands:
            return
        registered = {c.lower() for c in record.commands}
        declared = {c.lower().lstrip(".") for c in record.declared_commands}
        missing = sorted(declared - registered)
        extra = sorted(registered - declared)
        if missing:
            log_event("WARNING",
                      f"{record.name}: в шапке заявлены команды, которых нет: "
                      f"{', '.join(missing)}",
                      source="loader")
        if extra:
            log_event("INFO",
                      f"{record.name}: команды не указаны в шапке: {', '.join(extra)}",
                      source="loader")

    async def _rollback(self, record: ModuleRecord) -> None:
        if record.live:
            for handler, group in record.handlers:
                with contextlib.suppress(Exception):
                    self.client.remove_handler(handler, group)
            self._withdraw_hooks(record)
        record.handlers.clear()
        record.inline_hooks.clear()
        record.callback_hooks.clear()
        record.settings_declarations.clear()
        record.live = False
        if record.teardown is not None:
            try:
                await record.teardown()
            except asyncio.CancelledError:
                await self._close_http(record)
                raise
            except Exception as exc:  # noqa: BLE001
                log_event("WARNING", f"{record.name}: teardown: {exc}", source="loader")
                log_event("DEBUG", traceback.format_exc(), source="loader")
        await self._close_http(record)

    def _detach(self, record: ModuleRecord) -> None:
        if record.mod_name:
            sys.modules.pop(record.mod_name, None)

    # ---------- выгрузка ----------
    async def unload(self, name: str, keep_state: bool = False) -> bool:
        async with self._critical("unload"):
            return await self._unload_locked(name, keep_state=keep_state)

    async def _unload_locked(self, name: str, keep_state: bool) -> bool:
        record = self.records.get(name)
        if record is None:
            return False
        was_loaded = record.loaded
        if was_loaded:
            await self._rollback(record)
        else:
            await self._close_http(record)
        record.loaded = False
        record.live = False
        self._detach(record)
        if not keep_state:
            await self.db.set_module_enabled(name, False)
        self.invalidate_caches()
        if was_loaded:
            log_event("INFO", f"Модуль выгружен: {name}", source="loader")
        return was_loaded

    async def forget(self, name: str) -> None:
        async with self._critical("forget"):
            record = self.records.pop(name, None)
            if record is not None:
                if record.loaded:
                    await self._rollback(record)
                else:
                    await self._close_http(record)
                record.loaded = False
                record.live = False
                self._detach(record)
            self.invalidate_caches()

    async def reload(self, name: str) -> ModuleRecord:
        try:
            async with self._critical("reload"):
                self.invalidate_caches()
                record = self.records.get(name)
                found = self.find_path(name)
                if found is None:
                    if record is None:
                        raise ModuleLoadError("lookup", f"модуль не найден: {name}")
                    kind, path = record.kind, record.path
                else:
                    kind, path = found

                was_enabled = await self.db.is_module_enabled(name)
                # .reload перечитывает .env_modules свежим: правка значений
                # подхватывается без перезапуска ядра. Заготовки НЕ дописываем.
                rec = await self._load_file_locked(path, kind)
                if not was_enabled:
                    await self._unload_locked(name, keep_state=True)
                    await self.db.set_module_enabled(name, False)
            return rec
        finally:
            await self.push_state()

    async def unload_all(self) -> None:
        async with self._critical("unload_all"):
            for name in list(self.records):
                try:
                    await self._unload_locked(name, keep_state=True)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    log_event("WARNING", f"Выгрузка {name}: {exc}", source="loader")
            self.invalidate_caches()

    async def toggle(self, name: str) -> bool:
        async with self._critical("toggle"):
            record = self.records.get(name)
            if record is not None and record.loaded:
                await self._unload_locked(name, keep_state=False)
                state = False
            else:
                found = self.find_path(name)
                if found is None:
                    raise ModuleLoadError("lookup", f"модуль не найден: {name}")
                kind, path = found
                await self._load_file_locked(path, kind)
                state = True
        await self.push_state()
        return state

    # ---------- состояние ----------
    @staticmethod
    def _view(name: str, kind: str, rec: ModuleRecord | None,
              protected: bool) -> dict[str, Any]:
        return {
            "name": name,
            "kind": kind,
            "loaded": bool(rec and rec.loaded),
            "enabled": bool(rec and rec.loaded),
            "protected": protected,
            "title": (rec.title if rec else "") or name,
            "author": rec.author if rec else "",
            "version": rec.version if rec else "",
            "description": rec.description if rec else "",
            "tags": list(rec.tags) if rec else [],
            "declared_commands": list(rec.declared_commands) if rec else [],
            "commands": [
                {"name": c, "help": h} for c, h in (rec.commands.items() if rec else [])
            ],
        }

    @staticmethod
    def _copy_view(m: dict[str, Any]) -> dict[str, Any]:
        return dict(
            m,
            commands=list(m["commands"]),
            tags=list(m["tags"]),
            declared_commands=list(m["declared_commands"]),
        )

    def snapshot(self) -> list[dict[str, Any]]:
        if self._snapshot_cache is not None:
            return [self._copy_view(m) for m in self._snapshot_cache]

        seen: dict[str, dict[str, Any]] = {}
        for kind, path in self.discover():
            name = path.stem
            rec = self.records.get(name)
            seen[name] = self._view(name, kind, rec, name in PROTECTED_NAMES)
        for name, rec in self.records.items():
            if name not in seen:
                seen[name] = self._view(name, rec.kind, rec, rec.protected)

        result = sorted(seen.values(), key=lambda m: (m["kind"] != "builtin", m["name"]))
        self._snapshot_cache = result
        return [self._copy_view(m) for m in result]

    async def push_state(self) -> None:
        self.invalidate_caches()
        broker.publish({"type": "state", "modules": self.snapshot(), "ts": time.time()})