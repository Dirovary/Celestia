"""Безопасность Celestia: доступ к Dashboard и правила для внешних ссылок.

Два независимых контура:

• DashboardAccess — токен + проверка Host/Origin. Локальный бинд защищает от
  сети, но НЕ от браузера владельца: любой открытый сайт может отправить
  POST на 127.0.0.1 (simple request, без CORS-предзапроса) и открыть WS
  (Origin не проверяется браузером). Поэтому нужны токен, Host и Origin.

• URLGuard (check_url / resolve_public) — правила для .dlmod: только https,
  только порт 443, только публичные адреса. Проверка выполняется и для
  каждого редиректа, и для каждого DNS-ответа перед подключением.

Модуль не зависит от остального ядра — только stdlib.
"""
from __future__ import annotations

import asyncio
import hmac
import ipaddress
import secrets
import socket
from dataclasses import dataclass
from typing import Any, Mapping
from urllib.parse import urlsplit

MIN_TOKEN_LEN = 16
TOKEN_BYTES = 24
COOKIE_NAME = "celestia_access"
TOKEN_HEADER = "x-celestia-token"

ALLOWED_SCHEMES = frozenset({"https"})
ALLOWED_PORTS = frozenset({443})
MAX_REDIRECTS = 5

PREFIX_MAX = 3
_PREFIX_FORBIDDEN = "<>&\"'`\\"

LOCAL_NAMES = frozenset({"127.0.0.1", "localhost", "::1"})


class UnsafeURL(Exception):
    """Ссылка не прошла проверку безопасности (схема / порт / адрес)."""


def new_token() -> str:
    """Токен доступа к Dashboard: 192 бита энтропии, URL-safe."""
    return secrets.token_urlsafe(TOKEN_BYTES)


def token_matches(candidate: str | None, expected: str) -> bool:
    """Сравнение за постоянное время — без утечки длины префикса токена."""
    if not candidate or not expected:
        return False
    return hmac.compare_digest(candidate.encode("utf-8"), expected.encode("utf-8"))


def normalize_prefix(value: str) -> str:
    """Единая валидация префикса для бота, веба и команды .prefix.

    Запрещённые символы не нужны для префикса, но ломают HTML-панели и
    callback-строки. Экранирование в ui.esc остаётся обязательным.
    """
    text = (value or "").strip()
    if not 1 <= len(text) <= PREFIX_MAX:
        raise ValueError(f"Префикс: 1–{PREFIX_MAX} символа.")
    if any(ch.isspace() for ch in text):
        raise ValueError("Префикс не должен содержать пробелов.")
    if any(ch in _PREFIX_FORBIDDEN for ch in text):
        raise ValueError("В префиксе запрещены символы < > & \" ' ` \\")
    return text


@dataclass(frozen=True)
class DashboardAccess:
    """Правила доступа к локальному Dashboard."""

    token: str
    port: int

    @property
    def allowed_hosts(self) -> frozenset[str]:
        values: set[str] = set()
        for name in ("127.0.0.1", "localhost", "::1", "[::1]"):
            values.add(name)
            values.add(f"{name}:{self.port}")
        return frozenset(values)

    def host_ok(self, host_header: str | None) -> bool:
        """DNS rebinding: имя evil.com может резолвиться в 127.0.0.1,
        но Host останется чужим — такие запросы отклоняем."""
        if not host_header:
            return False
        return host_header.strip().lower() in self.allowed_hosts

    def origin_ok(self, origin: str | None) -> bool:
        """Браузер отправляет Origin на всех POST и на WS-handshake.
        Отсутствие Origin = не-браузерный клиент (curl/скрипт владельца)."""
        if not origin:
            return True
        if origin == "null":          # sandboxed iframe / data: URL
            return False
        parts = urlsplit(origin)
        if parts.scheme not in {"http", "https", "ws", "wss"}:
            return False
        if parts.username or parts.password:
            return False
        if (parts.hostname or "").lower() not in LOCAL_NAMES:
            return False
        try:
            port = parts.port or (443 if parts.scheme in {"https", "wss"} else 80)
        except ValueError:
            return False
        return port == self.port

    def pick_token(
        self,
        headers: Mapping[str, str],
        query: Mapping[str, str],
        cookies: Mapping[str, str],
    ) -> tuple[str | None, str]:
        """Порядок: заголовок → query → cookie. Возвращает (token, источник)."""
        raw = headers.get(TOKEN_HEADER)
        if raw:
            return raw.strip(), "header"
        auth = headers.get("authorization") or ""
        if auth[:7].lower() == "bearer ":
            return auth[7:].strip(), "header"
        raw = query.get("token")
        if raw:
            return raw.strip(), "query"
        raw = cookies.get(COOKIE_NAME)
        if raw:
            return raw.strip(), "cookie"
        return None, "none"


# --------------------------------------------------------------------------
# Внешние ссылки (.dlmod)
# --------------------------------------------------------------------------
def _is_public(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """is_global отсекает private/loopback/link-local/reserved/CGNAT,
    включая IPv4-mapped IPv6 (::ffff:127.0.0.1)."""
    return bool(ip.is_global and not ip.is_multicast and not ip.is_reserved)


def check_url(url: str) -> str:
    """Схема, userinfo, порт, IP-литерал. Вызывается для каждого хопа.

    IP-литералы проверяем здесь отдельно: aiohttp для них не вызывает
    резолвер вообще, и проверка DNS была бы обойдена.
    """
    parts = urlsplit((url or "").strip())
    if parts.scheme.lower() not in ALLOWED_SCHEMES:
        raise UnsafeURL("Разрешены только https:// ссылки.")
    if parts.username or parts.password:
        raise UnsafeURL("Ссылка не должна содержать логин или пароль.")
    host = (parts.hostname or "").lower()
    if not host:
        raise UnsafeURL("В ссылке не указан хост.")
    try:
        port = parts.port or 443
    except ValueError:
        raise UnsafeURL("Некорректный порт в ссылке.") from None
    if port not in ALLOWED_PORTS:
        raise UnsafeURL(f"Разрешён только порт 443 (в ссылке {port}).")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None and not _is_public(ip):
        raise UnsafeURL("Ссылка ведёт на внутренний адрес — это запрещено.")
    return url


async def resolve_public(host: str, port: int) -> list[dict[str, Any]]:
    """getaddrinfo → только публичные адреса, в формате резолвера aiohttp.

    Вызывается в момент подключения, поэтому окно между проверкой DNS и
    соединением (DNS rebinding на стороне атакующего домена) отсутствует.
    """
    loop = asyncio.get_running_loop()
    try:
        infos = await loop.getaddrinfo(
            host, port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP
        )
    except socket.gaierror as exc:
        raise UnsafeURL(f"Хост не разрешается: {host}") from exc

    records: list[dict[str, Any]] = []
    for family, _socktype, proto, _canon, sockaddr in infos:
        try:
            ip = ipaddress.ip_address(sockaddr[0])
        except ValueError:
            continue
        if not _is_public(ip):
            continue
        records.append({
            "hostname": host,
            "host": str(ip),
            "port": sockaddr[1],
            "family": family,
            "proto": proto,
            "flags": socket.AI_NUMERICHOST,
        })
    if not records:
        raise UnsafeURL(f"{host} указывает на внутренний или запрещённый адрес.")
    return records