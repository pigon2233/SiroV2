"""L6 remote access: owner login for requests that arrive through `tailscale serve`.

The gateway still binds 127.0.0.1 only. `tailscale serve` proxies tailnet HTTPS to that
loopback port, so a proxied request looks local by peer address. This module recognises
proxied requests (forwarding headers or a tailnet/remote host name) and requires a password
login before any page, API or WebSocket is served to them. Plain local requests are untouched.
"""

from __future__ import annotations

import hmac
import secrets
import time
from collections.abc import Awaitable, Callable, Mapping, MutableMapping
from dataclasses import dataclass, field
from html import escape
from http.cookies import SimpleCookie
from typing import Any
from urllib.parse import parse_qs, urlsplit

COOKIE_NAME = "siro_remote"
LOGIN_PATH = "/remote/login"
LOGOUT_PATH = "/remote/logout"
FORWARDING_HEADERS = (
    b"x-forwarded-for",
    b"x-forwarded-host",
    b"forwarded",
    b"tailscale-user-login",
)
MIN_PASSWORD_LENGTH = 12
MAX_FORM_BYTES = 4096

Scope = MutableMapping[str, Any]
Message = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]


class LoginLocked(Exception):
    """Too many wrong passwords; retry after the lockout."""


@dataclass
class RemoteAccess:
    """Password login and short-lived login cookies for tailnet visitors."""

    password: str
    origins: frozenset[str]
    ttl_seconds: float = 12 * 60 * 60
    max_sessions: int = 16
    max_failures: int = 5
    lockout_seconds: float = 60.0
    clock: Callable[[], float] = time.monotonic
    _sessions: dict[str, float] = field(default_factory=dict, init=False, repr=False)
    _failures: int = field(default=0, init=False, repr=False)
    _locked_until: float = field(default=0.0, init=False, repr=False)

    def __post_init__(self) -> None:
        if len(self.password) < MIN_PASSWORD_LENGTH:
            raise ValueError(
                f"SIRO_REMOTE_PASSWORD must contain at least {MIN_PASSWORD_LENGTH} characters"
            )
        if not self.origins:
            raise ValueError("SIRO_REMOTE_ORIGINS must list at least one https origin")
        for origin in self.origins:
            parts = urlsplit(origin)
            if (
                parts.scheme != "https"
                or not parts.hostname
                or parts.path not in ("", "/")
                or parts.query
                or parts.fragment
                or origin.endswith("/")
            ):
                raise ValueError(f"remote origin must look like https://host[:port]: {origin!r}")

    @classmethod
    def from_env(cls, environ: Mapping[str, str]) -> RemoteAccess | None:
        password = environ.get("SIRO_REMOTE_PASSWORD", "")
        origins_text = environ.get("SIRO_REMOTE_ORIGINS", "")
        if not password and not origins_text:
            return None
        if not password or not origins_text:
            raise ValueError("SIRO_REMOTE_PASSWORD and SIRO_REMOTE_ORIGINS must be set together")
        origins = frozenset(item.strip() for item in origins_text.split(",") if item.strip())
        return cls(password=password, origins=origins)

    @property
    def hostnames(self) -> frozenset[str]:
        return frozenset((urlsplit(origin).hostname or "").lower() for origin in self.origins)

    def login(self, password: str) -> str | None:
        now = self.clock()
        if now < self._locked_until:
            raise LoginLocked
        if not hmac.compare_digest(password.encode("utf-8"), self.password.encode("utf-8")):
            self._failures += 1
            if self._failures >= self.max_failures:
                self._failures = 0
                self._locked_until = now + self.lockout_seconds
            return None
        self._failures = 0
        self._prune(now)
        if len(self._sessions) >= self.max_sessions:
            oldest = min(self._sessions, key=self._sessions.__getitem__)
            del self._sessions[oldest]
        token = secrets.token_urlsafe(32)
        self._sessions[token] = now + self.ttl_seconds
        return token

    def valid(self, token: str | None) -> bool:
        if not token:
            return False
        expires = self._sessions.get(token)
        if expires is None:
            return False
        if self.clock() >= expires:
            del self._sessions[token]
            return False
        return True

    def logout(self, token: str | None) -> None:
        if token:
            self._sessions.pop(token, None)

    def _prune(self, now: float) -> None:
        for token in [t for t, expires in self._sessions.items() if now >= expires]:
            del self._sessions[token]


def _header(scope: Scope, name: bytes) -> str | None:
    for key, value in scope.get("headers", ()):
        if key == name:
            return bytes(value).decode("latin-1")
    return None


def _host_name(host: str | None) -> str:
    if not host:
        return ""
    if host.startswith("["):
        return host.split("]", 1)[0].lstrip("[").lower()
    return host.rsplit(":", 1)[0].lower()


def is_remote_request(scope: Scope, remote_hosts: frozenset[str] = frozenset()) -> bool:
    """True when the request came through a proxy (tailscale serve) instead of loopback."""

    names = {bytes(key) for key, _ in scope.get("headers", ())}
    if any(header in names for header in FORWARDING_HEADERS):
        return True
    host = _host_name(_header(scope, b"host"))
    return host.endswith(".ts.net") or host in remote_hosts


