"""Конфигурация Celestia: .env + пути проекта.

Контракт для main.py:
    cfg = Config.load()      # classmethod, читает .env и переменные окружения
    cfg.ensure_dirs()        # создаёт data/, modules/builtin/, modules/custom/, web/

BOT_TOKEN опционален: пустое значение — штатный сценарий, при котором
core/bot_setup.py создаёт помощника через @BotFather и кладёт токен в БД.
Поэтому пустой BOT_TOKEN НЕ считается ошибкой конфигурации, а битый — считается.

WEB_TOKEN опционален: пусто → Dashboard сгенерирует токен сам и сохранит
в settings.web_token. Заданный вручную токен короче 16 символов — ошибка.

Всё через pathlib, без Windows-специфики: работает и в Termux.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

try:  # python-dotenv есть в requirements, но модуль остаётся рабочим и без него
    from dotenv import dotenv_values
except ImportError:  # pragma: no cover - запасной парсер ниже
    dotenv_values = None

from core.security import MIN_TOKEN_LEN

__all__ = ["Config", "ConfigError"]


class ConfigError(RuntimeError):
    """Понятная ошибка конфигурации: показывается в консоли до старта клиента."""


# Токен BotFather: <bot_id>:<секрет>. Пустая строка допустима (автосоздание).
_TOKEN_RE = re.compile(r"^\d{5,16}:[A-Za-z0-9_-]{20,}$")
_HASH_RE = re.compile(r"^[0-9a-fA-F]{32}$")

# Dashboard слушает только локаль — публичный бинд запрещён by design.
_LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

_DEFAULT_GROQ_MODEL = "llama-3.3-70b-versatile"
_DEFAULT_GEMINI_MODEL = "gemini-3.1-flash"


def _clean(value: str | None) -> str:
    """Обрезает пробелы и снимает парные кавычки из значения .env."""
    value = (value or "").strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        value = value[1:-1]
    return value.strip()


def _as_int(raw: str | None, default: int, name: str) -> int:
    raw = _clean(raw)
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        raise ConfigError(f"{name}: ожидалось целое число, получено {raw!r}") from None


def _read_env_file(path: Path) -> dict[str, str]:
    """Читает .env: сначала python-dotenv, иначе простой построчный разбор."""
    if not path.is_file():
        return {}
    if dotenv_values is not None:
        try:
            raw = dotenv_values(path, encoding="utf-8-sig")
            return {str(k): _clean(v) for k, v in raw.items() if k}
        except Exception:  # noqa: BLE001 — битый .env не должен ронять импорт
            pass

    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if key.startswith("export "):
            key = key[len("export "):].strip()
        if key:
            values[key] = _clean(value)
    return values


@dataclass(frozen=True)
class Config:
    """Неизменяемый снимок настроек на весь процесс."""

    # --- Telegram ---
    API_ID: int = 0
    API_HASH: str = ""
    BOT_TOKEN: str = ""          # пусто → авторегистрация у @BotFather
    SESSION_STRING: str = ""     # пусто → файловая сессия в DATA_DIR

    # --- AI-провайдеры (читаются модулем per-request) ---
    GROQ_API_KEY: str = ""
    GROQ_MODEL: str = _DEFAULT_GROQ_MODEL
    GEMINI_API_KEY: str = ""
    GEMINI_MODEL: str = _DEFAULT_GEMINI_MODEL

    # --- Dashboard ---
    WEB_HOST: str = "127.0.0.1"
    WEB_PORT: int = 8080
    WEB_TOKEN: str = ""          # пусто → генерация и хранение в БД

    # --- Пути ---
    BASE_DIR: Path = field(default_factory=Path.cwd)
    DATA_DIR: Path = field(default_factory=lambda: Path.cwd() / "data")
    BUILTIN_DIR: Path = field(default_factory=lambda: Path.cwd() / "modules" / "builtin")
    CUSTOM_DIR: Path = field(default_factory=lambda: Path.cwd() / "modules" / "custom")
    WEB_DIR: Path = field(default_factory=lambda: Path.cwd() / "web")
    DB_PATH: Path = field(default_factory=lambda: Path.cwd() / "data" / "celestia.db")

    # ------------------------------------------------------------------
    # Загрузка
    # ------------------------------------------------------------------
    @classmethod
    def load(
        cls,
        env_file: str | os.PathLike[str] | None = None,
        base_dir: str | os.PathLike[str] | None = None,
    ) -> "Config":
        """Собирает конфиг: переменные окружения имеют приоритет над .env.

        base_dir по умолчанию — корень проекта (родитель каталога core/),
        а не текущая рабочая директория: запуск из любого места даёт те же пути.
        """
        if base_dir is not None:
            base = Path(base_dir).expanduser().resolve()
        else:
            base = Path(__file__).resolve().parent.parent

        env_path = Path(env_file).expanduser() if env_file is not None else base / ".env"
        file_values = _read_env_file(env_path)

        def get(key: str, default: str = "") -> str:
            return _clean(os.environ.get(key)) or file_values.get(key, default)

        api_id = _as_int(get("API_ID"), 0, "API_ID")
        api_hash = get("API_HASH")
        bot_token = get("BOT_TOKEN")
        session_string = get("SESSION_STRING")
        web_host = get("WEB_HOST", "127.0.0.1") or "127.0.0.1"
        web_port = _as_int(get("WEB_PORT"), 8080, "WEB_PORT")
        web_token = get("WEB_TOKEN")

        problems: list[str] = []
        if api_id <= 0:
            problems.append("API_ID не задан или некорректен (нужно целое > 0, my.telegram.org)")
        if not _HASH_RE.match(api_hash):
            problems.append("API_HASH должен состоять из 32 hex-символов")
        if bot_token and not _TOKEN_RE.match(bot_token):
            problems.append(
                "BOT_TOKEN задан, но не похож на токен BotFather — "
                "исправь его или очисти поле, чтобы бот создался автоматически"
            )
        if web_host not in _LOCAL_HOSTS:
            problems.append(
                f"WEB_HOST={web_host!r}: Dashboard разрешён только на 127.0.0.1 / localhost / ::1"
            )
        if not 1 <= web_port <= 65535:
            problems.append(f"WEB_PORT={web_port} вне диапазона 1..65535")
        if web_token and len(web_token) < MIN_TOKEN_LEN:
            problems.append(
                f"WEB_TOKEN короче {MIN_TOKEN_LEN} символов — очисти поле "
                f"(токен создастся сам) или задай длинный случайный"
            )
        if web_token and any(ch.isspace() for ch in web_token):
            problems.append("WEB_TOKEN не должен содержать пробелов")

        if problems:
            raise ConfigError(
                "Ошибка конфигурации (.env):\n  - " + "\n  - ".join(problems)
            )

        data_dir = base / "data"
        modules_dir = base / "modules"
        return cls(
            API_ID=api_id,
            API_HASH=api_hash,
            BOT_TOKEN=bot_token,
            SESSION_STRING=session_string,
            GROQ_API_KEY=get("GROQ_API_KEY"),
            GROQ_MODEL=get("GROQ_MODEL", _DEFAULT_GROQ_MODEL) or _DEFAULT_GROQ_MODEL,
            GEMINI_API_KEY=get("GEMINI_API_KEY"),
            GEMINI_MODEL=get("GEMINI_MODEL", _DEFAULT_GEMINI_MODEL) or _DEFAULT_GEMINI_MODEL,
            WEB_HOST=web_host,
            WEB_PORT=web_port,
            WEB_TOKEN=web_token,
            BASE_DIR=base,
            DATA_DIR=data_dir,
            BUILTIN_DIR=modules_dir / "builtin",
            CUSTOM_DIR=modules_dir / "custom",
            WEB_DIR=base / "web",
            DB_PATH=data_dir / "celestia.db",
        )

    # ------------------------------------------------------------------
    # Файловая система
    # ------------------------------------------------------------------
    def ensure_dirs(self) -> None:
        """Идемпотентно создаёт рабочие каталоги (в т.ч. modules/custom)."""
        for directory in (self.DATA_DIR, self.BUILTIN_DIR, self.CUSTOM_DIR, self.WEB_DIR):
            directory.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------
    # Удобные производные значения
    # ------------------------------------------------------------------
    @property
    def has_bot_token(self) -> bool:
        """True, если токен пришёл из .env; False — сценарий @BotFather."""
        return bool(self.BOT_TOKEN)

    @property
    def dashboard_url(self) -> str:
        """Адрес без токена — эту строку можно писать в логи/БД."""
        host = f"[{self.WEB_HOST}]" if ":" in self.WEB_HOST else self.WEB_HOST
        return f"http://{host}:{self.WEB_PORT}"

    def public_view(self) -> dict[str, object]:
        """Безопасный срез для логов/веба: секреты замаскированы."""
        def mask(value: str) -> str:
            if not value:
                return "—"
            return f"{value[:4]}…{value[-4:]}" if len(value) > 12 else "•••"

        return {
            "api_id": self.API_ID,
            "api_hash": mask(self.API_HASH),
            "bot_token": mask(self.BOT_TOKEN),
            "session_string": "задана" if self.SESSION_STRING else "файл сессии",
            "groq_api_key": mask(self.GROQ_API_KEY),
            "groq_model": self.GROQ_MODEL,
            "gemini_api_key": mask(self.GEMINI_API_KEY),
            "gemini_model": self.GEMINI_MODEL,
            "web_host": self.WEB_HOST,
            "web_port": self.WEB_PORT,
            "web_token": mask(self.WEB_TOKEN),
            "dashboard_url": self.dashboard_url,
            "base_dir": str(self.BASE_DIR),
            "db_path": str(self.DB_PATH),
        }