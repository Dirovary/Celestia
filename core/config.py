from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any, Mapping
from urllib.parse import unquote, urlsplit

try:  # python-dotenv есть в requirements, но модуль остаётся рабочим и без него
    from dotenv import dotenv_values
except ImportError:  # pragma: no cover - запасной парсер ниже
    dotenv_values = None

from core.security import MIN_TOKEN_LEN

__all__ = ["Config", "ConfigError", "ModuleConfig", "SHARED_PREFIX"]

SHARED_PREFIX = "SHARED_"


class ConfigError(RuntimeError):
    """Понятная ошибка конфигурации: показывается в консоли до старта клиента."""


# Токен BotFather: <bot_id>:<секрет>. Пустая строка допустима (автосоздание).
_TOKEN_RE = re.compile(r"^\d{5,16}:[A-Za-z0-9_-]{20,}$")
_HASH_RE = re.compile(r"^[0-9a-fA-F]{32}$")

# Ключ снимка .env: латиница в верхнем регистре, цифры и _, до 64 символов.
_ENV_KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")

# Dashboard слушает только локаль — публичный бинд запрещён by design.
_LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

# Схемы прокси, которые понимает Pyrogram/kurigram.
# socks5h — то же, что socks5: DNS резолвит прокси (у Pyrogram rdns включён).
_PROXY_SCHEMES = {
    "socks5": "socks5",
    "socks5h": "socks5",
    "socks4": "socks4",
    "http": "http",
}


def _clean(value: str | None) -> str:
    """Обрезает пробелы и снимает парные кавычки из значения .env."""
    value = (value or "").strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        value = value[1:-1]
    return value.strip()


def _norm_key(value: str) -> str:
    """'groq-api key' → 'GROQ_API_KEY'. Единая нормализация имён настроек."""
    return re.sub(r"[^A-Za-z0-9]+", "_", str(value or "").strip()).strip("_").upper()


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


def _env_snapshot(file_values: dict[str, str]) -> dict[str, str]:
    """Снимок настроек: .env, поверх него непустые переменные окружения.

    Пустая переменная окружения не затирает значение из файла — иначе
    заготовка `AI_GROQ_API_KEY=` в шаблоне ломала бы рабочую настройку.
    """
    merged: dict[str, str] = {}
    for raw_key, raw_value in file_values.items():
        key = _norm_key(raw_key)
        if _ENV_KEY_RE.match(key):
            merged[key] = _clean(raw_value)
    for raw_key, raw_value in os.environ.items():
        key = _norm_key(raw_key)
        if not _ENV_KEY_RE.match(key):
            continue
        value = _clean(raw_value)
        if value:
            merged[key] = value
    return merged


def _url(host: str, port: int) -> str:
    host_part = f"[{host}]" if ":" in host else host
    return f"http://{host_part}:{port}"


def _parse_proxy(raw: str) -> dict[str, Any] | None:
    """PROXY_URL → dict для pyrogram.Client(proxy=...).

    Формат: scheme://[user:pass@]host:port
    Без схемы ('127.0.0.1:1080') подразумевается socks5 — самый частый случай.
    Пустая строка → None (прямое соединение).
    """
    value = _clean(raw)
    if not value:
        return None

    if "://" not in value:
        value = "socks5://" + value

    parts = urlsplit(value)
    scheme = _PROXY_SCHEMES.get(parts.scheme.lower())
    if scheme is None:
        raise ValueError(
            f"PROXY_URL: схема {parts.scheme!r} не поддерживается. "
            f"Допустимы socks5://, socks4://, http://. "
            f"MTProto-прокси Telegram Pyrogram не умеет — нужен SOCKS5 или HTTP порт"
        )

    host = parts.hostname
    if not host:
        raise ValueError("PROXY_URL: не указан хост прокси")

    try:
        port = parts.port
    except ValueError:
        raise ValueError("PROXY_URL: некорректный порт") from None
    if port is None:
        raise ValueError("PROXY_URL: укажи порт, например socks5://127.0.0.1:1080")
    if not 1 <= port <= 65535:
        raise ValueError(f"PROXY_URL: порт {port} вне диапазона 1..65535")

    if parts.path not in ("", "/"):
        raise ValueError("PROXY_URL: адрес прокси не должен содержать путь")
    if parts.query or parts.fragment:
        raise ValueError(
            "PROXY_URL: адрес прокси не должен содержать ? или # "
            "(ссылка вида t.me/proxy?server=… — это MTProto, он не поддерживается)"
        )

    proxy: dict[str, Any] = {"scheme": scheme, "hostname": host, "port": port}
    if parts.username:
        proxy["username"] = unquote(parts.username)
    if parts.password:
        proxy["password"] = unquote(parts.password)
    return proxy