def _cookie(scope: Scope) -> str | None:
    raw = _header(scope, b"cookie")
    if not raw:
        return None
    jar: SimpleCookie = SimpleCookie()
    try:
        jar.load(raw)
    except Exception:
        return None
    morsel = jar.get(COOKIE_NAME)
    return None if morsel is None else morsel.value


def _login_page(message: str = "") -> bytes:
    notice = f'<p class="err" role="alert">{escape(message)}</p>' if message else ""
    return f"""<!DOCTYPE html>
<html lang="zh-Hant"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex"><title>Siro 遠端登入</title>
<style>body{{font-family:system-ui,sans-serif;max-width:22rem;margin:15vh auto;padding:0 1rem}}
input,button{{font-size:1rem;width:100%;padding:.6rem;margin:.4rem 0;box-sizing:border-box}}
.err{{color:#b00020}}</style></head>
<body><h1>Siro 遠端登入</h1>{notice}
<form method="post" action="{LOGIN_PATH}">
<label for="password">密碼</label>
<input id="password" name="password" type="password"
 autocomplete="current-password" required autofocus>
<button type="submit">登入</button></form></body></html>
""".encode()


async def _send_response(
    send: Send,
    status: int,
    body: bytes,
    *,
    content_type: bytes = b"text/plain; charset=utf-8",
    headers: list[tuple[bytes, bytes]] | None = None,
) -> None:
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", content_type),
                (b"cache-control", b"no-store"),
                (b"content-length", str(len(body)).encode()),
                *(headers or []),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


async def _read_body(receive: Receive) -> bytes | None:
    body = b""
    while True:
        message = await receive()
        if message["type"] != "http.request":
            return None
        body += bytes(message.get("body", b""))
        if len(body) > MAX_FORM_BYTES:
            return None
        if not message.get("more_body", False):
            return body


class RemoteAccessMiddleware:
    """ASGI gate: remote (proxied) visitors must log in; local requests pass unchanged."""

    def __init__(self, app: ASGIApp, remote_access: RemoteAccess | None) -> None:
        self.app = app
        self.remote_access = remote_access

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        access = self.remote_access
        hosts = access.hostnames if access is not None else frozenset()
        if not is_remote_request(scope, hosts):
            await self.app(scope, receive, send)
            return
        if access is None:
            await self._deny(scope, send, 403, b"remote access is not configured")
            return
        path = scope.get("path", "")
        if scope["type"] == "http" and path == LOGIN_PATH:
            await self._login(scope, receive, send, access)
            return
        if scope["type"] == "http" and path == LOGOUT_PATH:
            access.logout(_cookie(scope))
            await _send_response(
                send,
                303,
                b"",
                headers=[(b"location", LOGIN_PATH.encode()), (b"set-cookie", self._clear())],
            )
            return
        if access.valid(_cookie(scope)):
            await self.app(scope, receive, send)
            return
        if scope["type"] == "http" and scope.get("method") == "GET" and not path.startswith("/v1/"):
            await _send_response(send, 303, b"", headers=[(b"location", LOGIN_PATH.encode())])
            return
        await self._deny(scope, send, 401, b"remote login is required")

    @staticmethod
    async def _deny(scope: Scope, send: Send, status: int, reason: bytes) -> None:
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008, "reason": reason.decode()})
            return
        await _send_response(send, status, reason)

    @staticmethod
    def _cookie_header(token: str, max_age: int) -> bytes:
        return (
            f"{COOKIE_NAME}={token}; Path=/; Max-Age={max_age}; HttpOnly; Secure; SameSite=Strict"
        ).encode()

    def _clear(self) -> bytes:
        return self._cookie_header("", 0)

    async def _login(
        self, scope: Scope, receive: Receive, send: Send, access: RemoteAccess
    ) -> None:
        method = scope.get("method")
        if method == "GET":
            await _send_response(send, 200, _login_page(), content_type=b"text/html; charset=utf-8")
            return
        if method != "POST":
            await _send_response(send, 405, b"method not allowed")
            return
        if _header(scope, b"origin") not in access.origins:
            await _send_response(send, 403, b"origin is not allowed")
            return
        body = await _read_body(receive)
        if body is None:
            await _send_response(send, 413, b"login form is too large")
            return
        fields = parse_qs(body.decode("utf-8", "replace"), max_num_fields=4)
        password = (fields.get("password") or [""])[0]
        html = b"text/html; charset=utf-8"
        try:
            token = access.login(password)
        except LoginLocked:
            await _send_response(
                send,
                429,
                _login_page("嘗試太多次，請一分鐘後再試。"),  # noqa: RUF001, content_type=html
            )
            return
        if token is None:
            await _send_response(send, 401, _login_page("密碼不正確。"), content_type=html)
            return
        await _send_response(
            send,
            303,
            b"",
            headers=[
                (b"location", b"/"),
                (b"set-cookie", self._cookie_header(token, int(access.ttl_seconds))),
            ],
        )
