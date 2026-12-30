"""Gateway WebSocket hub, per-client single writer, session tokens, and shared state."""

from __future__ import annotations

import asyncio
import contextlib
import re
import secrets
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol
from uuid import uuid4

from starlette.types import ASGIApp, Message, Receive, Scope, Send


class JsonSocket(Protocol):
    async def send_json(self, data: object) -> None: ...

    async def close(self, code: int = 1000, reason: str | None = None) -> None: ...


class Esp32HttpEventHandler(Protocol):
    async def __call__(self, payload: bytes, *, now: datetime) -> None: ...


class _UncachedImprovementResponses:
    """Keep the explicit source-derived views uncached without owning work."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not (
            re.fullmatch(r"/v1/conversations/[^/]+/improvement-proposal", scope["path"])
            or scope["path"].startswith("/v1/goal-tasks/")
        ):
            await self.app(scope, receive, send)
            return

        async def uncached_send(message: Message) -> None:
            if message["type"] == "http.response.start":
                message = {
                    **message,
                    "headers": [
                        (key, value)
                        for key, value in message.get("headers", [])
                        if key.lower() != b"cache-control"
                    ]
                    + [(b"cache-control", b"no-store")],
                }
            await send(message)

        await self.app(scope, receive, uncached_send)


class SpeechSynthesizer(Protocol):
    async def render(self, text: str, *, rate: float, pitch: float, energy: float) -> bytes: ...


class SessionTokens:
    class CapacityExceeded(RuntimeError):
        """All retained session tokens are still valid."""

    def __init__(
        self,
        *,
        ttl_seconds: float = 300,
        max_tokens: int = 128,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if max_tokens < 1:
            raise ValueError("session token capacity must be positive")
        self._ttl = ttl_seconds
        self._max_tokens = max_tokens
        self._clock = clock
        self._tokens: dict[str, float] = {}

    def issue(self) -> tuple[str, float]:
        now = self._clock()
        self._tokens = {token: expiry for token, expiry in self._tokens.items() if expiry > now}
        if len(self._tokens) >= self._max_tokens:
            raise self.CapacityExceeded("session token capacity reached")
        token = secrets.token_urlsafe(32)
        expires_at = now + self._ttl
        self._tokens[token] = expires_at
        return token, self._ttl

    def valid(self, token: str) -> bool:
        expires_at = self._tokens.get(token)
        if expires_at is None:
            return False
        if self._clock() >= expires_at:
            self._tokens.pop(token, None)
            return False
        return True


@dataclass(slots=True)
class GatewayState:
    identity: dict[str, str] = field(
        default_factory=lambda: {"identity_id": "siro", "name": "SIRO"}
    )
    active_turns: dict[str, dict[str, str]] = field(default_factory=dict)
    health: dict[str, str] = field(default_factory=lambda: {"core": "healthy"})
    routes: dict[str, str] = field(
        default_factory=lambda: {"model": "local", "audio": "disabled", "body": "disabled"}
    )
    kill_switches: dict[str, bool] = field(
        default_factory=lambda: {"cloud": True, "tools": True, "microphone": True}
    )
    authorization_mode: str = "full"
    # Where a setting last came from ("env" or "ui"); anything absent is still its default.
    setting_sources: dict[str, str] = field(default_factory=dict)

    def snapshot(self) -> dict[str, object]:
        return {
            "type": "snapshot",
            "identity": dict(self.identity),
            "active_turns": dict(self.active_turns),
            "health": dict(self.health),
            "routes": dict(self.routes),
            "kill_switches": dict(self.kill_switches),
            "authorization_mode": self.authorization_mode,
        }


_RUN_PROGRESS_EVENTS = frozenset(
    {
        "assistant_retry_wait",
        "assistant_route_notice",
        "assistant_started",
        "assistant_delta",
        "affect_state",
        "agent_step",
        "tool_proposal",
        "tool_started",
        "tool_result",
    }
)


class ClientChannel:
    def __init__(
        self,
        client_id: str,
        socket: JsonSocket,
        *,
        urgent_capacity: int,
        normal_capacity: int,
        terminal_fencing: bool = False,
    ) -> None:
        self.client_id = client_id
        self.socket = socket
        self.urgent: asyncio.Queue[dict[str, object]] = asyncio.Queue(urgent_capacity)
        self.normal: asyncio.Queue[dict[str, object]] = asyncio.Queue(normal_capacity)
        self.writer: asyncio.Task[None] | None = None
        self.closed = False
        self.role = "web"
        self.terminal_fencing = terminal_fencing
        self._ended_streams: set[str] = set()
        self._ended_order: deque[str] = deque()
        self._fence_capacity = 5 * (urgent_capacity + normal_capacity) + 2

    def start(self) -> None:
        self.writer = asyncio.create_task(
            self._write_loop(), name=f"gateway-writer-{self.client_id}"
        )

    def enqueue(self, message: dict[str, object], *, urgent: bool = False) -> bool:
        queue = self.urgent if urgent else self.normal
        try:
            queue.put_nowait(message)
        except asyncio.QueueFull:
            return False
        return True

    async def stop(self, *, code: int = 1000, reason: str = "") -> None:
        if self.closed:
            return
        self.closed = True
        if self.writer is not None:
            self.writer.cancel()
            await asyncio.gather(self.writer, return_exceptions=True)
        # The peer may already be gone; cleanup remains idempotent.
        with contextlib.suppress(Exception):
            await self.socket.close(code=code, reason=reason or None)

    async def _write_loop(self) -> None:
        urgent_burst = 0
        while True:
            if not self.urgent.empty() and (urgent_burst < 4 or self.normal.empty()):
                message = await self.urgent.get()
                urgent_burst += 1
            elif not self.normal.empty():
                message = await self.normal.get()
                urgent_burst = 0
            else:
                urgent_get = asyncio.create_task(self.urgent.get())
                normal_get = asyncio.create_task(self.normal.get())
                done, pending = await asyncio.wait(
                    {urgent_get, normal_get}, return_when=asyncio.FIRST_COMPLETED
                )
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
                if urgent_get in done and normal_get in done:
                    # Both gets may complete in the same loop tick. Preserve the
                    # normal item instead of silently dropping it.
                    self.normal.put_nowait(normal_get.result())
                    selected = urgent_get
                else:
                    selected = done.pop()
                message = selected.result()
                urgent_burst = 1 if selected is urgent_get else 0
            stream_id = message.get("stream_id")
            kind = message.get("type")
            if (
                self.terminal_fencing
                and isinstance(stream_id, str)
                and stream_id in self._ended_streams
                and (kind in _RUN_PROGRESS_EVENTS or kind == "assistant_terminal")
            ):
                continue
            await self.socket.send_json(message)
            # Only this writer sends frames: after this await, no later frame from
            # this stream may resurrect it, regardless of queue arbitration.
            if (
                self.terminal_fencing
                and isinstance(stream_id, str)
                and kind == "assistant_terminal"
            ):
                self._ended_streams.add(stream_id)
                self._ended_order.append(stream_id)
                if len(self._ended_order) > self._fence_capacity:
                    self._ended_streams.discard(self._ended_order.popleft())


class GatewayHub:
    def __init__(self, *, urgent_capacity: int = 32, normal_capacity: int = 256) -> None:
        self._urgent_capacity = urgent_capacity
        self._normal_capacity = normal_capacity
        self._clients: dict[str, ClientChannel] = {}
        self._closing_tasks: set[asyncio.Task[None]] = set()
        self._terminal_fencing = False
        self._proposal_streams: dict[str, str] = {}
        from siro.eventlog import ensure_runtime

        ensure_runtime()

    def enable_terminal_fencing(self) -> None:
        self._terminal_fencing = True
        for channel in self._clients.values():
            channel.terminal_fencing = True

    @property
    def client_count(self) -> int:
        return len(self._clients)

    async def connect(self, socket: JsonSocket, snapshot: dict[str, object]) -> ClientChannel:
        channel = ClientChannel(
            str(uuid4()),
            socket,
            urgent_capacity=self._urgent_capacity,
            normal_capacity=self._normal_capacity,
            terminal_fencing=self._terminal_fencing,
        )
        self._clients[channel.client_id] = channel
        channel.start()
        channel.enqueue(snapshot, urgent=True)
        return channel

    async def disconnect(self, channel: ClientChannel) -> None:
        self._clients.pop(channel.client_id, None)
        await channel.stop()
        if channel.role == "pet":
            await self.announce_speech_owner()

    @property
    def speech_owner(self) -> str:
        """Only one client plays TTS: the desktop pet when connected, else the web page."""
        return "pet" if any(c.role == "pet" for c in self._clients.values()) else "web"

    async def set_role(self, channel: ClientChannel, role: object) -> None:
        channel.role = "pet" if role == "pet" else "web"
        if channel.role == "pet":
            await self.announce_speech_owner()
        elif self.speech_owner == "pet":
            # Web is the default owner; only tell a web client when the pet holds speech.
            channel.enqueue({"type": "speech_owner", "owner": "pet"}, urgent=True)

    async def announce_speech_owner(self) -> None:
        await self.broadcast({"type": "speech_owner", "owner": self.speech_owner}, urgent=True)

    async def broadcast(self, message: dict[str, object], *, urgent: bool = False) -> None:
        from siro.eventlog import emit

        session = message.get("session_id")
        emit(
            f"presentation.{message.get('type', 'unknown')}.v1",
            "gateway.hub",
            dict(message),
            session_id=session if isinstance(session, str) else None,
        )
        if self._terminal_fencing:
            stream_id, proposal_id = message.get("stream_id"), message.get("proposal_id")
            if not isinstance(stream_id, str) and isinstance(proposal_id, str):
                stream_id = self._proposal_streams.get(proposal_id)
                if stream_id is not None:
                    message = {**message, "stream_id": stream_id}
            if isinstance(stream_id, str):
                if message.get("type") == "tool_proposal" and isinstance(proposal_id, str):
                    self._proposal_streams[proposal_id] = stream_id
                elif message.get("type") == "assistant_terminal":
                    self._proposal_streams = {
                        key: value
                        for key, value in self._proposal_streams.items()
                        if value != stream_id
                    }
        overflowed: list[ClientChannel] = []
        for channel in tuple(self._clients.values()):
            if not channel.enqueue(message, urgent=urgent):
                self._clients.pop(channel.client_id, None)
                overflowed.append(channel)
        for channel in overflowed:
            task = asyncio.create_task(
                channel.stop(code=1013, reason="client queue capacity exceeded")
            )
            self._closing_tasks.add(task)
            task.add_done_callback(self._closing_tasks.discard)

    async def shutdown(self) -> None:
        channels = tuple(self._clients.values())
        self._clients.clear()
        await asyncio.gather(
            *(channel.stop(code=1012, reason="service shutdown") for channel in channels),
            return_exceptions=True,
        )
        if self._closing_tasks:
            await asyncio.gather(*self._closing_tasks, return_exceptions=True)
