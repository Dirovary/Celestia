"""Горячий загрузчик модулей Celestia.

AST → изолированный import → setup(api); падение = полный откат хендлеров.
Добавлено: forget(name) — снятие модуля из реестра после удаления файла (.delmod).
"""

from __future__ import annotations

import ast
import asyncio
import importlib.util
import shlex
import sys
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType
from typing import Any, Callable, Coroutine

from pyrogram import Client, filters
from pyrogram.handlers import Handler
from pyrogram.types import Message

from core.config import Config
from core.database import Database
from core.logs import broker, log_event
from core import ui

BUILTIN_GROUP_BASE = 101
CUSTOM_GROUP_BASE = 1001


class ModuleLoadError(Exception):
    def __init__(self, stage: str, detail: str) -> None:
        super().__init__(f"[{stage}] {detail}")
        self.stage = stage
        self.detail = detail


@dataclass
class CommandInfo:
    name: str
    help_text: str


@dataclass
class ModuleRecord:
    name: str
    kind: str
    path: Path
    module: ModuleType | None = None
    teardown: Callable[[], Coroutine[Any, Any, None]] | None = None
    handlers: list[tuple[Handler, int]] = field(default_factory=list)
    commands: dict[str, str] = field(default_factory=dict)
    group_base: int = 0
    protected: bool = False
    loaded: bool = False


class ModuleAPI:
    """Публичный контракт модуля. Ничего лишнего."""

    def __init__(self, loader: "ModuleLoader", record: ModuleRecord) -> None:
        self._loader = loader
        self._record = record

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
    def name(self) -> str:
        return self._record.name

    async def prefix(self) -> str:
        return await self.db.get_prefix()

    def add_handler(self, handler: Handler, group: int | None = None) -> None:
        grp = group if group is not None else self._loader.next_group(self._record)
        self._loader.client.add_handler(handler, grp)
        self._record.handlers.append((handler, grp))

    def on_command(
        self,
        cmd: str | list[str],
        help_text: str = "",
        outgoing_only: bool = True,
    ) -> Callable:
        names = [cmd] if isinstance(cmd, str) else list(cmd)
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
                if head not in {n.lower() for n in names}:
                    return False
                message.command = parts
                return True

            flt = filters.create(dynamic_filter, name=f"CelestiaCmd_{record.name}")
            if outgoing_only:
                flt = flt & filters.me

            async def guarded(client: Client, message: Message) -> None:
                try:
                    await fn(client, message)
                except Exception as exc:  # noqa: BLE001
                    log_event("ERROR", f"{record.name}: {exc}", source=record.name)
                    log_event("DEBUG", traceback.format_exc(), source=record.name)
                    with __import__("contextlib").suppress(Exception):
                        await ui.respond(
                            message,
                            ui.error("Ошибка модуля", ui.esc(f"{record.name}: {exc}")),
                        )

            from pyrogram.handlers import MessageHandler

            loader._register(record, MessageHandler(guarded, flt))
            return fn

        return decorator


