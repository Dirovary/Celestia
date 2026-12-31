from __future__ import annotations

import asyncio
import contextlib
import json as jsonlib
from dataclasses import dataclass
from typing import Any, AsyncIterator, Mapping
from urllib.parse import quote

import aiohttp
from aiohttp import BasicAuth

from core import __version__
from core.logs import log_event

DEFAULT_TIMEOUT = aiohttp.ClientTimeout(total=30.0, connect=10.0, sock_read=30.0)
DEFAULT_MAX_BYTES = 8 * 1024 * 1024
CHUNK = 64 * 1024
CONNECTION_LIMIT = 20
SOCKS_SCHEMES = frozenset({"socks5", "socks4"})

__all__ = ["ModuleHTTP", "HTTPResult", "HTTPError", "HTTPStatusError"]


class HTTPError(Exception):
    """Сеть недоступна, таймаут, слишком большой ответ, битый JSON."""


class HTTPStatusError(HTTPError):
    """Сервер ответил статусом >= 400."""

    def __init__(self, status: int, url: str, body: bytes) -> None:
        super().__init__(f"HTTP {status} от {url}")
        self.status = status
        self.url = url
        self.body = body

    def text(self, encoding: str = "utf-8") -> str:
        return self.body.decode(encoding, "replace")


def _host_part(host: str) -> str:
    return f"[{host}]" if ":" in host else host


def _timeout(value: Any) -> aiohttp.ClientTimeout:
    if isinstance(value, aiohttp.ClientTimeout):
        return value
    return aiohttp.ClientTimeout(total=float(value))


def _socks_url(proxy: Mapping[str, Any]) -> str:
    """socks5://[user:pass@]host:port — креды процент-экранированы."""
    auth = ""
    user = proxy.get("username")
    if user:
        auth = quote(str(user), safe="")
        password = proxy.get("password")
        if password:
            auth += ":" + quote(str(password), safe="")
        auth += "@"
    return f"{proxy['scheme']}://{auth}{_host_part(proxy['hostname'])}:{proxy['port']}"


