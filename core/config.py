"""Конфигурация Celestia: .env + пути проекта.

Ядро знает только про себя: Telegram, прокси, Dashboard, пути. Настройки
модулей здесь НЕ объявляются и НЕ хранятся — они живут в .env_modules.

Два файла настроек:
• .env           — ядро: API_ID, API_HASH, BOT_TOKEN, SESSION_STRING,
                   PROXY_URL, WEB_HOST, WEB_PORT, WEB_TOKEN.
                   Читается ОДИН раз при старте. Прокси требует рестарта.
• .env_modules   — модули. Читается СВЕЖИМ при каждой загрузке модуля:
                   .reload подхватывает новые значения без перезапуска ядра.
                   Модули ищут ключи только здесь (+ переменные окружения).
                   Файл создаётся автоматически при первом запуске.

Значения берутся из снимка, сделанного при старте (os.environ поверх .env),
поэтому правка .env требует перезапуска — поведение предсказуемое.

Контракт для main.py:
    cfg = Config.load()      # classmethod, читает .env и переменные окружения
    cfg.ensure_dirs()        # каталоги + пустой .env_modules при первом старте

BOT_TOKEN опционален: пустое значение — штатный сценарий, при котором
core/bot_setup.py создаёт помощника через @BotFather и кладёт токен в БД.
Пустой BOT_TOKEN НЕ ошибка конфигурации, а битый — ошибка.

Всё через pathlib, без Windows-специфики: работает и в Termux.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Mapping
from urllib.parse import unquote, urlsplit

try:  # python-dotenv есть в requirements, но модуль остаётся рабочим и без него
    from dotenv import dotenv_values
except ImportError:  # pragma: no cover - запасной парсер ниже
    dotenv_values = None

from core.security import MIN_TOKEN_LEN

__all__ = [
    "Config", "ConfigError", "ModuleConfig",
    "ModuleSettings", "SettingDeclaration",
    "read_module_env_file", "build_module_settings",
    "SHARED_PREFIX", "MODULES_ENV_NAME", "CORE_SETTING_KEYS",
    "MAX_DECLARED_SETTINGS",
]

SHARED_PREFIX = "SHARED_"
MODULES_ENV_NAME = ".env_modules"
MAX_DECLARED_SETTINGS = 24

# Ключи ядра, которые модуль не может объявить через api.env_declare.
# Даже с префиксом модуля они бессмысленны — запрещаем явно.
CORE_SETTING_KEYS = frozenset({
    "API_ID", "API_HASH", "BOT_TOKEN", "SESSION_STRING",
    "PROXY_URL", "WEB_HOST", "WEB_PORT", "WEB_TOKEN",
})


class ConfigError(RuntimeError):
    """Понятная ошибка конфигурации: показывается в консоли до старта клиента."""


# Токен BotFather: <bot_id>:<секрет>. Пустая строка допустима (автосоздание).
_TOKEN_RE = re.compile(r"^\d{5,16}:[A-Za-z0-9_-]{20,}$")
_HASH_RE = re.compile(r"^[0-9a-fA-F]{32}$")

# Ключ снимка: латиница в верхнем регистре, цифры и _, до 64 символов.
ENV_KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")

# Dashboard слушает только локаль — публичный бинд запрещён by design.
_LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

# Схемы прокси, которые понимает Pyrogram/kurigram.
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


def norm_key(value: str) -> str:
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
    """Читает .env/.env_modules: python-dotenv, иначе построчный разбор."""
    if not path.is_file():
        return {}
    if dotenv_values is not None:
        try:
            raw = dotenv_values(path, encoding="utf-8-sig")
            return {str(k): _clean(v) for k, v in raw.items() if k}
        except Exception:  # noqa: BLE001 — битый файл не должен ронять импорт
            pass

    values: dict[str, str] = {}
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError:
        return {}
    for line in text.splitlines():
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
    """Снимок настроек ядра: .env, поверх него непустые переменные окружения."""
    merged: dict[str, str] = {}
    for raw_key, raw_value in file_values.items():
        key = norm_key(raw_key)
        if ENV_KEY_RE.match(key):
            merged[key] = _clean(raw_value)
    for raw_key, raw_value in os.environ.items():
        key = norm_key(raw_key)
        if not ENV_KEY_RE.match(key):
            continue
        value = _clean(raw_value)
        if value:
            merged[key] = value
    return merged


def read_module_env_file(path: Path) -> dict[str, str]:
    """Читает .env_modules. Нормализует ключи, отбрасывает пустые значения.

    Пустой/отсутствующий/битый файл → {}. Никогда не бросает: модуль
    просто увидит «значение не задано» вместо падения ядра.
    """
    try:
        raw = _read_env_file(path)
    except Exception:  # noqa: BLE001
        return {}
    result: dict[str, str] = {}
    for key, value in raw.items():
        norm = norm_key(key)
        if norm and ENV_KEY_RE.match(norm):
            clean = _clean(value)
            if clean:
                result[norm] = clean
    return result


def _os_env_snapshot() -> dict[str, str]:
    """Переменные окружения процесса, нормализованные, без пустых."""
    out: dict[str, str] = {}
    for key, value in os.environ.items():
        norm = norm_key(key)
        if norm and ENV_KEY_RE.match(norm):
            clean = _clean(value)
            if clean:
                out[norm] = clean
    return out


def build_module_settings(prefix: str, file_values: dict[str, str]) -> "ModuleSettings":
    """Снимок настроек модуля: файл + переменные окружения процесса."""
    return ModuleSettings(
        prefix=prefix,
        file_values=MappingProxyType(file_values),
        os_values=MappingProxyType(_os_env_snapshot()),
    )


@dataclass(frozen=True)
class SettingDeclaration:
    """Объявление настройки модуля. Ключ хранится без префикса."""
    key: str            # "API_KEY"
    full_key: str       # "WEATHER_API_KEY"
    required: bool = False
    default: str | None = None
    help: str = ""


@dataclass(frozen=True)
class ModuleSettings:
    """Иммутабельный снимок настроек модуля на момент загрузки.

    Приоритет поиска для каждого ключа (первое непустое побеждает):
    1. Переменная окружения процесса: <ПРЕФИКС>_<КЛЮЧ>
    2. Переменная окружения процесса: SHARED_<КЛЮЧ>
    3. .env_modules: <ПРЕФИКС>_<КЛЮЧ>
    4. .env_modules: SHARED_<КЛЮЧ>
    5. default

    Файл .env ядра НЕ читается: модули не видят ядровые секреты.
    """
    prefix: str
    file_values: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    os_values: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))

    def get(self, key: str, default: str | None = None) -> str | None:
        norm = norm_key(key)
        if not norm or not ENV_KEY_RE.match(norm):
            return default
        candidates = (self.prefix + norm, SHARED_PREFIX + norm)
        for source in (self.os_values, self.file_values):
            for candidate in candidates:
                value = source.get(candidate)
                if value:
                    return value
        return default


def _url(host: str, port: int) -> str:
    host_part = f"[{host}]" if ":" in host else host
    return f"http://{host_part}:{port}"


def _parse_proxy(raw: str) -> dict | None:
    """PROXY_URL → dict для pyrogram.Client(proxy=...). Пусто → None."""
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

    proxy: dict = {"scheme": scheme, "hostname": host, "port": port}
    if parts.username:
        proxy["username"] = unquote(parts.username)
    if parts.password:
        proxy["password"] = unquote(parts.password)
    return proxy


@dataclass(frozen=True)
class ModuleConfig:
    """Ограниченный срез конфига для модулей: пути и адрес Dashboard.

    Секретов ядра здесь нет. Настройки модуля — через api.env(...).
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
    """Неизменяемый снимок настроек ядра на весь процесс."""

    # --- Telegram ---
    API_ID: int = 0
    API_HASH: str = field(default="", repr=False)
    BOT_TOKEN: str = field(default="", repr=False)      # пусто → @BotFather
    SESSION_STRING: str = field(default="", repr=False)  # пусто → файл сессии

    # --- Прокси (None = прямое соединение) ---
    PROXY: dict | None = field(default=None, repr=False, compare=False)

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
    MODULES_ENV_PATH: Path = field(default_factory=lambda: Path.cwd() / ".env_modules")

    # --- Снимок .env ядра (значения не показываем в repr) ---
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
        """Собирает конфиг ядра. Переменные окружения выше .env."""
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

        proxy: dict | None = None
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
            MODULES_ENV_PATH=base / MODULES_ENV_NAME,
            ENV=MappingProxyType(snapshot),
        )

    # ------------------------------------------------------------------
    # Файловая система
    # ------------------------------------------------------------------
    def ensure_dirs(self) -> None:
        """Идемпотентно создаёт рабочие каталоги и пустой .env_modules."""
        for directory in (self.DATA_DIR, self.BUILTIN_DIR, self.CUSTOM_DIR, self.WEB_DIR):
            directory.mkdir(parents=True, exist_ok=True)
        self.ensure_module_env()

    def ensure_module_env(self) -> None:
        """Создаёт пустой .env_modules с шапкой, если файла нет.

        Вызывается из ensure_dirs() при каждом старте — логировать нельзя,
        БД ещё не открыта. Ошибки записи подавляются.
        """
        if self.MODULES_ENV_PATH.is_file():
            return
        header = (
            "# Celestia · настройки модулей.\n"
            "# Заполни значения и сделай .reload <имя> — перезапуск ядра не нужен.\n"
            "# Модуль ищет свой ключ так:\n"
            "#   переменная окружения → <ИМЯ_МОДУЛЯ>_<КЛЮЧ> → SHARED_<КЛЮЧ> → по умолчанию.\n"
            "# Подробности: docs/MODULES.md, раздел «Настройки модуля».\n"
        )
        try:
            self.MODULES_ENV_PATH.write_text(header, encoding="utf-8")
        except OSError:
            pass

    # ------------------------------------------------------------------
    # Служебное для ядра
    # ------------------------------------------------------------------
    @staticmethod
    def env_prefix(module_name: str) -> str:
        """'weather' → 'WEATHER_'. Ведущие/замыкающие '_' отбрасываются."""
        cleaned = norm_key(module_name)
        return f"{cleaned}_" if cleaned else "MODULE_"

    def env_raw(self, key: str, default: str | None = None) -> str | None:
        """Прямой доступ к снимку ядра по точному имени — только для ядра."""
        return self.ENV.get(norm_key(key)) or default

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