class ModuleLoader:
    def __init__(self, client: Client, db: Database, config: Config) -> None:
        self.client = client
        self.db = db
        self.config = config
        self.records: dict[str, ModuleRecord] = {}
        self._group_counters: dict[str, int] = {}
        self._lock = asyncio.Lock()

    # ---------- группы ----------

    def next_group(self, record: ModuleRecord) -> int:
        base = record.group_base or (
            BUILTIN_GROUP_BASE if record.kind == "builtin" else CUSTOM_GROUP_BASE
        )
        record.group_base = base
        idx = self._group_counters.get(record.name, 0)
        self._group_counters[record.name] = idx + 1
        return base + idx

    def _register(self, record: ModuleRecord, handler: Handler) -> None:
        grp = self.next_group(record)
        self.client.add_handler(handler, grp)
        record.handlers.append((handler, grp))

    # ---------- обнаружение ----------

    def discover(self) -> list[tuple[str, Path]]:
        found: list[tuple[str, Path]] = []
        for kind, directory in (("builtin", self.config.BUILTIN_DIR),
                                ("custom", self.config.CUSTOM_DIR)):
            if not directory.exists():
                continue
            for path in sorted(directory.glob("*.py")):
                if path.stem.startswith("_"):
                    continue
                found.append((kind, path))
        return found

    def find_path(self, name: str) -> tuple[str, Path] | None:
        for kind, path in self.discover():
            if path.stem == name:
                return kind, path
        return None

    # ---------- загрузка ----------

    async def load_all(self) -> list[ModuleRecord]:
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

    async def load_file(self, path: Path, kind: str | None = None) -> ModuleRecord:
        async with self._lock:
            return await self._load_file_locked(path, kind)

    async def _load_file_locked(self, path: Path, kind: str | None) -> ModuleRecord:
        path = Path(path)
        if not path.exists():
            raise ModuleLoadError("lookup", f"файл не найден: {path}")

        kind = kind or ("builtin" if path.parent == self.config.BUILTIN_DIR else "custom")
        source = path.read_text(encoding="utf-8")

        try:
            tree = ast.parse(source, filename=str(path))
        except SyntaxError as exc:
            raise ModuleLoadError("syntax", f"{exc.msg} (строка {exc.lineno})") from exc

        declared: str | None = None
        for node in tree.body:
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id == "__module_name__":
                        if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                            declared = node.value.value
        name = declared or path.stem

        if name in self.records and self.records[name].loaded:
            await self._unload_locked(name, keep_state=True)

        mod_name = f"celestia_mod_{kind}_{path.stem}"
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

        record = ModuleRecord(
            name=name,
            kind=kind,
            path=path,
            module=module,
            teardown=teardown,
            protected=(name == "system"),
        )
        self.records[name] = record
        api = ModuleAPI(self, record)

        try:
            await setup(api)
        except Exception as exc:  # noqa: BLE001
            await self._rollback(record)
            self.records.pop(name, None)
            sys.modules.pop(mod_name, None)
            raise ModuleLoadError("setup", f"{type(exc).__name__}: {exc}") from exc

        record.loaded = True
        await self.db.set_module_enabled(name, True)
        log_event("INFO", f"Модуль загружен: {name} ({kind})", source="loader")
        return record

    async def _rollback(self, record: ModuleRecord) -> None:
        for handler, group in record.handlers:
            with __import__("contextlib").suppress(Exception):
                self.client.remove_handler(handler, group)
        record.handlers.clear()
        if record.teardown is not None:
            with __import__("contextlib").suppress(Exception):
                await record.teardown()

    # ---------- выгрузка ----------

    async def unload(self, name: str, keep_state: bool = False) -> bool:
        async with self._lock:
            return await self._unload_locked(name, keep_state=keep_state)

    async def _unload_locked(self, name: str, keep_state: bool) -> bool:
        record = self.records.get(name)
        if record is None:
            return False
        await self._rollback(record)
        record.loaded = False
        sys.modules.pop(f"celestia_mod_{record.kind}_{record.path.stem}", None)
        if not keep_state:
            await self.db.set_module_enabled(name, False)
        log_event("INFO", f"Модуль выгружен: {name}", source="loader")
        return True

    async def forget(self, name: str) -> None:
        """Снимает модуль с учёта полностью (после удаления файла)."""
        async with self._lock:
            record = self.records.pop(name, None)
            if record is not None:
                await self._rollback(record)
                sys.modules.pop(f"celestia_mod_{record.kind}_{record.path.stem}", None)
            self._group_counters.pop(name, None)

    async def reload(self, name: str) -> ModuleRecord:
        found = self.find_path(name)
        if found is None:
            record = self.records.get(name)
            if record is None:
                raise ModuleLoadError("lookup", f"модуль не найден: {name}")
            kind, path = record.kind, record.path
        else:
            kind, path = found
        enabled = await self.db.is_module_enabled(name)
        async with self._lock:
            await self._unload_locked(name, keep_state=True)
            rec = await self._load_file_locked(path, kind)
        await self.db.set_module_enabled(name, enabled)
        if not enabled:
            async with self._lock:
                await self._unload_locked(name, keep_state=True)
        await self.push_state()
        return rec

    async def unload_all(self) -> None:
        for name in list(self.records):
            with __import__("contextlib").suppress(Exception):
                await self.unload(name, keep_state=True)

    async def toggle(self, name: str) -> bool:
        record = self.records.get(name)
        if record is not None and record.loaded:
            await self.unload(name)
            await self.push_state()
            return False
        found = self.find_path(name)
        if found is None:
            raise ModuleLoadError("lookup", f"модуль не найден: {name}")
        kind, path = found
        await self.load_file(path, kind=kind)
        await self.db.set_module_enabled(name, True)
        await self.push_state()
        return True

    # ---------- состояние ----------

    def snapshot(self) -> list[dict[str, Any]]:
        seen: dict[str, dict[str, Any]] = {}
        for kind, path in self.discover():
            name = path.stem
            rec = self.records.get(name)
            seen[name] = {
                "name": name,
                "kind": kind,
                "loaded": bool(rec and rec.loaded),
                "enabled": bool(rec and rec.loaded),
                "protected": name == "system",
                "commands": [
                    {"name": c, "help": h} for c, h in (rec.commands.items() if rec else [])
                ],
            }
        for name, rec in self.records.items():
            if name not in seen:
                seen[name] = {
                    "name": name,
                    "kind": rec.kind,
                    "loaded": rec.loaded,
                    "enabled": rec.loaded,
                    "protected": rec.protected,
                    "commands": [{"name": c, "help": h} for c, h in rec.commands.items()],
                }
        return sorted(seen.values(), key=lambda m: (m["kind"] != "builtin", m["name"]))

    async def push_state(self) -> None:
        broker.publish({"type": "state", "modules": self.snapshot(), "ts": time.time()})