@dataclass(frozen=True)
class HTTPResult:
    """Полностью прочитанный ответ."""

    status: int
    url: str
    headers: Mapping[str, str]
    body: bytes

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300

    def text(self, encoding: str = "utf-8") -> str:
        return self.body.decode(encoding, "replace")

    def json(self) -> Any:
        try:
            return jsonlib.loads(self.body.decode("utf-8-sig"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise HTTPError(f"Ответ не JSON ({self.url}): {exc}") from None

    def raise_for_status(self) -> "HTTPResult":
        if self.status >= 400:
            raise HTTPStatusError(self.status, self.url, self.body)
        return self


class ModuleHTTP:
    """HTTP-клиент одного модуля. Создаётся загрузчиком, не модулем."""

    def __init__(
        self,
        module_name: str,
        proxy: Mapping[str, Any] | None = None,
        *,
        timeout: aiohttp.ClientTimeout = DEFAULT_TIMEOUT,
        max_bytes: int = DEFAULT_MAX_BYTES,
        user_agent: str | None = None,
    ) -> None:
        self._name = module_name
        self._proxy = dict(proxy) if proxy else None
        self._timeout = timeout
        self._max_bytes = int(max_bytes)
        self._ua = user_agent or f"Celestia/{__version__} (+module:{module_name})"
        self._session: aiohttp.ClientSession | None = None
        self._proxy_url: str | None = None
        self._proxy_auth: BasicAuth | None = None
        self._closed = False

    # ---------- свойства ----------
    @property
    def proxy_enabled(self) -> bool:
        return bool(self._proxy)

    @property
    def closed(self) -> bool:
        return self._closed

    # ---------- сессия ----------
    def _build_session(self) -> aiohttp.ClientSession:
        proxy = self._proxy
        connector: aiohttp.BaseConnector

        if proxy and proxy["scheme"] in SOCKS_SCHEMES:
            try:
                from aiohttp_socks import ProxyConnector
            except ImportError as exc:
                raise HTTPError(
                    "Для SOCKS-прокси нужен пакет aiohttp-socks. "
                    "Установи: pip install aiohttp-socks"
                ) from exc
            connector = ProxyConnector.from_url(
                _socks_url(proxy), rdns=True, limit=CONNECTION_LIMIT
            )
        else:
            if proxy and proxy["scheme"] == "http":
                self._proxy_url = f"http://{_host_part(proxy['hostname'])}:{proxy['port']}"
                if proxy.get("username"):
                    self._proxy_auth = BasicAuth(
                        str(proxy["username"]), str(proxy.get("password") or "")
                    )
            connector = aiohttp.TCPConnector(limit=CONNECTION_LIMIT, ttl_dns_cache=300)

        if proxy:
            # Без логина и пароля — эту строку можно писать в лог.
            log_event(
                "DEBUG",
                f"HTTP-клиент через прокси {proxy['scheme']}://"
                f"{_host_part(proxy['hostname'])}:{proxy['port']}",
                source=self._name,
            )

        return aiohttp.ClientSession(
            connector=connector,
            timeout=self._timeout,
            trust_env=False,               # никаких HTTP_PROXY поверх нашего прокси
            headers={"User-Agent": self._ua},
            raise_for_status=False,        # статусы проверяем сами
        )

    async def session(self) -> aiohttp.ClientSession:
        """Сырая сессия aiohttp для нестандартных задач. Закрывать НЕ нужно."""
        if self._closed:
            raise HTTPError(f"HTTP-клиент модуля {self._name} закрыт (модуль выгружен)")
        if self._session is None or self._session.closed:
            self._session = self._build_session()
        return self._session

    def _prepare(self, kwargs: dict[str, Any]) -> dict[str, Any]:
        out = {k: v for k, v in kwargs.items() if v is not None}
        out.setdefault("allow_redirects", True)
        out.setdefault("max_redirects", 5)
        if self._proxy_url:
            out.setdefault("proxy", self._proxy_url)
            if self._proxy_auth is not None:
                out.setdefault("proxy_auth", self._proxy_auth)
        return out

    @staticmethod
    async def _read_limited(response: aiohttp.ClientResponse, limit: int) -> bytes:
        declared = response.headers.get("Content-Length")
        if declared and declared.isdigit() and int(declared) > limit:
            raise HTTPError(f"Ответ больше {limit // 1024} КБ (по Content-Length).")
        chunks: list[bytes] = []
        total = 0
        async for chunk in response.content.iter_chunked(CHUNK):
            total += len(chunk)
            if total > limit:
                raise HTTPError(f"Ответ больше {limit // 1024} КБ.")
            chunks.append(chunk)
        return b"".join(chunks)

    # ---------- основной запрос ----------
    async def request(
        self,
        method: str,
        url: str,
        *,
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
        json: Any = None,
        data: Any = None,
        timeout: Any = None,
        max_bytes: int | None = None,
        check: bool = True,
        allow_redirects: bool = True,
        max_redirects: int = 5,
        **extra: Any,
    ) -> HTTPResult:
        """Запрос с полным чтением тела. check=True → HTTPStatusError при >=400."""
        session = await self.session()
        kwargs = self._prepare({
            "params": params,
            "headers": headers,
            "json": json,
            "data": data,
            "allow_redirects": allow_redirects,
            "max_redirects": max_redirects,
            **extra,
        })
        kwargs["timeout"] = _timeout(timeout) if timeout is not None else self._timeout
        limit = int(max_bytes or self._max_bytes)

        try:
            async with session.request(method.upper(), url, **kwargs) as response:
                body = await self._read_limited(response, limit)
                result = HTTPResult(
                    status=response.status,
                    url=str(response.url),
                    headers=dict(response.headers),
                    body=body,
                )
        except (asyncio.TimeoutError, TimeoutError):
            raise HTTPError(f"Сервер не ответил за таймаут: {url}") from None
        except aiohttp.ClientError as exc:
            raise HTTPError(f"Сеть недоступна: {type(exc).__name__}: {exc}") from None

        return result.raise_for_status() if check else result

    # ---------- короткие хелперы ----------
    async def get_json(self, url: str, **kwargs: Any) -> Any:
        return (await self.request("GET", url, **kwargs)).json()

    async def post_json(self, url: str, *, json: Any = None, **kwargs: Any) -> Any:
        return (await self.request("POST", url, json=json, **kwargs)).json()

    async def get_text(self, url: str, **kwargs: Any) -> str:
        encoding = kwargs.pop("encoding", "utf-8")
        return (await self.request("GET", url, **kwargs)).text(encoding)

    async def get_bytes(self, url: str, **kwargs: Any) -> bytes:
        return (await self.request("GET", url, **kwargs)).body

    # ---------- потоковый режим ----------
    @contextlib.asynccontextmanager
    async def stream(
        self, method: str, url: str, **kwargs: Any
    ) -> AsyncIterator[aiohttp.ClientResponse]:
        """Для больших тел и SSE. Статус НЕ проверяется — смотри resp.status.

            async with api.http.stream("GET", url) as resp:
                async for chunk in resp.content.iter_chunked(65536):
                    ...
        """
        session = await self.session()
        timeout = kwargs.pop("timeout", None)
        kwargs.pop("max_bytes", None)
        kwargs.pop("check", None)
        prepared = self._prepare(kwargs)
        prepared["timeout"] = _timeout(timeout) if timeout is not None else self._timeout
        try:
            async with session.request(method.upper(), url, **prepared) as response:
                yield response
        except (asyncio.TimeoutError, TimeoutError):
            raise HTTPError(f"Сервер не ответил за таймаут: {url}") from None
        except aiohttp.ClientError as exc:
            raise HTTPError(f"Сеть недоступна: {type(exc).__name__}: {exc}") from None

    # ---------- жизненный цикл ----------
    async def aclose(self) -> None:
        """Идемпотентно. Вызывает загрузчик, модулю вызывать не нужно."""
        self._closed = True
        session = self._session
        self._session = None
        if session is not None and not session.closed:
            with contextlib.suppress(Exception):
                await session.close()