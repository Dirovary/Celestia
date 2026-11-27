"""Системные команды Celestia.

.ping .dlmod .reload .unload .delmod .modules .prefix .stop
Все текстовые ответы редактируют исходное сообщение команды.
Модуль защищён от выгрузки и удаления.
"""

from __future__ import annotations

import random
import re
import time
from pathlib import Path

from pyrogram import Client, raw
from pyrogram.types import Message

from core.loader import ModuleAPI, ModuleLoadError
from core.logs import broker, log_event

__module_name__ = "system"

NAME_RE = re.compile(r"^[A-Za-z_]\w{0,63}$")
MAX_MODULE_BYTES = 512 * 1024

_api: ModuleAPI | None = None


async def setup(api: ModuleAPI) -> None:
    global _api
    _api = api

    @api.on_command("ping", "Задержка до Telegram, аптайм и память")
    async def ping(client: Client, message: Message) -> None:
        started = time.perf_counter()
        await client.invoke(raw.functions.Ping(ping_id=random.getrandbits(63)))
        ping_ms = (time.perf_counter() - started) * 1000

        runtime = getattr(client, "celestia_runtime", None)
        uptime_s = time.time() - getattr(runtime, "started_at", time.time())
        minutes, seconds = divmod(int(uptime_s), 60)
        hours, minutes = divmod(minutes, 60)

        ram_line = "н/д"
        try:
            import psutil

            proc = psutil.Process()
            ram_mb = proc.memory_info().rss / (1024 * 1024)
            ram_line = f"{ram_mb:.1f} MB"
        except Exception:  # noqa: BLE001 — экзотические окружения
            pass

        await api.ui.respond(message, api.ui.panel("Pong", {
            "Задержка": f"{ping_ms:.0f} ms",
            "Аптайм": f"{hours:02d}:{minutes:02d}:{seconds:02d}",
            "Память": ram_line,
        }, footer="Celestia core"))

    @api.on_command("dlmod", "Загрузить модуль ответом на .py файл")
    async def dlmod(client: Client, message: Message) -> None:
        ui = api.ui
        reply = message.reply_to_message
        document = getattr(reply, "document", None) if reply else None
        if document is None:
            await ui.respond(message, ui.error(
                "Нет файла", "Ответь командой на сообщение с .py файлом."))
            return

        file_name = document.file_name or "module.py"
        if not file_name.endswith(".py"):
            await ui.respond(message, ui.error("Неверный формат", "Ожидается файл .py"))
            return

        stem = Path(file_name).stem
        if not NAME_RE.match(stem):
            await ui.respond(message, ui.error(
                "Недопустимое имя", "Разрешены буквы, цифры и _ (до 64 символов)."))
            return
        if stem == "system":
            await ui.respond(message, ui.error("Имя занято", "system — системный модуль."))
            return
        if (document.file_size or 0) > MAX_MODULE_BYTES:
            await ui.respond(message, ui.error("Файл слишком большой", "Лимит 512 КБ."))
            return

        async with ui.StatusIndicator(message, "Загрузка модуля") as status:
            buffer = await client.download_media(reply, in_memory=True)
            if buffer is None:
                await status.finish(ui.error("Скачивание не удалось", "Telegram вернул пустой файл."))
                return
            data = bytes(buffer.getbuffer())
            if len(data) > MAX_MODULE_BYTES:
                await status.finish(ui.error("Файл слишком большой", "Лимит 512 КБ."))
                return

            target = api.client.celestia_loader.config.CUSTOM_DIR / f"{stem}.py"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)

            loader = client.celestia_loader
            try:
                record = await loader.load_file(target, kind="custom")
            except ModuleLoadError as exc:
                target.unlink(missing_ok=True)
                await status.finish(ui.error(
                    f"Модуль отклонён [{exc.stage}]", ui.esc(exc.detail)))
                return

            await loader.push_state()
            commands = ", ".join(record.commands) or "—"
            await status.finish(ui.success(
                f"Модуль {stem} установлен", f"Команды: {ui.esc(commands)}"))

    @api.on_command("reload", "Перезагрузить модуль: .reload <имя>")
    async def reload_module(client: Client, message: Message) -> None:
        ui = api.ui
        args = message.command[1:]
        if not args:
            await ui.respond(message, ui.error("Нет имени", "Использование: .reload <имя>"))
            return
        name = args[0]
        loader = client.celestia_loader
        async with ui.StatusIndicator(message, f"Перезагрузка {name}") as status:
            try:
                record = await loader.reload(name)
            except ModuleLoadError as exc:
                await status.finish(ui.error(f"Сбой [{exc.stage}]", ui.esc(exc.detail)))
                return
            await status.finish(ui.success(
                f"Модуль {name} перезагружен",
                f"Команды: {ui.esc(', '.join(record.commands) or '—')}"))

    @api.on_command("unload", "Выгрузить модуль: .unload <имя>")
    async def unload_module(client: Client, message: Message) -> None:
        ui = api.ui
        args = message.command[1:]
        if not args:
            await ui.respond(message, ui.error("Нет имени", "Использование: .unload <имя>"))
            return
        name = args[0]
        if name == "system":
            await ui.respond(message, ui.error("Защищено", "Системный модуль нельзя выгрузить."))
            return
        loader = client.celestia_loader
        ok = await loader.unload(name)
        await loader.push_state()
        if ok:
            await ui.respond(message, ui.success(f"Модуль {name} выключен",
                                                 "Состояние сохранено в БД."))
        else:
            await ui.respond(message, ui.error("Не найдено", f"Модуль {ui.esc(name)} не загружен."))

    @api.on_command("delmod", "Удалить custom-модуль с диска: .delmod <имя>")
    async def delmod(client: Client, message: Message) -> None:
        ui = api.ui
        args = message.command[1:]
        if not args:
            await ui.respond(message, ui.error(
                "Нет имени", "Использование: .delmod <имя_модуля>"))
            return

        name = args[0]
        loader = client.celestia_loader

        if name == "system":
            await ui.respond(message, ui.error(
                "Защищено", "Системный модуль удалить нельзя."))
            return
        if not NAME_RE.match(name):
            await ui.respond(message, ui.error(
                "Недопустимое имя", "Разрешены буквы, цифры и _ (до 64 символов)."))
            return

        builtin_path = loader.config.BUILTIN_DIR / f"{name}.py"
        record = loader.records.get(name)
        if builtin_path.exists() or (record is not None and record.kind == "builtin"):
            await ui.respond(message, ui.error(
                "Встроенный модуль защищён",
                f"{ui.esc(name)} лежит в modules/builtin/ — удаление запрещено."))
            return

        custom_path = loader.config.CUSTOM_DIR / f"{name}.py"
        if not custom_path.exists() and record is None:
            await ui.respond(message, ui.error(
                "Модуль не найден", f"{ui.esc(name)} отсутствует в modules/custom/."))
            return

        async with ui.StatusIndicator(message, f"Удаление {name}") as status:
            try:
                await loader.unload(name, keep_state=True)
            except Exception as exc:  # noqa: BLE001
                log_event("WARNING", f".delmod: выгрузка {name}: {exc}", source="system")

            await loader.forget(name)
            await api.db.delete_module_state(name)

            removed_file = False
            try:
                if custom_path.exists():
                    custom_path.unlink()
                    removed_file = True
            except OSError as exc:
                await status.finish(ui.error(
                    "Файл не удалён", ui.esc(str(exc))))
                return

            await loader.push_state()
            broker.publish({"type": "state", "modules": loader.snapshot(), "ts": time.time()})
            log_event("INFO", f"Модуль удалён: {name}", source="system")

            detail = "Выгружен, запись в БД и файл удалены." if removed_file \
                else "Выгружен, запись в БД удалена (файл отсутствовал)."
            await status.finish(ui.success(f"Модуль {name} удалён", detail))

    @api.on_command("modules", "Список модулей и их состояние")
    async def modules_list(client: Client, message: Message) -> None:
        ui = api.ui
        loader = client.celestia_loader
        snapshot = loader.snapshot()
        fields = {}
        for mod in snapshot:
            mark = "🟢" if mod["loaded"] else "🔴"
            cmds = ", ".join(c["name"] for c in mod["commands"]) or "—"
            fields[f"{mark} {mod['name']}"] = cmds
        active = sum(1 for m in snapshot if m["loaded"])
        await ui.respond(message, ui.panel(
            "Модули", fields or {"пусто": "нет модулей"},
            footer=f"активно {active} из {len(snapshot)}"))

    @api.on_command("prefix", "Показать или сменить префикс (1–3 символа)")
    async def prefix_cmd(client: Client, message: Message) -> None:
        ui = api.ui
        args = message.command[1:]
        current = await api.db.get_prefix()
        if not args:
            await ui.respond(message, ui.panel("Префикс", {
                "Текущий": current,
                "Смена": f"{current}prefix <новый>",
            }))
            return

        value = args[0]
        if not 1 <= len(value) <= 3 or any(ch.isspace() for ch in value):
            await ui.respond(message, ui.error(
                "Неверный префикс", "Допустимо 1–3 символа без пробелов."))
            return

        await api.db.set_setting("prefix", value)
        broker.publish({"type": "prefix", "prefix": value})
        helper = getattr(client, "celestia_helper", None)
        if helper is not None:
            try:
                await helper._push_web_state()
            except Exception:  # noqa: BLE001
                pass
        log_event("INFO", f"Префикс изменён: {value}", source="system")
        await ui.respond(message, ui.success("Префикс обновлён", f"Новый: {ui.esc(value)}"))

    @api.on_command("stop", "Мягко остановить Celestia из чата")
    async def stop_cmd(client: Client, message: Message) -> None:
        ui = api.ui
        runtime = getattr(client, "celestia_runtime", None)
        if runtime is None:
            await ui.respond(message, ui.error(
                "Останов недоступен", "Ядро не передало событие завершения."))
            return

        await ui.respond(message, ui.success(
            "Celestia останавливается", "Ядро гасит сервисы в обратном порядке."))
        log_event("INFO", "Получена команда .stop — инициирую штатный shutdown.", source="system")
        runtime.request_stop("команда .stop")


async def teardown() -> None:
    global _api
    _api = None