@dataclass(frozen=True)
class ModuleConfig:
    """Ограниченный срез конфига для модулей: пути и адрес Dashboard.

    Секретов ядра (API_HASH, SESSION_STRING, BOT_TOKEN, WEB_TOKEN, прокси
    с логином/паролем) здесь нет. Настройки модуля — через api.env(...).
    """

    BASE_DIR: Path
    DATA_DIR: Path
    BUILTIN_DIR: Path
    CUSTOM_DIR: Path
    WEB_DIR: Path
    WEB_HOST: str
    WEB_PORT: int

    @property
    def dashboard_url(self) -> str:
        return _url(self.WEB_HOST, self.WEB_PORT)


@dataclass(frozen=True)
class Config:
    """Неизменяемый снимок настроек на весь процесс."""

    # --- Telegram ---
    API_ID: int = 0
    API_HASH: str = field(default="", repr=False)
    BOT_TOKEN: str = field(default="", repr=False)      # пусто → @BotFather
    SESSION_STRING: str = field(default="", repr=False)  # пусто → файл сессии

    # --- Прокси (None = прямое соединение) ---
    PROXY: dict[str, Any] | None = field(default=None, repr=False, compare=False)

    # --- Dashboard ---
    WEB_HOST: str = "127.0.0.1"
    WEB_PORT: int = 8080
    WEB_TOKEN: str = field(default="", repr=False)      # пусто → генерация

    # --- Пути ---
    BASE_DIR: Path = field(default_factory=Path.cwd)
    DATA_DIR: Path = field(default_factory=lambda: Path.cwd() / "data")
    BUILTIN_DIR: Path = field(default_factory=lambda: Path.cwd() / "modules" / "builtin")
    CUSTOM_DIR: Path = field(default_factory=lambda: Path.cwd() / "modules" / "custom")
    WEB_DIR: Path = field(default_factory=lambda: Path.cwd() / "web")
    DB_PATH: Path = field(default_factory=lambda: Path.cwd() / "data" / "celestia.db")

    # --- Снимок .env для модулей (значения не показываем в repr) ---
    ENV: Mapping[str, str] = field(
        default_factory=lambda: MappingProxyType({}), repr=False, compare=False
    )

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
        snapshot = _env_snapshot(_read_env_file(env_path))

        def get(key: str, default: str = "") -> str:
            return snapshot.get(key, default) or default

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

        proxy: dict[str, Any] | None = None
        try:
            proxy = _parse_proxy(get("PROXY_URL"))
        except ValueError as exc:
            problems.append(str(exc))

        if proxy and proxy["port"] == web_port and proxy["hostname"] in _LOCAL_HOSTS:
            problems.append(
                f"PROXY_URL и WEB_PORT используют один порт {web_port} — "
                f"смени WEB_PORT (например, 8090)"
            )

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
            PROXY=proxy,
            WEB_HOST=web_host,
            WEB_PORT=web_port,
            WEB_TOKEN=web_token,
            BASE_DIR=base,
            DATA_DIR=data_dir,
            BUILTIN_DIR=modules_dir / "builtin",
            CUSTOM_DIR=modules_dir / "custom",
            WEB_DIR=base / "web",
            DB_PATH=data_dir / "celestia.db",
            ENV=MappingProxyType(snapshot),
        )

    # ------------------------------------------------------------------
    # Файловая система
    # ------------------------------------------------------------------
    def ensure_dirs(self) -> None:
        """Идемпотентно создаёт рабочие каталоги (в т.ч. modules/custom)."""
        for directory in (self.DATA_DIR, self.BUILTIN_DIR, self.CUSTOM_DIR, self.WEB_DIR):
            directory.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------
    # Настройки модулей
    # ------------------------------------------------------------------
    @staticmethod
    def env_prefix(module_name: str) -> str:
        """'weather' → 'WEATHER_'. Ведущие/замыкающие '_' отбрасываются."""
        cleaned = _norm_key(module_name)
        return f"{cleaned}_" if cleaned else "MODULE_"

    def module_env(
        self, module_name: str, key: str, default: str | None = None
    ) -> str | None:
        """Настройка модуля: <MODULE>_<KEY> → SHARED_<KEY> → default.

        Пустое значение считается «не задано». Ключи ядра (API_HASH,
        SESSION_STRING, BOT_TOKEN, WEB_TOKEN, PROXY_URL) недоступны: поиск
        всегда идёт внутри пространства имён модуля или общего SHARED_.
        """
        norm = _norm_key(key)
        if not norm or not _ENV_KEY_RE.match(norm):
            raise ValueError(
                f"Имя настройки {key!r}: нужны латинские буквы, цифры и _ "
                f"(первый символ — буква, до 64 символов)"
            )
        for candidate in (self.env_prefix(module_name) + norm, SHARED_PREFIX + norm):
            value = self.ENV.get(candidate)
            if value:
                return value
        return default

    def env_raw(self, key: str, default: str | None = None) -> str | None:
        """Прямой доступ к снимку по точному имени — только для ядра."""
        return self.ENV.get(_norm_key(key)) or default

    def module_view(self) -> ModuleConfig:
        """Срез конфига, который отдаётся модулям через api.config."""
        return ModuleConfig(
            BASE_DIR=self.BASE_DIR,
            DATA_DIR=self.DATA_DIR,
            BUILTIN_DIR=self.BUILTIN_DIR,
            CUSTOM_DIR=self.CUSTOM_DIR,
            WEB_DIR=self.WEB_DIR,
            WEB_HOST=self.WEB_HOST,
            WEB_PORT=self.WEB_PORT,
        )

    # ------------------------------------------------------------------
    # Удобные производные значения
    # ------------------------------------------------------------------
    @property
    def has_bot_token(self) -> bool:
        """True, если токен пришёл из .env; False — сценарий @BotFather."""
        return bool(self.BOT_TOKEN)

    @property
    def proxy_enabled(self) -> bool:
        return bool(self.PROXY)

    @property
    def proxy_label(self) -> str:
        """Описание прокси для логов — БЕЗ логина и пароля."""
        if not self.PROXY:
            return "не используется"
        scheme = self.PROXY["scheme"]
        host = self.PROXY["hostname"]
        port = self.PROXY["port"]
        host_part = f"[{host}]" if ":" in host else host
        auth = "с авторизацией" if self.PROXY.get("username") else "без авторизации"
        return f"{scheme}://{host_part}:{port} ({auth})"

    @property
    def dashboard_url(self) -> str:
        """Адрес без токена — эту строку можно писать в логи/БД."""
        return _url(self.WEB_HOST, self.WEB_PORT)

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
            "proxy": self.proxy_label,
            "web_host": self.WEB_HOST,
            "web_port": self.WEB_PORT,
            "web_token": mask(self.WEB_TOKEN),
            "dashboard_url": self.dashboard_url,
            "base_dir": str(self.BASE_DIR),
            "db_path": str(self.DB_PATH),
        }