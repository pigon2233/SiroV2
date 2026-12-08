"""Authenticated loopback HTTP/WebSocket presentation gateway."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import secrets
import time
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from functools import partial
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path
from typing import Any, Literal, Protocol, cast
from urllib.parse import urlsplit
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import httpx
from fastapi import (
    APIRouter,
    FastAPI,
    Header,
    HTTPException,
    Query,
    Request,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from siro.adapters.body.assets import verified_vrm_model
from siro.adapters.body.web import WebSocketBodyTransport
from siro.adapters.vision import PixelScreenAnalyzer
from siro.agenda.core import Agenda
from siro.agenda.core import enabled as agenda_enabled
from siro.agenda.http import build_router as agenda_router_for
from siro.brain import service as brain_service
from siro.config import ProactivitySettings
from siro.contracts.events import Priority, Privacy, UserTextEvent, UserTextPayload
from siro.core.consolidation import Consolidator
from siro.core.memory import Memory, MemoryService
from siro.core.profile import ProfileEntry, ProfileService
from siro.core.releases import ReleaseLaunchError, VerifiedRelease
from siro.core.sensor_reactions import (
    BRIGHT_LUX,
    DARK_LUX,
    SensorReactions,
    parse_quiet_hours,
)
from siro.evolve.http import router_from_env as evolve_router_from_env
from siro.persistence.affect import SQLiteAffectRepository
from siro.persistence.consolidation import SQLiteConsolidationRepository
from siro.persistence.profile import SQLiteProfileSource
from siro.ports.models import ToolCall
from siro.self_versions.http import router_from_env as self_versions_router_from_env
from siro.services.activity.monitor import ActivityMonitor
from siro.services.agent.addressee import claude_classifier as addressee_classifier
from siro.services.agent.auto_plan import claude_classifier
from siro.services.agent.coordinator import Coordinator
from siro.services.agent.daily_recap import BedtimeTrigger
from siro.services.agent.goal_tasks import GoalTaskError, ReadTaskOwner
from siro.services.agent.home import judge_home, last_chat_at
from siro.services.agent.interests import InterestPicker, SelfActivityScheduler
from siro.services.agent.memory_curator import MemoryCurationDryRun
from siro.services.agent.node_health import NodeHealthWatcher
from siro.services.agent.organization import MemoryOrganizer
from siro.services.agent.planning_adapters import (
    ClaudePlannerModel,
    OrchestratorToolPort,
    planner_enabled,
)
from siro.services.agent.profile_auto import ProfileAuto
from siro.services.agent.reflection import Reflection
from siro.services.agent.reminders import ReminderService, reminders_enabled
from siro.services.agent.routine import RoutineWatcher
from siro.services.agent.runs import SQLiteAgentRunRepository
from siro.services.agent.scene import detect_scene
from siro.services.agent.self_activity import SelfActivityOwner
from siro.services.agent.self_notes import SelfNotes, brief_text, remember_note, share_text
from siro.services.audio.protocol import (
    AudioFrame,
    AudioMetadata,
    AudioRingBuffer,
    PlaybackOwnership,
)
from siro.services.audio.stt import SpeechToText, Transcript
from siro.services.audio.tts import (
    EdgeNeuralTTS,
    KokoroLocalTTS,
    QwenReferenceTTS,
    QwenVoiceProfile,
    plan_speech,
)
from siro.services.computer_use import tool as computer_tool
from siro.services.computer_use.http import router_from_env as computer_router_from_env
from siro.services.computer_use.http import shared_runs as computer_shared_runs
from siro.services.context.windows_providers import (
    AppObserver,
    powershell_runner,
    screen_capture,
)
from siro.services.context.work_context import (
    AppSnapshot,
    ScopeStore,
    ScreenObserver,
    WorkContext,
)
from siro.services.devices.ota import OtaManifest, build_manifest
from siro.services.hands import tool as hands_tool
from siro.services.presentation.desktop_settings import (
    load_desktop_settings,
    save_desktop_settings,
)
from siro.services.presentation.system_stats import read_system_stats
from siro.services.presentation.tool_catalog import build_tool_catalog, tool_readiness
from siro.services.tools.claude import (
    CLAUDE_DEFINITION,
    CLAUDE_TOOL,
    ask_claude,
    claude_model,
    claude_ready,
)
from siro.services.tools.execution import (
    ExecutionCancelled,
    ExecutionCleanupError,
    ExecutionContext,
)
from siro.services.tools.orchestrator import (
    DEFAULT_MODEL_TOOLS,
    ProposalState,
    ToolExecutor,
    ToolOrchestrator,
    ToolProposal,
)
from siro.services.tools.skill_activation import SkillActivationError, SkillActivationOwner
from siro.services.tools.skill_candidates import (
    SkillCandidateBusy,
    SkillCandidateClosed,
    SkillCandidatePreparer,
)
from siro.services.tools.web_search import WEB_SEARCH_DEFINITION, WEB_SEARCH_TOOL, WebSearch
from siro.services.tools.workspace import WorkspaceRuntime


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


class MemoryConfirmBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    keep: bool


class CurationModeBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["dry-run", "apply"]


class TurnInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1, max_length=32_768)
    input_mode: Literal["text", "speech"] = "text"


class GoalPathsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    paths: tuple[str, ...] = Field(min_length=1, max_length=5)


class GoalRevisionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: int = Field(ge=1, strict=True)


class CancelInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str = Field(default="user", min_length=1, max_length=512)


class SelfActivityPauseInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    paused: bool


class WorkContextScopeInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    app_metadata: bool | None = None
    screen: bool | None = None


class WorkContextSharedInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1, max_length=200)
    ttl_minutes: int = Field(default=240, ge=1, le=720)


class WorkContextAppInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    app_name: str = Field(min_length=1, max_length=128)
    window_title: str = Field(default="", max_length=512)
    locked: bool = False
    fullscreen: bool = False
    focus_mode: bool = False


class DesktopPositionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    x: int = Field(ge=-20000, le=20000)
    y: int = Field(ge=-20000, le=20000)


class DesktopSettingsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    gpu: bool
    position: DesktopPositionInput | None = None


class KillSwitchInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool


class MemoryCorrectionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1, max_length=32_768)
    reason: str = Field(default="owner correction", min_length=1, max_length=512)


class SpeechInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1, max_length=4_000)
    rate: float = Field(default=1.0, ge=0.5, le=2.0)
    pitch: float = Field(default=0.0, ge=-1.0, le=1.0)
    energy: float = Field(default=0.5, ge=0.0, le=1.0)


class SpeechPlanInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1, max_length=16_000)


class ToolApprovalInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    approved: bool


class SkillCandidateInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    capability: str = Field(strict=True, min_length=1, max_length=128)


class SkillActivationInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    package_hash: str = Field(
        strict=True,
        min_length=86,
        max_length=86,
        pattern=r"^siro-skill-package-v1:[0-9a-f]{64}$",
    )


class SkillInstallInput(SkillActivationInput):
    review_id: str = Field(
        strict=True,
        min_length=36,
        max_length=36,
        pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    )


_URL = re.compile(r"https?://[^\s<>]+")
_APPLICATION_ALIASES = {
    "firefox": ("firefox", "火狐"),
    "files": ("檔案", "文件", "files", "nautilus"),
    "terminal": ("終端機", "終端", "terminal", "ptyxis"),
    "settings": ("設定", "settings"),
    "calculator": ("計算機", "calculator"),
    "text-editor": ("文字編輯器", "記事本", "text editor"),
    "chrome": ("chrome", "google瀏覽器", "google chrome"),
    "vscode": ("vscode", "visual studio code", "code編輯器"),
}


def _browser_request(text: str) -> str | None:
    match = _URL.search(text)
    intents = ("開啟", "打開", "前往", "瀏覽", "read", "open")
    if match is None or not any(word in text.lower() for word in intents):
        return None
    return match.group(0).rstrip("。！？,.!?)）")  # noqa: RUF001


def _application_request(text: str) -> str | None:
    normalized = "".join(text.lower().split())
    intents = ("開啟", "打開", "啟動", "open", "launch", "start")
    if not any(word in normalized for word in intents):
        return None
    for application, aliases in _APPLICATION_ALIASES.items():
        if any("".join(alias.split()) in normalized for alias in aliases):
            return application
    return None


def _proposal_json(proposal: ToolProposal) -> dict[str, object]:
    return {
        "proposal_id": proposal.proposal_id,
        "session_id": proposal.session_id,
        "call_id": proposal.call_id,
        "capability": proposal.capability,
        "arguments": proposal.arguments,
        "risk": proposal.risk,
        "status": proposal.state.value,
    }


def _memory_json(memory: Memory) -> dict[str, object]:
    return {
        "memory_id": str(memory.memory_id),
        "identity_id": memory.identity_id,
        "person_id": memory.person_id,
        "kind": memory.kind,
        "text": memory.text,
        "confidence": memory.confidence,
        "status": memory.status,
        "revision": memory.revision,
        "valid_from": memory.created_at.isoformat(),
        "valid_to": memory.valid_to.isoformat() if memory.valid_to else None,
        "source_event_ids": [str(value) for value in memory.source_event_ids],
    }


def _profile_json(entry: ProfileEntry, message: UserTextEvent | None) -> dict[str, object]:
    return {
        "memory_id": str(entry.memory_id),
        "category": entry.category,
        "text": entry.text,
        "quote": entry.quote,
        "source_event_id": str(entry.source_event_id),
        "occurred_at": entry.occurred_at.isoformat(),
        "message_text": message.payload.text if message else None,
        "message_at": message.occurred_at.isoformat() if message else None,
    }


TurnHandler = Callable[[str, str, str], Awaitable[None]]
CancelHandler = Callable[[str, str], Awaitable[None]]
BodyTouchHandler = Callable[[str, int], Awaitable[None]]
MemoryCorrectionHandler = Callable[[UserTextEvent, Memory], Awaitable[None]]
ToolResultHandler = Callable[[ToolProposal], Awaitable[None]]
BrowserToolHandler = Callable[[str], Awaitable[dict[str, str]]]
ApplicationToolHandler = Callable[[str], Awaitable[dict[str, str]]]


async def _ignore_turn(_session_id: str, _text: str, _input_mode: str) -> None:
    return None


async def _ignore_cancel(_turn_id: str, _reason: str) -> None:
    return None


async def _ignore_touch(_kind: str, _count: int) -> None:
    return None


_TOUCH_KINDS = frozenset({"pat", "poke", "carry"})


def _body_touch(message: object) -> tuple[str, int] | None:
    """A renderer's touch report (pat, pokes, carried), exactly as specified, or None."""

    if not isinstance(message, dict) or set(message) != {"v", "type", "kind", "count"}:
        return None
    kind, count = message["kind"], message["count"]
    if type(message["v"]) is not int or message["v"] != 1 or message["type"] != "body.touch":
        return None
    if kind not in _TOUCH_KINDS or type(count) is not int or not 1 <= count <= 50:
        return None
    return kind, count


def _log_touch_failure(task: asyncio.Task[None]) -> None:
    if not task.cancelled() and task.exception() is not None:
        logging.getLogger(__name__).warning(
            "touch reply failed: %s", type(task.exception()).__name__
        )


async def _ignore_memory_correction(_source: UserTextEvent, _memory: Memory) -> None:
    return None


async def _ignore_tool_result(_proposal: ToolProposal) -> None:
    return None


def vrm_renderer_from_env(environ: Mapping[str, str]) -> tuple[Path | None, Path | None]:
    """Resolve the optional VRM renderer; both variables are required together."""

    dist_text = environ.get("SIRO_VRM_DIST")
    manifest_text = environ.get("SIRO_VRM_MODEL_MANIFEST")
    if not dist_text and not manifest_text:
        return None, None
    if not dist_text or not manifest_text:
        raise ValueError("SIRO_VRM_DIST and SIRO_VRM_MODEL_MANIFEST must be set together")
    dist = Path(dist_text).resolve()
    if not (dist / "index.html").is_file():
        raise ValueError("SIRO_VRM_DIST does not contain a prepared renderer index.html")
    return dist, verified_vrm_model(Path(manifest_text).resolve())


def create_app(
    *,
    allowed_origins: set[str] | None = None,
    state: GatewayState | None = None,
    hub: GatewayHub | None = None,
    tokens: SessionTokens | None = None,
    body_transport: WebSocketBodyTransport | None = None,
    memory_service: MemoryService | None = None,
    playback_ownership: PlaybackOwnership | None = None,
    speech_to_text: SpeechToText | None = None,
    fallback_speech_to_text: SpeechToText | None = None,
    text_to_speech: SpeechSynthesizer | None = None,
    live2d_dist: Path | None = None,
    vrm_dist: Path | None = None,
    vrm_model: Path | None = None,
    on_turn: TurnHandler = _ignore_turn,
    on_cancel: CancelHandler = _ignore_cancel,
    on_body_touch: BodyTouchHandler = _ignore_touch,
    on_memory_correction: MemoryCorrectionHandler = _ignore_memory_correction,
    on_tool_result: ToolResultHandler = _ignore_tool_result,
    on_browser_tool: BrowserToolHandler | None = None,
    on_application_tool: ApplicationToolHandler | None = None,
    tool_orchestrator: ToolOrchestrator | None = None,
    legacy_shortcuts: bool = False,
    runtime_profile: str = "legacy",
    configuration_source: str = "injected",
    on_startup: Callable[[], Awaitable[None]] | None = None,
    on_shutdown: Callable[[], Awaitable[None]] | None = None,
    on_recovery: Callable[[str], Awaitable[dict[str, object] | None]] | None = None,
    on_activity_snapshot: Callable[[int], Awaitable[dict[str, object]]] | None = None,
    on_activity_changes: Callable[[int, int], Awaitable[dict[str, object]]] | None = None,
    on_activity_stop: Callable[[str], Awaitable[dict[str, object]]] | None = None,
    self_activity: SelfActivityOwner | None = None,
    work_context: WorkContext | None = None,
    self_notes: SelfNotes | None = None,
    on_share_note: Callable[[str, str], Awaitable[None]] | None = None,
    on_improvement_proposal: Callable[[str], Awaitable[dict[str, object]]] | None = None,
    feature_status: Callable[[], dict[str, object]] | None = None,
    memory_organizer: MemoryOrganizer | None = None,
    memory_curation: MemoryCurationDryRun | None = None,
    reflection: Reflection | None = None,
    on_memory_confirm: Callable[[str, bool], Awaitable[dict[str, object]]] | None = None,
    workspace_service: WorkspaceRuntime | None = None,
    on_memory_invalidated: Callable[[], Awaitable[None]] | None = None,
    skill_candidates: SkillCandidatePreparer | None = None,
    skill_activation: SkillActivationOwner | None = None,
    verified_release: VerifiedRelease | None = None,
    read_task_owner: ReadTaskOwner | None = None,
    desktop_settings_path: Path | None = None,
    on_esp32_http_event: Esp32HttpEventHandler | None = None,
    on_esp32_http_state: Callable[[], Awaitable[dict[str, Any]]] | None = None,
    on_esp32_mqtt_state: Callable[[], Awaitable[dict[str, Any]]] | None = None,
    esp32_relay_token: str | None = None,
    esp32_ota_image: Path | None = None,
    esp32_ota_version: str | None = None,
    profile_service: ProfileService | None = None,
    profile_source: SQLiteProfileSource | None = None,
    profile_auto: ProfileAuto | None = None,
    on_recap: Callable[[], Awaitable[str]] | None = None,
    computer_router: APIRouter | None = None,
    self_versions_router: APIRouter | None = None,
    evolve_router: APIRouter | None = None,
    agenda_router: APIRouter | None = None,
    brain_router: APIRouter | None = None,
) -> FastAPI:
    if (vrm_dist is None) != (vrm_model is None):
        raise ValueError("vrm_dist and vrm_model must be configured together")
    if esp32_relay_token is not None and len(esp32_relay_token) < 32:
        raise ValueError("ESP32 relay token must contain at least 32 characters")
    allowed = allowed_origins or {"http://127.0.0.1:8000", "http://localhost:8000"}
    gateway_state = state or GatewayState()
    gateway_hub = hub or GatewayHub()
    session_tokens = tokens or SessionTokens()
    renderer_transport = body_transport or WebSocketBodyTransport()
    audio_owners = playback_ownership or PlaybackOwnership()
    candidate_owner = skill_candidates if runtime_profile == "candidate" else None
    activation_owner = skill_activation if runtime_profile == "candidate" else None
    release_started = False
    background_curation: set[asyncio.Task[int]] = set()
    background_reflection: set[asyncio.Task[dict[str, object]]] = set()
    goal_owner = read_task_owner if runtime_profile == "candidate" else None

    def candidate_metadata() -> dict[str, object]:
        return {
            "available": candidate_owner is not None and gateway_state.kill_switches["tools"],
            "busy": candidate_owner is not None and candidate_owner.busy,
            "profile": "markdown-checklist-v1",
            "authorizes_execution": False,
        }

    def current_snapshot() -> dict[str, object]:
        return {
            **gateway_state.snapshot(),
            "runtime_profile": runtime_profile,
            "skill_candidates": candidate_metadata(),
            "skill_activation": activation_metadata(),
        }

    def activation_metadata() -> dict[str, object]:
        if activation_owner is not None:
            return activation_owner.snapshot()
        return {
            "available": False,
            "installed": False,
            "enabled": False,
            "package_hash": None,
            "profile": "markdown-checklist-v1",
            "capability": "text.checklist.parse",
            "authorizes_execution": False,
            "busy": False,
        }

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        nonlocal release_started
        speech_warmup: asyncio.Task[None] | None = None
        tts_warmup: asyncio.Task[None] | None = None
        try:
            if on_startup is not None:
                await on_startup()
            if goal_owner is not None:
                await goal_owner.start()
            if activation_owner is not None:
                await activation_owner.initialize()
                if not gateway_state.kill_switches["tools"]:
                    await activation_owner.suspend()
            release_started = True
            warm = getattr(speech_to_text, "warm", None)
            speech_warmup = asyncio.create_task(warm()) if callable(warm) else None
            tts_warm = getattr(text_to_speech, "warm", None)
            if callable(tts_warm) and os.environ.get("SIRO_TTS_WARM", "1") != "0":
                tts_warmup = asyncio.create_task(tts_warm())
            yield
        finally:
            release_started = False
            gateway_state.health["core"] = "draining"
            for turn in gateway_state.active_turns.values():
                turn["state"] = "interrupted_shutdown"
                with contextlib.suppress(Exception):
                    await on_cancel(turn["turn_id"], "service shutdown")
            try:
                try:
                    if goal_owner is not None:
                        await goal_owner.close()
                finally:
                    if candidate_owner is not None:
                        await candidate_owner.close()
            finally:
                try:
                    if activation_owner is not None:
                        await activation_owner.close()
                finally:
                    try:
                        if on_shutdown is not None:
                            await on_shutdown()
                    finally:
                        try:
                            close_tts = getattr(text_to_speech, "close", None)
                            if callable(close_tts):  # Qwen worker, or Melo + its fallback
                                await close_tts()
                        finally:
                            try:
                                for warmup in (speech_warmup, tts_warmup):
                                    if warmup is not None:
                                        warmup.cancel()
                                        await asyncio.gather(warmup, return_exceptions=True)
                                for recognizer_owner in (speech_to_text, fallback_speech_to_text):
                                    close = getattr(recognizer_owner, "close", None)
                                    if callable(close):
                                        await close()
                            finally:
                                await gateway_hub.shutdown()

    app = FastAPI(title="SIRO Presentation Gateway", lifespan=lifespan)
    if computer_router is not None:
        app.include_router(computer_router)
    if self_versions_router is not None:
        app.include_router(self_versions_router)
    if evolve_router is not None:
        app.include_router(evolve_router)
    if agenda_router is not None:
        app.include_router(agenda_router)
    if brain_router is not None:
        app.include_router(brain_router)
    app.state.gateway_hub = gateway_hub
    app.state.body_transport = renderer_transport

    app.add_middleware(_UncachedImprovementResponses)

    def require_origin(origin: str | None) -> None:
        if origin not in allowed:
            raise HTTPException(status_code=403, detail="origin is not allowed")

    def require_token(authorization: str | None) -> None:
        prefix = "Bearer "
        if authorization is None or not authorization.startswith(prefix):
            raise HTTPException(status_code=401, detail="session token is required")
        if not session_tokens.valid(authorization.removeprefix(prefix)):
            raise HTTPException(status_code=401, detail="session token is invalid or expired")

    desktop_renderer: WebSocket | None = None

    def render_index(*, controls: bool = False) -> HTMLResponse:
        path = Path(__file__).with_name("static") / "index.html"
        html = path.read_text(encoding="utf-8")
        if vrm_dist is not None:
            renderer_path = "/vrm/"
            renderer_status = "VRM 角色載入中…"
        elif live2d_dist is not None:
            renderer_path = "/live2d/"
            renderer_status = "Live2D 載入中…"
        else:
            renderer_path = "/body"
            renderer_status = "目前是替身 renderer。尚未載入 Cubism 模型。"
        setup_notices = []
        if gateway_state.routes.get("model") == "offline":
            setup_notices.append("目前是離線示範。未連接正式對話模型。回覆來自固定示範規則。")
        if live2d_dist is None and vrm_dist is None:
            setup_notices.append("角色目前顯示替身。尚未載入 Live2D。")
        if setup_notices:
            setup_notices.append("請使用 scripts/start-runtime-product 啟動正式產品入口。")
        if controls or desktop_renderer is not None:
            renderer_path = "about:blank"
            renderer_status = "角色目前在獨立桌寵視窗"
            html = html.replace("<body>", '<body class="siro-control">')
        return HTMLResponse(
            html.replace("__SIRO_RENDERER_PATH__", renderer_path)
            .replace("__SIRO_RENDERER_STATUS__", renderer_status)
            .replace("__SIRO_SETUP_NOTICE_HIDDEN__", "" if setup_notices else "hidden")
            .replace("__SIRO_SETUP_NOTICE__", " ".join(setup_notices))
        )

    @app.get("/", response_class=HTMLResponse)
    async def index(request: Request) -> HTMLResponse:
        return render_index(controls=request.query_params.get("view") == "control")

    def render_pet() -> HTMLResponse:
        if vrm_dist is not None:
            renderer_path = "/vrm/?presentation=desktop"
        elif live2d_dist is not None:
            renderer_path = "/live2d/?presentation=desktop"
        else:
            raise HTTPException(status_code=503, detail="desktop requires prepared Live2D")
        page = Path(__file__).with_name("static") / "pet.html"
        html = page.read_text(encoding="utf-8")
        return HTMLResponse(html.replace("__SIRO_RENDERER_PATH__", renderer_path))

    @app.get("/desktop", response_class=HTMLResponse)
    async def desktop_index() -> HTMLResponse:
        # The pet is its own page. The console stays at / and /?view=control.
        return render_pet()

    def pet_asset(name: str, media_type: str) -> Response:
        asset = Path(__file__).with_name("static") / name
        return Response(asset.read_text(encoding="utf-8"), media_type=media_type)

    @app.get("/static/pet.css")
    async def pet_styles() -> Response:
        return pet_asset("pet.css", "text/css")

    @app.get("/static/pet.js")
    async def pet_script() -> Response:
        return pet_asset("pet.js", "application/javascript")

    @app.get("/body", response_class=HTMLResponse)
    async def body_page() -> HTMLResponse:
        path = Path(__file__).with_name("static") / "body.html"
        return HTMLResponse(path.read_text(encoding="utf-8"))

    @app.get("/audio-field-test", response_class=HTMLResponse)
    async def audio_field_test() -> HTMLResponse:
        path = Path(__file__).with_name("static") / "audio-field-test.html"
        return HTMLResponse(path.read_text(encoding="utf-8"))

    @app.get("/health/live")
    async def live() -> dict[str, str]:
        return {"state": "alive"}

    @app.get("/health/ready")
    async def ready() -> dict[str, object]:
        health = gateway_state.health.get("core", "unavailable")
        if verified_release is None:
            return {"state": health}
        if not release_started:
            return {"state": "starting" if health == "healthy" else health}
        return {
            "state": health,
            "release": {
                "version": verified_release.version,
                "source_sha256": verified_release.source_sha256,
            },
        }

    @app.post("/v1/devices/esp32/events")
    async def esp32_http_event(request: Request) -> dict[str, bool]:
        if on_esp32_http_event is None or esp32_relay_token is None:
            raise HTTPException(status_code=503, detail="ESP32 HTTP ingress is disabled")
        if request.client is None or request.client.host != "127.0.0.1":
            raise HTTPException(status_code=403, detail="ESP32 relay must use loopback")
        presented = request.headers.get("X-SIRO-ESP32-Relay-Token", "")
        if not secrets.compare_digest(presented, esp32_relay_token):
            raise HTTPException(status_code=401, detail="ESP32 relay token is invalid")
        if request.headers.get("content-type", "").split(";", 1)[0].lower() != "application/json":
            raise HTTPException(status_code=415, detail="JSON content type is required")
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > 4096:
                raise HTTPException(status_code=413, detail="ESP32 event is too large")
            body.extend(chunk)
        try:
            await on_esp32_http_event(bytes(body), now=datetime.now(UTC))
        except ValueError as error:
            raise HTTPException(status_code=400, detail="invalid ESP32 event") from error
        except KeyError as error:
            raise HTTPException(status_code=503, detail="ESP32 device is unavailable") from error
        return {"accepted": True}

    @app.post("/v1/recap")
    async def daily_recap(
        request: Request, authorization: str | None = Header(default=None)
    ) -> dict[str, str]:
        """Bedtime recap trigger: session token, or the loopback ESP32 relay token."""
        presented = request.headers.get("X-SIRO-ESP32-Relay-Token", "")
        relay_ok = (
            esp32_relay_token is not None
            and request.client is not None
            and request.client.host == "127.0.0.1"
            and secrets.compare_digest(presented, esp32_relay_token)
        )
        if not relay_ok:
            require_token(authorization)
        if on_recap is None:
            raise HTTPException(status_code=503, detail="daily recap is unavailable")
        return {"text": await on_recap()}

    def ota_manifest(request: Request) -> tuple[OtaManifest, Path]:
        """Loopback + relay token, like the event ingress; the relay forwards to the node."""
        if esp32_relay_token is None or esp32_ota_image is None or esp32_ota_version is None:
            raise HTTPException(status_code=503, detail="ESP32 OTA is disabled")
        if request.client is None or request.client.host != "127.0.0.1":
            raise HTTPException(status_code=403, detail="ESP32 relay must use loopback")
        presented = request.headers.get("X-SIRO-ESP32-Relay-Token", "")
        if not secrets.compare_digest(presented, esp32_relay_token):
            raise HTTPException(status_code=401, detail="ESP32 relay token is invalid")
        try:
            return build_manifest(esp32_ota_image, esp32_ota_version), esp32_ota_image
        except (OSError, ValueError) as error:
            raise HTTPException(status_code=503, detail="ESP32 OTA image is unavailable") from error

    @app.get("/v1/devices/esp32/ota/manifest")
    async def esp32_ota_manifest(request: Request) -> dict[str, object]:
        return ota_manifest(request)[0].as_json()

    @app.get("/v1/devices/esp32/ota/firmware")
    async def esp32_ota_firmware(request: Request) -> Response:
        manifest, image = ota_manifest(request)
        return Response(
            image.read_bytes(),
            media_type="application/octet-stream",
            headers={"X-SIRO-Firmware-SHA256": manifest.sha256},
        )

    @app.get("/v1/devices/esp32/state")
    async def esp32_http_state(
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        require_token(authorization)
        if on_esp32_http_state is None and on_esp32_mqtt_state is None:
            raise HTTPException(status_code=503, detail="ESP32 HTTP ingress is disabled")
        state: dict[str, Any] = {} if on_esp32_http_state is None else await on_esp32_http_state()
        if on_esp32_mqtt_state is not None:
            state["mqtt"] = await on_esp32_mqtt_state()
        return state

    @app.get("/v1/system/stats")
    async def system_stats(authorization: str | None = Header(default=None)) -> dict[str, object]:
        require_token(authorization)
        data_dir = os.environ.get("SIRO_DATA_DIR")
        return await asyncio.to_thread(read_system_stats, Path(data_dir) if data_dir else None)

    @app.post("/v1/session")
    async def issue_session(request: Request) -> dict[str, object]:
        require_origin(request.headers.get("origin"))
        if request.client is None or request.client.host not in {"127.0.0.1", "testclient"}:
            raise HTTPException(status_code=403, detail="session bootstrap is loopback only")
        try:
            token, ttl = session_tokens.issue()
        except SessionTokens.CapacityExceeded as error:
            raise HTTPException(status_code=429, detail="too many active sessions") from error
        return {"token": token, "expires_in_seconds": ttl}

    @app.post("/v1/audio/transcriptions")
    async def transcribe_audio(
        request: Request,
        language: str | None = Query(default="zh"),
        authorization: str | None = Header(default=None),
    ) -> dict[str, object]:
        require_origin(request.headers.get("origin"))
        require_token(authorization)
        if not gateway_state.kill_switches.get("microphone", False):
            raise HTTPException(status_code=403, detail="microphone is disabled")
        if speech_to_text is None:
            raise HTTPException(status_code=503, detail="speech recognition is unavailable")
        recognizer: SpeechToText = speech_to_text
        cloud_active = [bool(getattr(recognizer, "is_cloud", False))]

        def recognition_allowed() -> bool:
            return gateway_state.kill_switches.get("microphone", False) and (
                not cloud_active[0] or gateway_state.kill_switches.get("cloud", False)
            )

        if cloud_active[0] and not gateway_state.kill_switches.get("cloud", False):
            if fallback_speech_to_text is None:
                raise HTTPException(status_code=403, detail="cloud speech recognition is disabled")
            recognizer = fallback_speech_to_text
            cloud_active[0] = False
        audio = await request.body()
        if not audio or len(audio) > 10 * 1024 * 1024:
            raise HTTPException(status_code=413, detail="audio must be between 1 byte and 10 MiB")
        recognition_finished = asyncio.Event()

        async def input_closed() -> int:
            while not recognition_finished.is_set() and recognition_allowed():
                if await request.is_disconnected():
                    return 499
                await asyncio.sleep(0.05)
            return 403

        fell_back = [False]

        async def recognize() -> Transcript:
            if not cloud_active[0]:
                return await recognizer.transcribe(audio, language=language)
            try:
                return await recognizer.transcribe(audio, language=language)
            except Exception as error:
                logging.getLogger(__name__).warning(
                    "cloud speech recognition failed: %s", type(error).__name__
                )
                if fallback_speech_to_text is None:
                    if isinstance(error, httpx.TransportError):
                        return await recognizer.transcribe(audio, language=language)
                    raise
                cloud_active[0] = False
                fell_back[0] = True
                return await fallback_speech_to_text.transcribe(audio, language=language)

        transcription = asyncio.create_task(recognize())
        disconnected = asyncio.create_task(input_closed())
        try:
            done, _ = await asyncio.wait(
                (transcription, disconnected), return_when=asyncio.FIRST_COMPLETED
            )
            if disconnected in done:
                raise HTTPException(status_code=disconnected.result(), detail="capture cancelled")
            transcript = transcription.result()
            if not recognition_allowed():
                raise HTTPException(status_code=403, detail="microphone is disabled")
        except HTTPException:
            raise
        except Exception as error:
            logging.getLogger(__name__).warning(
                "speech recognition failed: %s", type(error).__name__
            )
            raise HTTPException(status_code=502, detail="speech recognition failed") from error
        finally:
            recognition_finished.set()
            for task in (transcription, disconnected):
                if not task.done():
                    task.cancel()
            await asyncio.gather(transcription, disconnected, return_exceptions=True)
        result: dict[str, object] = {
            "text": transcript.text,
            "language": transcript.language,
            "final": transcript.final,
        }
        if fell_back[0]:
            result["fallback"] = "local"
        return result

    @app.post("/v1/audio/speech/plan")
    async def prepare_speech_plan(
        body: SpeechPlanInput,
        request: Request,
        authorization: str | None = Header(default=None),
    ) -> dict[str, object]:
        require_origin(request.headers.get("origin"))
        require_token(authorization)
        try:
            plan = plan_speech(body.text)
            logging.getLogger(__name__).info(
                "speech planned chars=%d spoken=%d segments=%d",
                len(body.text),
                len(str(plan["spoken_text"])),
                len(cast(list[str], plan["segments"])),
            )
            return plan
        except OverflowError as error:
            raise HTTPException(status_code=413, detail=str(error)) from error
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error

    async def render_owned_speech(body: SpeechInput, request: Request) -> bytes:
        assert text_to_speech is not None
        render = asyncio.create_task(
            text_to_speech.render(body.text, rate=body.rate, pitch=body.pitch, energy=body.energy)
        )

        async def disconnected() -> None:
            while not await request.is_disconnected():
                await asyncio.sleep(0.05)

        disconnect = asyncio.create_task(disconnected())
        try:
            done, _ = await asyncio.wait({render, disconnect}, return_when=asyncio.FIRST_COMPLETED)
            if disconnect in done:
                raise asyncio.CancelledError("speech client disconnected")
            return await render
        finally:
            render.cancel()
            disconnect.cancel()
            await asyncio.gather(render, disconnect, return_exceptions=True)

    @app.post("/v1/audio/speech")
    async def synthesize_speech(
        body: SpeechInput,
        request: Request,
        authorization: str | None = Header(default=None),
    ) -> Response:
        require_origin(request.headers.get("origin"))
        require_token(authorization)
        if gateway_state.routes.get("tts", "").startswith(
            "edge:"
        ) and not gateway_state.kill_switches.get("cloud", False):
            raise HTTPException(status_code=403, detail="cloud speech is disabled")
        if text_to_speech is None:
            raise HTTPException(status_code=503, detail="speech synthesis is unavailable")
        started = time.monotonic()
        try:
            if isinstance(text_to_speech, QwenReferenceTTS) and text_to_speech.lifecycle_enabled:
                audio = await render_owned_speech(body, request)
            else:
                audio = await text_to_speech.render(
                    body.text, rate=body.rate, pitch=body.pitch, energy=body.energy
                )
            logging.getLogger(__name__).info(
                "speech synthesized route=%s chars=%d bytes=%d seconds=%.2f",
                gateway_state.routes.get("tts"),
                len(body.text),
                len(audio),
                time.monotonic() - started,
            )
        except Exception as error:
            logging.getLogger(__name__).warning("speech synthesis failed: %s", type(error).__name__)
            raise HTTPException(status_code=502, detail="speech synthesis failed") from error
        media_type = "audio/wav" if audio.startswith(b"RIFF") else "audio/mpeg"
        return Response(audio, media_type=media_type)

    def speech_stream_enabled() -> bool:
        return (
            isinstance(text_to_speech, QwenReferenceTTS)
            and text_to_speech.lifecycle_enabled
            and os.environ.get("SIRO_TTS_STREAM", "1") != "0"
        )

    @app.post("/v1/audio/speech/stream")
    async def synthesize_speech_stream(
        body: SpeechInput,
        request: Request,
        authorization: str | None = Header(default=None),
    ) -> Response:
        """Mono PCM16 as it decodes. The first chunk is awaited here so a failure that
        happens before any audio still returns a normal error; a later failure aborts the
        connection and the client must discard the partial audio."""
        require_origin(request.headers.get("origin"))
        require_token(authorization)
        render_stream = getattr(text_to_speech, "render_stream", None)
        if not speech_stream_enabled() or render_stream is None:
            raise HTTPException(status_code=501, detail="streaming speech is unavailable")
        started = time.monotonic()
        chunks = render_stream(body.text)

        async def disconnected() -> None:
            while not await request.is_disconnected():
                await asyncio.sleep(0.05)

        first = asyncio.create_task(anext(chunks))
        disconnect = asyncio.create_task(disconnected())
        try:
            done, _ = await asyncio.wait({first, disconnect}, return_when=asyncio.FIRST_COMPLETED)
            if disconnect in done:
                raise asyncio.CancelledError("speech client disconnected")
            pcm, rate = await first
        except Exception as error:
            logging.getLogger(__name__).warning("speech stream failed: %s", type(error).__name__)
            raise HTTPException(status_code=502, detail="speech synthesis failed") from error
        finally:
            disconnect.cancel()
            if not first.done():
                first.cancel()
            await asyncio.gather(first, disconnect, return_exceptions=True)
            if first.cancelled() or first.exception() is not None:
                await chunks.aclose()
        logging.getLogger(__name__).info(
            "speech stream first chunk chars=%d seconds=%.2f",
            len(body.text),
            time.monotonic() - started,
        )

        async def pieces() -> AsyncIterator[bytes]:
            try:
                yield pcm
                async for data, chunk_rate in chunks:
                    if chunk_rate != rate:
                        raise RuntimeError("speech stream changed sample rate")
                    yield data
            finally:
                await chunks.aclose()

        return StreamingResponse(pieces(), media_type=f"audio/L16;rate={rate};channels=1")

    @app.get("/v1/runtime")
    async def runtime_configuration(
        authorization: str | None = Header(default=None),
    ) -> dict[str, object]:
        require_token(authorization)
        return {
            "features": feature_status() if feature_status is not None else {},
            "runtime_profile": runtime_profile,
            "configuration_source": configuration_source,
            "presentation": {"owner": "desktop" if desktop_renderer is not None else "web"},
            "speech_stream": speech_stream_enabled(),
            "catalog_enabled": tool_orchestrator is not None
            and tool_orchestrator.catalog is not None,
            "json_settings_applied": False,
            "authorization_mode": gateway_state.authorization_mode,
            "kill_switches": {
                k: gateway_state.kill_switches[k] for k in ("cloud", "tools", "microphone")
            },
            "routes": {
                k: gateway_state.routes[k]
                for k in (
                    "model",
                    "model_actual",
                    "model_notice",
                    "claude_available_at",
                    "audio",
                    "body",
                    "tts",
                )
                if k in gateway_state.routes
            },
            "tools": tool_orchestrator.tool_status() if tool_orchestrator is not None else [],
            "skill_candidates": candidate_metadata(),
            "skill_activation": activation_metadata(),
        }

    @app.get("/v1/effective-config")
    async def effective_configuration(
        authorization: str | None = Header(default=None),
    ) -> dict[str, object]:
        require_token(authorization)
        sources = gateway_state.setting_sources

        def entry(key: str, value: object) -> dict[str, object]:
            return {"value": value, "source": sources.get(key, "default")}

        return {
            "kill_switches": {
                name: entry(f"kill_switch.{name}", gateway_state.kill_switches[name])
                for name in ("cloud", "tools", "microphone")
            },
            "authorization_mode": entry("authorization_mode", gateway_state.authorization_mode),
            "model_route": entry("model_route", gateway_state.routes.get("model")),
            "stt_route": entry("stt_route", gateway_state.routes.get("audio")),
        }

    @app.post("/v1/skills/candidates")
    async def prepare_skill_candidate(
        request: Request,
        body: SkillCandidateInput,
        authorization: str | None = Header(default=None),
    ) -> dict[str, object]:
        require_origin(request.headers.get("origin"))
        require_token(authorization)
        if candidate_owner is None:
            raise HTTPException(status_code=503, detail="skill candidates are unavailable")
        if not gateway_state.kill_switches["tools"]:
            raise HTTPException(status_code=403, detail="tools are disabled")
        try:
            result = await candidate_owner.prepare(body.capability)
            return (
                await activation_owner.remember(result) if activation_owner is not None else result
            )
        except SkillActivationError as error:
            raise HTTPException(
                status_code=409, detail="skill activation could not be completed"
            ) from error
        except SkillCandidateBusy as error:
            raise HTTPException(
                status_code=409, detail="skill candidate preparation is busy"
            ) from error
        except SkillCandidateClosed as error:
            raise HTTPException(
                status_code=503, detail="skill candidates are unavailable"
            ) from error
        except (asyncio.CancelledError, ExecutionCancelled) as error:
            raise HTTPException(
                status_code=409, detail="skill candidate preparation was cancelled"
            ) from error
        except ExecutionCleanupError as error:
            raise HTTPException(status_code=503, detail="skill candidate cleanup failed") from error

    async def cancel_skill_candidate() -> bool:
        if candidate_owner is None:
            raise HTTPException(status_code=503, detail="skill candidates are unavailable")
        try:
            return await candidate_owner.cancel()
        except SkillCandidateClosed as error:
            raise HTTPException(
                status_code=503, detail="skill candidates are unavailable"
            ) from error
        except (asyncio.CancelledError, ExecutionCancelled) as error:
            raise HTTPException(
                status_code=409, detail="skill candidate preparation was cancelled"
            ) from error
        except ExecutionCleanupError as error:
            raise HTTPException(status_code=503, detail="skill candidate cleanup failed") from error

    @app.post("/v1/skills/candidates/cancel")
    async def cancel_skill_candidate_request(
        request: Request,
        authorization: str | None = Header(default=None),
    ) -> dict[str, bool]:
        require_origin(request.headers.get("origin"))
        require_token(authorization)
        return {"cancelled": await cancel_skill_candidate()}

    def require_activation(*, tools_required: bool = True) -> SkillActivationOwner:
        if activation_owner is None:
            raise HTTPException(status_code=503, detail="skill activation is unavailable")
        if tools_required and not gateway_state.kill_switches["tools"]:
            raise HTTPException(status_code=403, detail="tools are disabled")
        return activation_owner

    async def activation_result(
        operation: Callable[[], Awaitable[dict[str, object]]],
    ) -> dict[str, object]:
        try:
            return await operation()
        except SkillActivationError as error:
            raise HTTPException(
                status_code=409, detail="skill activation could not be completed"
            ) from error
        except (asyncio.CancelledError, ExecutionCancelled) as error:
            raise HTTPException(status_code=409, detail="skill activation was cancelled") from error
        except ExecutionCleanupError as error:
            raise HTTPException(
                status_code=503, detail="skill activation cleanup could not be confirmed"
            ) from error

    @app.post("/v1/skills/activation/install")
    async def install_skill(
        request: Request,
        body: SkillInstallInput,
        authorization: str | None = Header(default=None),
    ) -> dict[str, object]:
        require_origin(request.headers.get("origin"))
        require_token(authorization)
        owner = require_activation()
        return await activation_result(lambda: owner.install(body.review_id, body.package_hash))

    @app.post("/v1/skills/activation/enable")
    async def enable_skill(
        request: Request,
        body: SkillActivationInput,
        authorization: str | None = Header(default=None),
    ) -> dict[str, object]:
        require_origin(request.headers.get("origin"))
        require_token(authorization)
        owner = require_activation()
        return await activation_result(lambda: owner.enable(body.package_hash))

    @app.post("/v1/skills/activation/revoke")
    async def revoke_skill(
        request: Request,
        body: SkillActivationInput,
        authorization: str | None = Header(default=None),
    ) -> dict[str, object]:
        require_origin(request.headers.get("origin"))
        require_token(authorization)
        owner = require_activation(tools_required=False)
        return await activation_result(lambda: owner.revoke(body.package_hash))

    async def suspend_skill_activation() -> dict[str, object]:
        if activation_owner is not None:
            await activation_owner.suspend()
        return activation_metadata()

    @app.post("/v1/workspace/{action}")
    async def workspace_readback(
        action: Literal["read", "list"],
        path: str = Query(default=".", min_length=1, max_length=4096),
        authorization: str | None = Header(default=None),
    ) -> dict[str, object]:
        require_token(authorization)
        if not gateway_state.kill_switches["tools"]:
            raise HTTPException(status_code=403, detail="tools are disabled")
        if workspace_service is None or not workspace_service.available:
            raise HTTPException(status_code=503, detail="workspace is unavailable")
        # This is an explicit authenticated owner read, not model-supplied approval.
        context = ExecutionContext(str(uuid4()), "owner-workspace", str(uuid4()), authorized=True)
        if goal_owner is not None:
            await goal_owner.foreground()
        if memory_organizer is not None:
            await memory_organizer.foreground()
        try:
            result = await workspace_service.execute(
                "filesystem." + action, {"path": path}, context
            )
        except PermissionError as error:
            raise HTTPException(status_code=403, detail=str(error)) from error
        except (ValueError, OSError) as error:
            raise HTTPException(status_code=400, detail="workspace path cannot be read") from error
        except Exception as error:
            raise HTTPException(status_code=502, detail="workspace read failed") from error
        return {"path": path, "result": result, "backend": "rust.scoped"}

    def task_access(
        session_id: str, authorization: str | None, origin: str | None = None
    ) -> ReadTaskOwner:
        require_token(authorization)
        if origin is not None:
            require_origin(origin)
        if (
            not session_id
            or len(session_id.encode()) > 128
            or any(ord(char) < 32 or 127 <= ord(char) <= 159 for char in session_id)
        ):
            raise HTTPException(status_code=400, detail={"code": "invalid_task"})
        if goal_owner is None:
            raise HTTPException(status_code=503, detail={"code": "unavailable"})
        return goal_owner

    async def task_result(operation: Awaitable[Any]) -> Any:
        try:
            return await operation
        except GoalTaskError as error:
            raise HTTPException(status_code=error.status, detail={"code": error.code}) from error
        except Exception as error:
            raise HTTPException(status_code=503, detail={"code": "unavailable"}) from error

    @app.get("/v1/goal-tasks/{session_id}")
    async def goal_tasks_read(
        session_id: str, authorization: str | None = Header(default=None)
    ) -> dict[str, object]:
        owner = task_access(session_id, authorization)
        result: dict[str, object] = await task_result(owner.snapshot(session_id))
        return result

    @app.post("/v1/goal-tasks/{session_id}")
    async def goal_task_propose(
        session_id: str,
        body: GoalPathsInput,
        request: Request,
        authorization: str | None = Header(default=None),
    ) -> dict[str, object]:
        require_origin(request.headers.get("origin"))
        owner = task_access(session_id, authorization)
        return {"goal": await task_result(owner.propose(session_id, body.paths))}

    @app.post("/v1/goal-tasks/{session_id}/{goal_id}/{action}")
    async def goal_task_control(
        session_id: str,
        goal_id: str,
        action: Literal["approve", "resume", "pause", "cancel"],
        body: GoalRevisionInput,
        request: Request,
        authorization: str | None = Header(default=None),
    ) -> dict[str, object]:
        require_origin(request.headers.get("origin"))
        owner = task_access(session_id, authorization)
        if action in {"approve", "resume"} and not gateway_state.kill_switches["tools"]:
            raise HTTPException(status_code=403, detail={"code": "tools_disabled"})
        operation = getattr(owner, action)
        return {"goal": await task_result(operation(session_id, goal_id, body.revision))}

    @app.delete("/v1/goal-tasks/{session_id}/{goal_id}")
    async def goal_task_remove(
        session_id: str,
        goal_id: str,
        body: GoalRevisionInput,
        request: Request,
        authorization: str | None = Header(default=None),
    ) -> dict[str, object]:
        require_origin(request.headers.get("origin"))
        owner = task_access(session_id, authorization)
        return {"removed": await task_result(owner.remove(session_id, goal_id, body.revision))}

    @app.get("/v1/memory-curation")
    async def memory_curation_records(
        limit: int = Query(default=100, ge=1, le=500),
        authorization: str | None = Header(default=None),
    ) -> dict[str, object]:
        """D80 P2a: what the write gate would have done. Nothing here changes memories."""
        require_token(authorization)
        if memory_curation is None:
            return {
                "available": False,
                "dry_run": True,
                "mode": "dry-run",
                "backfill": "unavailable",
                "records": [],
            }
        return {
            "available": True,
            "dry_run": memory_curation.mode != "apply",
            "mode": memory_curation.mode,
            "backfill": memory_curation.backfill_state,
            "records": await memory_curation.records(limit),
        }

    @app.get("/v1/reflection")
    async def reflection_records(
        authorization: str | None = Header(default=None),
    ) -> dict[str, object]:
        """D80 D7 B: habits SIRO inferred across several messages (inferred, not owner-stated)."""
        require_token(authorization)
        if reflection is None:
            return {"available": False, "state": "unavailable", "records": []}
        records = await asyncio.to_thread(reflection.records)
        return {"available": True, "state": reflection.state, "records": records}

    @app.post("/v1/reflection/run")
    async def reflection_run(authorization: str | None = Header(default=None)) -> dict[str, object]:
        require_token(authorization)
        if reflection is None:
            raise HTTPException(status_code=503, detail="reflection is unavailable")
        if reflection.state == "running":
            return {"started": False, "state": "running"}
        task = asyncio.create_task(reflection.run(force=True))
        background_reflection.add(task)
        task.add_done_callback(background_reflection.discard)
        return {"started": True, "state": "running"}

    @app.put("/v1/memory-curation/mode")
    async def memory_curation_mode(
        body: CurationModeBody, authorization: str | None = Header(default=None)
    ) -> dict[str, object]:
        """Owner switch: apply invalidates duplicates and superseded memories (undoable)."""
        require_token(authorization)
        if memory_curation is None:
            raise HTTPException(status_code=503, detail="memory curation is unavailable")
        await memory_curation.set_mode(body.mode)
        return {"mode": memory_curation.mode}

    @app.post("/v1/memory-curation/{record_id}/undo")
    async def memory_curation_undo(
        record_id: str, authorization: str | None = Header(default=None)
    ) -> dict[str, object]:
        require_token(authorization)
        if memory_curation is None:
            raise HTTPException(status_code=503, detail="memory curation is unavailable")
        return {"reopened": await memory_curation.undo(record_id)}

    @app.post("/v1/memory-curation/backfill")
    async def memory_curation_backfill(
        authorization: str | None = Header(default=None),
    ) -> dict[str, object]:
        require_token(authorization)
        if memory_curation is None:
            raise HTTPException(status_code=503, detail="memory curation is unavailable")
        if memory_curation.backfill_state == "running":
            return {"started": False, "backfill": "running"}
        task = asyncio.create_task(memory_curation.backfill())
        background_curation.add(task)
        task.add_done_callback(background_curation.discard)
        return {"started": True, "backfill": "running"}

    @app.get("/v1/memory-organization")
    async def organization_status(
        authorization: str | None = Header(default=None),
    ) -> dict[str, object]:
        require_token(authorization)
        if memory_organizer is None:
            return {"enabled": False, "state": "unavailable", "groups": []}
        return await memory_organizer.snapshot()

    @app.post("/v1/memory-organization")
    async def organization_control(
        enabled: bool = Query(),
        refresh: bool = Query(default=False),
        authorization: str | None = Header(default=None),
    ) -> dict[str, object]:
        require_token(authorization)
        if memory_organizer is None:
            raise HTTPException(status_code=503, detail="memory organization unavailable")
        await memory_organizer.configure(enabled)
        if refresh and enabled:
            memory_organizer.request()
        return await memory_organizer.snapshot()

    @app.get("/v1/snapshot")
    async def snapshot(authorization: str | None = Header(default=None)) -> dict[str, object]:
        require_token(authorization)
        return current_snapshot()

    @app.post("/v1/conversations/{session_id}/turns")
    async def create_turn(
        session_id: str,
        body: TurnInput,
        authorization: str | None = Header(default=None),
    ) -> dict[str, str]:
        require_token(authorization)
        if (
            gateway_state.routes.get("model", "").startswith("cloud:")
            and not gateway_state.kill_switches["cloud"]
        ):
            raise HTTPException(status_code=403, detail="cloud conversation is disabled")
        turn_id = str(uuid4())
        gateway_state.active_turns[session_id] = {"turn_id": turn_id, "state": "responding"}
        if goal_owner is not None:
            await goal_owner.foreground()
        if self_activity is not None:
            await self_activity.foreground()
        await gateway_hub.broadcast(
            {"type": "turn_started", "session_id": session_id, "turn_id": turn_id}
        )
        if memory_organizer is not None:
            await memory_organizer.foreground()
        if profile_auto is not None:
            await profile_auto.foreground()
        browser_url = _browser_request(body.text) if legacy_shortcuts else None
        application = _application_request(body.text) if legacy_shortcuts else None
        if browser_url is not None or application is not None:
            if tool_orchestrator is None:
                raise HTTPException(status_code=503, detail="tool orchestrator is unavailable")
            parsed = urlsplit(browser_url) if browser_url else None
            capability = "browser.navigate+read" if browser_url else "process.start"
            target = browser_url or application or ""
            proposal = await tool_orchestrator.propose(
                session_id,
                ToolCall(
                    f"gateway:{turn_id}",
                    capability,
                    {"url": target} if browser_url else {"application": target},
                ),
                risk="observe/read-only" if browser_url else "normal/process-start",
            )
            scope = (
                f"{parsed.scheme}://{parsed.netloc}"
                if parsed is not None
                else f"allowlisted application: {application}"
            )
            await gateway_hub.broadcast(
                {
                    "type": "tool_proposal",
                    **_proposal_json(proposal),
                    "target": target,
                    "scope": scope,
                },
                urgent=True,
            )
            gateway_state.active_turns[session_id]["state"] = "awaiting_approval"
            return {"turn_id": turn_id}
        try:
            await on_turn(session_id, body.text, body.input_mode)
        except Exception:
            if gateway_state.active_turns[session_id]["turn_id"] == turn_id:
                gateway_state.active_turns[session_id]["state"] = "failed"
            raise
        if gateway_state.active_turns[session_id]["turn_id"] == turn_id:
            gateway_state.active_turns[session_id]["state"] = "completed"
        return {"turn_id": turn_id}

    @app.get("/v1/conversations/{session_id}/improvement-proposal")
    async def read_improvement_proposal(
        session_id: str, response: Response, authorization: str | None = Header(default=None)
    ) -> dict[str, object]:
        no_store = {"Cache-Control": "no-store"}
        response.headers.update(no_store)
        try:
            require_token(authorization)
            if len(session_id.encode("utf-8")) > 128 or any(
                ord(char) < 32 or 127 <= ord(char) <= 159 for char in session_id
            ):
                raise HTTPException(status_code=400, detail="invalid conversation identity")
            if runtime_profile != "candidate" or on_improvement_proposal is None:
                raise HTTPException(status_code=503, detail="improvement proposals are unavailable")
            result = await on_improvement_proposal(session_id)
            if result["status"] == "unavailable":
                raise HTTPException(status_code=503, detail="improvement proposals are unavailable")
            return result
        except HTTPException as error:
            error.headers = {**(error.headers or {}), **no_store}
            raise
        except Exception as error:
            raise HTTPException(
                status_code=503, detail="improvement evidence is unavailable", headers=no_store
            ) from error

    async def with_self_activity(result: Mapping[str, object]) -> dict[str, object]:
        if self_activity is None or result.get("status") != "ok":
            return dict(result)
        own: dict[str, object] = {"paused": self_activity.paused}
        if work_context is not None and not work_context.may_interrupt():
            own["quiet"] = True
        if self_notes is not None:
            own["unshared"] = await self_notes.unshared()
        return {**result, "self_activity": own}

    @app.get("/v1/activities")
    async def activity_snapshot(
        limit: int = Query(default=50, ge=1, le=100),
        authorization: str | None = Header(default=None),
    ) -> Response:
        require_token(authorization)
        # Viewing activity never grants execution; it only reads durable owners.
        result = (
            await on_activity_snapshot(limit)
            if on_activity_snapshot is not None
            else {"status": "unavailable"}
        )
        result = await with_self_activity(result)
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    @app.get("/v1/activities/changes")
    async def activity_changes(
        after: int = Query(ge=0),
        limit: int = Query(default=100, ge=1, le=100),
        authorization: str | None = Header(default=None),
    ) -> Response:
        require_token(authorization)
        result = (
            await on_activity_changes(after, limit)
            if on_activity_changes is not None
            else {"status": "unavailable"}
        )
        result = await with_self_activity(result)
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    @app.post("/v1/activities/{activity_id}/stop")
    async def stop_activity(
        activity_id: str, authorization: str | None = Header(default=None)
    ) -> Response:
        require_token(authorization)
        if len(activity_id) > 128:
            raise HTTPException(status_code=400, detail="invalid activity identity")
        result = (
            await on_activity_stop(activity_id)
            if on_activity_stop is not None
            else {"status": "unavailable"}
        )
        code = {"not_found": 404, "stale": 409, "not_owned": 409, "unavailable": 503}
        return JSONResponse(
            result,
            status_code=code.get(str(result["status"]), 200),
            headers={"Cache-Control": "no-store"},
        )

    @app.post("/v1/activities/stop-background")
    async def stop_background(authorization: str | None = Header(default=None)) -> Response:
        require_token(authorization)
        if self_activity is None:
            raise HTTPException(status_code=503, detail="self activity is unavailable")
        # Background scope only: the owner's foreground turns are left running.
        stopped = await self_activity.stop("owner stopped background work")
        return JSONResponse({"stopped": stopped}, headers={"Cache-Control": "no-store"})

    @app.get("/v1/self-notes")
    async def list_self_notes(authorization: str | None = Header(default=None)) -> Response:
        require_token(authorization)
        if self_notes is None:
            raise HTTPException(status_code=503, detail="self notes are unavailable")
        notes = await self_notes.notes()
        return JSONResponse({"notes": notes}, headers={"Cache-Control": "no-store"})

    @app.post("/v1/self-notes/{run_id}/{action}")
    async def self_note_action(
        run_id: str,
        action: Literal["share", "dismiss"],
        authorization: str | None = Header(default=None),
    ) -> Response:
        require_token(authorization)
        if self_notes is None or (action == "share" and on_share_note is None):
            raise HTTPException(status_code=503, detail="self notes are unavailable")
        note = await self_notes.note(run_id[:128])
        if note is None:
            raise HTTPException(status_code=404, detail="note was not found")
        # Sharing happens only on the owner's request; it never starts a model turn.
        if action == "share":
            assert on_share_note is not None
            await on_share_note(*share_text(note))
        self_notes.mark_shared(str(note["run_id"]))
        return JSONResponse({"run_id": note["run_id"], "shared": True})

    @app.get("/v1/desktop/settings")
    async def get_desktop_settings(authorization: str | None = Header(default=None)) -> Response:
        require_token(authorization)
        if desktop_settings_path is None:
            raise HTTPException(status_code=503, detail="desktop settings are unavailable")
        settings = load_desktop_settings(desktop_settings_path)
        return JSONResponse(settings, headers={"Cache-Control": "no-store"})

    @app.put("/v1/desktop/settings")
    async def put_desktop_settings(
        body: DesktopSettingsInput, authorization: str | None = Header(default=None)
    ) -> Response:
        require_token(authorization)
        if desktop_settings_path is None:
            raise HTTPException(status_code=503, detail="desktop settings are unavailable")
        saved = save_desktop_settings(desktop_settings_path, body.model_dump())
        return JSONResponse(saved, headers={"Cache-Control": "no-store"})

    @app.get("/v1/work-context")
    async def get_work_context(authorization: str | None = Header(default=None)) -> Response:
        require_token(authorization)
        if work_context is None:
            raise HTTPException(status_code=503, detail="work context is unavailable")
        return JSONResponse(work_context.status(), headers={"Cache-Control": "no-store"})

    @app.put("/v1/work-context/scope")
    async def put_work_context_scope(
        body: WorkContextScopeInput, authorization: str | None = Header(default=None)
    ) -> Response:
        require_token(authorization)
        if work_context is None:
            raise HTTPException(status_code=503, detail="work context is unavailable")
        # Only the sources named here change; the global authorization mode is not consulted.
        work_context.update_scope(body.model_dump(exclude_none=True))
        return JSONResponse(work_context.status(), headers={"Cache-Control": "no-store"})

    @app.post("/v1/work-context/shared")
    async def share_work_context(
        body: WorkContextSharedInput, authorization: str | None = Header(default=None)
    ) -> Response:
        require_token(authorization)
        if work_context is None:
            raise HTTPException(status_code=503, detail="work context is unavailable")
        work_context.share(body.text, timedelta(minutes=body.ttl_minutes))
        return JSONResponse(work_context.status(), headers={"Cache-Control": "no-store"})

    @app.post("/v1/work-context/app")
    async def report_work_context_app(
        body: WorkContextAppInput, authorization: str | None = Header(default=None)
    ) -> Response:
        require_token(authorization)
        if work_context is None:
            raise HTTPException(status_code=503, detail="work context is unavailable")
        # An adapter that keeps reporting after the switch is off is told to stop.
        if not work_context.source_enabled("app_metadata"):
            raise HTTPException(status_code=409, detail="app metadata is switched off")
        work_context.ingest_app(AppSnapshot(**body.model_dump()))
        return JSONResponse(work_context.status(), headers={"Cache-Control": "no-store"})

    @app.post("/v1/work-context/{observation_id}/{action}")
    async def work_context_action(
        observation_id: str,
        action: Literal["retract", "correct"],
        authorization: str | None = Header(default=None),
    ) -> Response:
        require_token(authorization)
        if work_context is None:
            raise HTTPException(status_code=503, detail="work context is unavailable")
        found = (
            work_context.retract(observation_id[:64])
            if action == "retract"
            else work_context.correct(observation_id[:64])
        )
        if not found:
            raise HTTPException(status_code=404, detail="observation was not found")
        return JSONResponse(work_context.status(), headers={"Cache-Control": "no-store"})

    @app.put("/v1/self-activity")
    async def pause_self_activity(
        body: SelfActivityPauseInput, authorization: str | None = Header(default=None)
    ) -> Response:
        require_token(authorization)
        if self_activity is None:
            raise HTTPException(status_code=503, detail="self activity is unavailable")
        await self_activity.set_paused(body.paused)
        message = {"type": "self_activity", "paused": self_activity.paused}
        await gateway_hub.broadcast(message, urgent=True)
        return JSONResponse(message, headers={"Cache-Control": "no-store"})

    @app.get("/v1/agent-runs/{session_id}")
    async def agent_run_readback(
        session_id: str, authorization: str | None = Header(default=None)
    ) -> dict[str, object]:
        require_token(authorization)
        result = await on_recovery(session_id) if on_recovery is not None else None
        if result is None:
            raise HTTPException(status_code=404, detail="agent run was not found")
        return result

    @app.post("/v1/tool-proposals/{proposal_id}/approve")
    async def approve_tool_proposal(
        proposal_id: str,
        body: ToolApprovalInput,
        authorization: str | None = Header(default=None),
    ) -> dict[str, str]:
        require_token(authorization)
        if tool_orchestrator is None:
            raise HTTPException(status_code=503, detail="tool orchestrator is unavailable")
        proposal = await tool_orchestrator.get(proposal_id)
        if proposal is None or proposal.state is not ProposalState.PENDING:
            raise HTTPException(status_code=404, detail="pending proposal was not found")
        if not gateway_state.kill_switches["tools"]:
            raise HTTPException(status_code=403, detail="tools kill switch is disabled")
        resolved = await tool_orchestrator.resolve(
            proposal_id, approved=body.approved, arguments=proposal.arguments
        )
        if resolved.state is ProposalState.DENIED:
            await on_tool_result(resolved)
            return {"status": resolved.state.value}
        if tool_orchestrator.is_fenced(proposal_id):
            return {"status": "denied"}
        await gateway_hub.broadcast(
            {"type": "tool_started", **_proposal_json(proposal)}, urgent=True
        )
        result = await tool_orchestrator.execute(proposal_id)
        if tool_orchestrator.is_fenced(proposal_id):
            return {"status": result.state.value}
        await gateway_hub.broadcast(
            {
                "type": "tool_result",
                **_proposal_json(result),
                "result": result.observation,
                "error": result.error,
            },
            urgent=True,
        )
        await on_tool_result(result)
        if result.state is ProposalState.FAILED:
            raise HTTPException(status_code=502, detail="tool execution failed")
        return {"status": result.state.value}

    @app.post("/v1/turns/{turn_id}/cancel")
    async def cancel_turn(
        turn_id: str,
        body: CancelInput,
        authorization: str | None = Header(default=None),
    ) -> dict[str, str]:
        require_token(authorization)
        await on_cancel(turn_id, body.reason)
        if self_activity is not None:
            await self_activity.stop("owner stop")
        await gateway_hub.broadcast(
            {"type": "turn_cancelled", "turn_id": turn_id, "reason": body.reason},
            urgent=True,
        )
        return {"state": "cancelling"}

    @app.put("/v1/kill-switches/{name}")
    async def set_kill_switch(
        name: str,
        body: KillSwitchInput,
        authorization: str | None = Header(default=None),
    ) -> dict[str, object]:
        require_token(authorization)
        if name not in gateway_state.kill_switches:
            raise HTTPException(status_code=404, detail="unknown kill switch")
        gateway_state.kill_switches[name] = body.enabled
        gateway_state.setting_sources[f"kill_switch.{name}"] = "ui"
        if name == "tools" and not body.enabled and self_activity is not None:
            await self_activity.stop("tools_disabled")
        if name == "tools" and not body.enabled:
            try:
                if goal_owner is not None:
                    await goal_owner.foreground("tools_disabled")
                if activation_owner is not None:
                    await activation_result(suspend_skill_activation)
            finally:
                if candidate_owner is not None:
                    await cancel_skill_candidate()
        if (
            name == "cloud"
            and not body.enabled
            and gateway_state.routes.get("model", "").startswith("cloud:")
            and on_cancel is not None
        ):
            await on_cancel("active", "cloud disabled")
        message = {"type": "kill_switch", "name": name, "enabled": body.enabled}
        await gateway_hub.broadcast(message, urgent=True)
        return message

    @app.get("/v1/memories")
    async def list_memories(
        identity_id: str = Query(default="siro", min_length=1, max_length=128),
        person_id: str = Query(default="owner", min_length=1, max_length=128),
        query: str = Query(default="", max_length=4096),
        source_event_id: UUID | None = None,
        limit: int = Query(default=100, ge=1, le=100),
        authorization: str | None = Header(default=None),
    ) -> dict[str, object]:
        require_token(authorization)
        if memory_service is None:
            raise HTTPException(status_code=503, detail="memory service is unavailable")
        items = (
            await memory_service.recall(
                identity_id,
                query,
                person_id=person_id,
                source_event_id=source_event_id,
                limit=limit,
            )
            if query.strip()
            else await memory_service.browse(identity_id, person_id=person_id, limit=limit)
        )
        return {"items": [_memory_json(item) for item in items]}

    @app.get("/v1/profile")
    async def list_profile(authorization: str | None = Header(default=None)) -> dict[str, object]:
        require_token(authorization)
        if profile_service is None or profile_source is None:
            raise HTTPException(status_code=503, detail="profile is unavailable")
        entries = await profile_service.entries()
        messages = await profile_source.messages([entry.source_event_id for entry in entries])
        return {
            "items": [
                _profile_json(entry, messages.get(entry.source_event_id)) for entry in entries
            ],
            "auto": profile_auto.snapshot()
            if profile_auto is not None
            else {"enabled": False, "state": "disabled", "last_run": None},
        }

    @app.post("/v1/profile/rebuild")
    async def rebuild_profile(
        authorization: str | None = Header(default=None),
    ) -> dict[str, object]:
        require_token(authorization)
        if profile_service is None or profile_source is None:
            raise HTTPException(status_code=503, detail="profile is unavailable")
        try:
            created = await profile_service.build(await profile_source.unseen_user_events())
        except Exception as error:
            raise HTTPException(status_code=502, detail="profile extraction failed") from error
        return {"created": len(created)}

    @app.get("/v1/memories/{memory_id}/revisions")
    async def memory_revisions(
        memory_id: UUID,
        authorization: str | None = Header(default=None),
    ) -> dict[str, object]:
        require_token(authorization)
        if memory_service is None:
            raise HTTPException(status_code=503, detail="memory service is unavailable")
        revisions = await memory_service.revisions(memory_id)
        return {
            "items": [
                {
                    "memory_id": str(item.memory_id),
                    "revision": item.revision,
                    "text": item.text,
                    "status": item.status,
                    "reason": item.reason,
                    "changed_at": item.changed_at.isoformat(),
                    "source_event_ids": [str(value) for value in item.source_event_ids],
                }
                for item in revisions
            ]
        }

    @app.post("/v1/memories/{memory_id}/correct")
    async def correct_memory(
        memory_id: UUID,
        body: MemoryCorrectionInput,
        authorization: str | None = Header(default=None),
    ) -> dict[str, object]:
        require_token(authorization)
        if memory_service is None:
            raise HTTPException(status_code=503, detail="memory service is unavailable")
        now = datetime.now(UTC)
        source = UserTextEvent(
            event_id=uuid4(),
            type="conversation.user_text.v1",
            source="owner-memory-api",
            occurred_at=now,
            received_at=now,
            trace_id=str(uuid4()),
            session_id="memory-admin",
            turn_id=str(uuid4()),
            sequence=1,
            priority=Priority.INTERACTIVE,
            privacy=Privacy.LOCAL_ONLY,
            payload=UserTextPayload(text=body.text, language="zh-TW"),
        )
        try:
            corrected = await memory_service.correct(
                memory_id, body.text, source, reason=body.reason
            )
        except KeyError as error:
            raise HTTPException(status_code=404, detail="memory not found") from error
        if on_memory_invalidated is not None:
            await on_memory_invalidated()
        await on_memory_correction(source, corrected)
        return _memory_json(corrected)

    @app.post("/v1/memory-confirmations/{confirm_id}")
    async def confirm_memory(
        confirm_id: str, body: MemoryConfirmBody, authorization: str | None = Header(default=None)
    ) -> dict[str, object]:
        """D80 D7: the owner's answer to a keep/discard card for a sensitive nomination."""
        require_token(authorization)
        if on_memory_confirm is None:
            raise HTTPException(status_code=503, detail="memory confirmation is unavailable")
        if len(confirm_id) > 64:
            raise HTTPException(status_code=404, detail="confirmation not found")
        return await on_memory_confirm(confirm_id, body.keep)

    @app.delete("/v1/memories/{memory_id}")
    async def delete_memory(
        memory_id: UUID,
        reason: str = Query(default="owner deletion", min_length=1, max_length=512),
        authorization: str | None = Header(default=None),
    ) -> dict[str, object]:
        require_token(authorization)
        if memory_service is None:
            raise HTTPException(status_code=503, detail="memory service is unavailable")
        if not await memory_service.delete(memory_id, reason=reason):
            raise HTTPException(status_code=404, detail="memory not found")
        if on_memory_invalidated is not None:
            await on_memory_invalidated()
        return {"memory_id": str(memory_id), "status": "deleted"}

    @app.websocket("/ws/control")
    async def control(websocket: WebSocket) -> None:
        if websocket.headers.get("origin") not in allowed:
            await websocket.close(code=1008, reason="origin is not allowed")
            return
        await websocket.accept()
        try:
            hello = await asyncio.wait_for(websocket.receive_json(), timeout=3)
            if not isinstance(hello, dict) or hello.get("type") != "authenticate":
                await websocket.close(code=1008, reason="authentication required")
                return
            token = hello.get("token")
            if not isinstance(token, str) or not session_tokens.valid(token):
                await websocket.close(code=1008, reason="invalid session token")
                return
            channel = await gateway_hub.connect(websocket, current_snapshot())
            await gateway_hub.set_role(channel, hello.get("client"))
            try:
                while True:
                    message = await websocket.receive_json()
                    if isinstance(message, dict) and message.get("type") == "ping":
                        channel.enqueue({"type": "pong"}, urgent=True)
            except WebSocketDisconnect:
                pass
            finally:
                await gateway_hub.disconnect(channel)
        except TimeoutError:
            await websocket.close(code=1008, reason="authentication timeout")

    @app.websocket("/ws/body")
    async def body(websocket: WebSocket) -> None:
        nonlocal desktop_renderer
        if websocket.headers.get("origin") not in allowed:
            await websocket.close(code=1008, reason="origin is not allowed")
            return
        await websocket.accept()
        try:
            hello = await asyncio.wait_for(websocket.receive_json(), timeout=3)
            token = hello.get("token") if isinstance(hello, dict) else None
            if (
                not isinstance(hello, dict)
                or hello.get("type") != "authenticate"
                or not isinstance(token, str)
                or not session_tokens.valid(token)
            ):
                await websocket.close(code=1008, reason="invalid renderer authentication")
                return
            presentation = hello.get("presentation", "web")
            if not isinstance(presentation, str) or presentation not in {"web", "desktop"}:
                await websocket.close(code=1008, reason="invalid presentation owner")
                return
            if desktop_renderer is not None and presentation != "desktop":
                await websocket.close(reason="desktop owner active")
                return
            if presentation == "desktop":
                desktop_renderer = websocket
            await renderer_transport.attach(websocket)
            touch_task: asyncio.Task[None] | None = None
            try:
                while True:
                    touch = _body_touch(await websocket.receive_json())
                    if (
                        touch is None
                        or (desktop_renderer is not None and websocket is not desktop_renderer)
                        or (touch_task is not None and not touch_task.done())
                        or any(
                            turn["state"] in {"responding", "awaiting_approval"}
                            for turn in gateway_state.active_turns.values()
                        )
                        or (
                            gateway_state.routes.get("model", "").startswith("cloud:")
                            and not gateway_state.kill_switches["cloud"]
                        )
                    ):
                        continue
                    # The reply runs beside the socket: a slow model never holds up the renderer.
                    async def _run_touch(touch_args: tuple[str, int] = touch) -> None:
                        await on_body_touch(*touch_args)

                    touch_task = asyncio.create_task(_run_touch())
                    touch_task.add_done_callback(_log_touch_failure)
            except WebSocketDisconnect:
                pass
            finally:
                # Clear ownership before awaiting writer cleanup: disconnect task cancellation
                # must not leave a dead desktop lease blocking the next explicit renderer.
                if desktop_renderer is websocket:
                    desktop_renderer = None
                await renderer_transport.detach(socket=websocket)
        except TimeoutError:
            await websocket.close(code=1008, reason="authentication timeout")

    async def audio_hello(websocket: WebSocket) -> tuple[str, AudioMetadata] | None:
        hello = await asyncio.wait_for(websocket.receive_json(), timeout=3)
        token = hello.get("token") if isinstance(hello, dict) else None
        metadata = hello.get("metadata") if isinstance(hello, dict) else None
        owner_id = hello.get("owner_id") if isinstance(hello, dict) else None
        if (
            not isinstance(token, str)
            or not session_tokens.valid(token)
            or not isinstance(metadata, dict)
            or not isinstance(owner_id, str)
        ):
            await websocket.close(code=1008, reason="invalid audio authentication")
            return None
        try:
            names = ("stream_id", "session_id", "turn_id", "generation_id", "speech_id")
            identifiers = [metadata.get(name) for name in names]
            sample_rate = metadata.get("sample_rate")
            if not all(isinstance(value, str) for value in identifiers) or not isinstance(
                sample_rate, int
            ):
                raise ValueError("invalid metadata types")
            parsed = AudioMetadata(
                str(identifiers[0]),
                str(identifiers[1]),
                str(identifiers[2]),
                str(identifiers[3]),
                str(identifiers[4]),
                sample_rate=sample_rate,
                channels=int(metadata.get("channels", 1)),
                codec=str(metadata.get("codec", "pcm_s16le")),
            )
        except (TypeError, ValueError):
            await websocket.close(code=1003, reason="invalid audio metadata")
            return None
        return owner_id, parsed

    @app.websocket("/ws/audio/input")
    async def audio_input(websocket: WebSocket) -> None:
        if websocket.headers.get("origin") not in allowed:
            await websocket.close(code=1008, reason="origin is not allowed")
            return
        await websocket.accept()
        try:
            opened = await audio_hello(websocket)
            if opened is None:
                return
            _, metadata = opened
            buffer = AudioRingBuffer(metadata)
            await websocket.send_json({"type": "audio_ready", "sample_rate": metadata.sample_rate})
            while True:
                encoded = await websocket.receive_bytes()
                frame = AudioFrame.decode(encoded)
                result = buffer.push(frame)
                await websocket.send_json(
                    {"type": "audio_frame_status", "sequence": frame.sequence, "result": result}
                )
                if result == "overflow":
                    await websocket.close(code=1009, reason="audio input buffer overflow")
                    return
        except (TimeoutError, WebSocketDisconnect):
            return
        except ValueError:
            await websocket.close(code=1003, reason="invalid audio frame")

    @app.websocket("/ws/audio/output")
    async def audio_output(websocket: WebSocket) -> None:
        if websocket.headers.get("origin") not in allowed:
            await websocket.close(code=1008, reason="origin is not allowed")
            return
        await websocket.accept()
        opened: tuple[str, AudioMetadata] | None = None
        try:
            opened = await audio_hello(websocket)
            if opened is None:
                return
            owner_id, metadata = opened
            if not audio_owners.acquire(metadata.session_id, owner_id):
                await websocket.close(code=1008, reason="playback owner already exists")
                return
            await websocket.send_json({"type": "playback_owner", "owner_id": owner_id})
            while True:
                await websocket.receive_text()
        except (TimeoutError, WebSocketDisconnect):
            return
        finally:
            if opened is not None:
                audio_owners.release(opened[1].session_id, opened[0])

    if vrm_dist is not None and vrm_model is not None:

        @app.get("/vrm-model/model.vrm")
        async def vrm_model_file() -> FileResponse:
            # Only the manifest-verified owner model is ever served; no path parameter.
            return FileResponse(
                vrm_model, media_type="model/gltf-binary", headers={"Cache-Control": "no-store"}
            )

        app.mount("/vrm", StaticFiles(directory=vrm_dist, html=True), name="vrm")
    if live2d_dist is not None:
        app.mount("/live2d", StaticFiles(directory=live2d_dist, html=True), name="live2d")

    return app


def main(*, verified_release: VerifiedRelease | None = None) -> None:
    from siro.adapters.data_ownership import (
        DataOwnerBusyError,
        DataOwnerUnavailableError,
        exclusive_data_owner,
    )

    data_dir = Path(os.environ.get("SIRO_DATA_DIR", ".siro-data"))
    try:
        with exclusive_data_owner(data_dir / "siro.db") as owner:
            if verified_release is None:
                _run_gateway(data_dir, owner.loop_factory)
            else:
                import siro
                import siro.core.releases as release_module
                from siro.persistence.sqlite import load_migrations

                verified_release.validate_runtime(
                    data_dir / "siro.db",
                    package_file=Path(siro.__file__),
                    gateway_file=Path(__file__),
                    release_file=Path(release_module.__file__),
                    current_schema=len(load_migrations()),
                )
                _run_gateway(data_dir, owner.loop_factory, verified_release=verified_release)
    except (DataOwnerBusyError, DataOwnerUnavailableError, ReleaseLaunchError) as error:
        raise SystemExit(str(error)) from None


def _sensor_reactions_from_env() -> SensorReactions:
    try:
        dark = float(os.environ.get("SIRO_SENSOR_DARK_LUX", DARK_LUX))
        bright = float(os.environ.get("SIRO_SENSOR_BRIGHT_LUX", BRIGHT_LUX))
    except ValueError as error:
        raise ValueError(
            "SIRO_SENSOR_DARK_LUX and SIRO_SENSOR_BRIGHT_LUX must be numbers"
        ) from error
    return SensorReactions(
        dark_lux=dark,
        bright_lux=bright,
        quiet_hours=parse_quiet_hours(os.environ.get("SIRO_SENSOR_QUIET_HOURS")),
    )


def _run_gateway(
    data_dir: Path,
    loop_factory: Callable[[], asyncio.AbstractEventLoop],
    *,
    verified_release: VerifiedRelease | None = None,
) -> None:
    import uvicorn

    from siro.adapters.body.web import MinimalWebBodyAdapter
    from siro.adapters.browser import ScopedBrowserDriver
    from siro.adapters.models.ollama import OllamaAdapter
    from siro.adapters.models.openai_compatible import OpenAICompatibleAdapter
    from siro.adapters.models.router import (
        ModelRouter,
        RouteStatus,
        choose_conversation_model,
        router_enabled,
    )
    from siro.adapters.skill_worker import SkillDispatcher, WorkerSupervisor
    from siro.core.devices import DeviceRegistry
    from siro.core.memory import MemoryService
    from siro.core.touch import TouchReplies
    from siro.core.world import WorldModel
    from siro.persistence.devices import SQLiteDeviceRepository
    from siro.persistence.memory import SQLiteMemoryRepository
    from siro.persistence.skills import SQLiteSkillRegistry
    from siro.persistence.sqlite import SQLiteStore
    from siro.persistence.state import SQLiteWorldRepository
    from siro.ports.models import CancellationToken, LanguageModel, ModelRequest
    from siro.ports.models import Privacy as ModelPrivacy
    from siro.services.audio.stt import GroqWhisper
    from siro.services.devices.http_sensor import (
        Esp32HttpSensorProjector,
        http_sensor_descriptor,
        http_sensor_state_snapshot,
        parse_http_sensor_event,
    )
    from siro.services.devices.mqtt_subscriber import (
        Esp32MqttSubscriber,
        ensure_mqtt_sensor,
        mqtt_sensor_state_snapshot,
    )
    from siro.services.presentation.integrated import IntegratedCompanion
    from siro.services.tools.orchestrator import SQLiteToolProposalRepository

    runtime_profile = os.environ.get("SIRO_RUNTIME_PROFILE", "legacy")
    configured = os.environ.get("SIRO_LIVE2D_DIST")
    live2d_dist = Path(configured).resolve() if configured else None
    vrm_dist, vrm_model = vrm_renderer_from_env(os.environ)
    hub = GatewayHub()
    body_transport = WebSocketBodyTransport()
    cloud_key = os.environ.get("SIRO_OPENAI_API_KEY")
    routing = router_enabled(os.environ)
    claude_binary_path = None
    claude_child_env = None
    if routing:
        from siro.services.tools.claude import claude_binary
        from siro.services.tools.execution import restricted_environment

        claude_binary_path = claude_binary()
        claude_child_env = restricted_environment(("SIRO_CLAUDE_BIN", "CLAUDE_CONFIG_DIR"))

    def publish_route(status: RouteStatus) -> None:
        state.routes["model_actual"] = status.label
        if status.notice:
            state.routes["model_notice"] = status.notice
        else:
            state.routes.pop("model_notice", None)
        if status.available_at:
            state.routes["claude_available_at"] = status.available_at
        else:
            state.routes.pop("claude_available_at", None)

    async def notify_route(request: ModelRequest, text: str) -> None:
        await controller.model_route_notice(request.generation_id, text)

    choice = choose_conversation_model(
        os.environ,
        data_dir=data_dir,
        on_status=publish_route,
        on_notice=notify_route,
        cloud_enabled=lambda: bool(state.kill_switches.get("cloud", False)),
        claude_binary=claude_binary_path,
        claude_model_name=claude_model(),
        claude_environment=claude_child_env,
    )
    model: LanguageModel = choice.model
    backend = choice.backend
    privacy = choice.privacy
    selected_provider = choice.measurement if choice.measurement is not None else model
    route_model = model if isinstance(model, ModelRouter) else None
    summary_enabled = (
        runtime_profile == "candidate"
        and os.environ.get("SIRO_CONTEXT_SUMMARY_ENABLED", "1") == "1"
    )
    local_fallback: LanguageModel | None = None
    fallback_model = os.environ.get("SIRO_LOCAL_FALLBACK_OLLAMA_MODEL")
    if route_model is None and fallback_model and privacy is ModelPrivacy.CLOUD_ALLOWED:
        local_fallback = OllamaAdapter(model=fallback_model, thinking=False)
    if runtime_profile == "candidate":
        from siro.adapters.models.failover import FailoverModel

        retry_enabled = os.environ.get("SIRO_MODEL_RETRY_ENABLED", "1")
        if retry_enabled not in {"0", "1"}:
            raise ValueError("SIRO_MODEL_RETRY_ENABLED must be 0 or 1")
        recovery_setting = os.environ.get("SIRO_RATE_LIMIT_RECOVERY_ENABLED", "0")
        if recovery_setting not in {"0", "1"}:
            raise ValueError("SIRO_RATE_LIMIT_RECOVERY_ENABLED must be 0 or 1")
        recovery_enabled = recovery_setting == "1"
        retry_wait_limit = float(os.environ.get("SIRO_RATE_LIMIT_MAX_WAIT_SECONDS", "60"))
        if not 0 <= retry_wait_limit <= 60:
            raise ValueError("SIRO_RATE_LIMIT_MAX_WAIT_SECONDS must be between 0 and 60")

        async def notify_model_retry(request: ModelRequest, seconds: float) -> None:
            await controller.model_retry_wait(request.generation_id, seconds)

        if retry_enabled == "1" and route_model is None:
            model = FailoverModel(
                (model,) if local_fallback is None else (model, local_fallback),
                cloud_indices=frozenset({0})
                if privacy is ModelPrivacy.CLOUD_ALLOWED
                else frozenset(),
                cloud_request_budget=1 if recovery_enabled else 0,
                rate_limit_max_wait_seconds=retry_wait_limit if recovery_enabled else None,
                on_retry=notify_model_retry if recovery_enabled else None,
                on_provider=lambda name: state.routes.__setitem__("model_actual", name),
            )
        from siro.services.agent.context import (
            ContextBudgetModel,
            ContextBudgetUnavailable,
            TokenBudget,
            UnavailableTokenBudget,
        )

        context_max_bytes = int(os.environ.get("SIRO_CONTEXT_MAX_BYTES", "65536"))
        if context_max_bytes < 0:
            raise ValueError("SIRO_CONTEXT_MAX_BYTES must be nonnegative")
        native_enabled = os.environ.get("SIRO_CONTEXT_TOKEN_BUDGET_ENABLED", "1")
        if native_enabled not in {"0", "1"}:
            raise ValueError("SIRO_CONTEXT_TOKEN_BUDGET_ENABLED must be 0 or 1")
        token_budget: TokenBudget | None = None
        if native_enabled == "1" and backend != "offline":
            token_budget = UnavailableTokenBudget()
            if (
                choice.cloud_model == "openai/gpt-oss-20b"
                and urlsplit(
                    os.environ.get("SIRO_OPENAI_BASE_URL", "https://api.groq.com/openai")
                ).hostname
                == "api.groq.com"
                and isinstance(selected_provider, OpenAICompatibleAdapter)
            ):
                from siro.services.agent.native_context import GPTOSSBudget

                tokenizer_directory = Path(
                    os.environ.get(
                        "SIRO_CONTEXT_TOKENIZER_DIR",
                        str(Path(__file__).parents[4] / ".siro-data/tokenizers/gpt-oss-20b"),
                    )
                )
                try:
                    token_budget = GPTOSSBudget(
                        tokenizer_directory,
                        selected_provider.request_payload,
                        context_window=int(os.environ.get("SIRO_CONTEXT_WINDOW_TOKENS", "131072")),
                    )
                except (FileNotFoundError, ContextBudgetUnavailable):
                    # Explicit failure on request, never substitute a byte/token guess.
                    token_budget = UnavailableTokenBudget()
        if context_max_bytes or token_budget is not None:
            model = ContextBudgetModel(
                model,
                max_bytes=context_max_bytes or None,
                token_budget=token_budget,
                summary_enabled=summary_enabled,
            )
    state = GatewayState()
    state.routes["model"] = backend
    if route_model is not None:
        available_at = route_model.claude_available_at()
        if available_at:
            state.routes["claude_available_at"] = available_at
    state.routes["body"] = "websocket"
    local_whisper = os.environ.get("SIRO_WHISPER_MODEL_DIR")
    speech_to_text: SpeechToText | None
    fallback_speech_to_text: SpeechToText | None = None
    if local_whisper and cloud_key and os.environ.get("SIRO_STT_CLOUD_FIRST") == "1":
        from siro.services.audio.local_stt import LocalWhisper

        speech_to_text = GroqWhisper(cloud_key)
        fallback_speech_to_text = LocalWhisper(Path(local_whisper))
    elif local_whisper:
        from siro.services.audio.local_stt import LocalWhisper

        speech_to_text = LocalWhisper(Path(local_whisper))
    else:
        speech_to_text = GroqWhisper(cloud_key) if cloud_key else None
    kokoro_dir = data_dir / "models" / "kokoro"
    kokoro_model = kokoro_dir / "kokoro-v1.0-q4.onnx"
    kokoro_voices = kokoro_dir / "voices-v1.0.bin"
    text_to_speech: SpeechSynthesizer
    project_root = Path(__file__).parents[4]
    qwen_python = data_dir / "qwen-tts-venv" / "bin" / "python"
    qwen_model = data_dir / "models" / "qwen3-tts-0.6b-base"
    qwen_reference = data_dir / "qwen3-siro-anime-daughter-v1.wav"
    qwen_text = "爸爸，你回來啦？我等你好久了。今天有沒有發生什麼有趣的事？"  # noqa: RUF001
    qwen_voice_id = "anime-daughter-v1"
    voice_profile_path = os.environ.get("SIRO_QWEN_VOICE_PROFILE")
    voice_profile = QwenVoiceProfile.load(Path(voice_profile_path)) if voice_profile_path else None
    if voice_profile is not None:
        qwen_reference = voice_profile.reference_wav
        qwen_text = voice_profile.reference_text
        qwen_voice_id = voice_profile.voice_id
    qwen_worker = project_root / "scripts" / "qwen_tts_worker.py"
    if all(path.exists() for path in (qwen_python, qwen_model, qwen_reference, qwen_worker)):
        text_to_speech = QwenReferenceTTS(
            qwen_python,
            qwen_worker,
            qwen_model,
            qwen_reference,
            qwen_text,
            data_dir
            / "tts-cache"
            / (qwen_voice_id if voice_profile else "qwen3-siro-anime-daughter-v1"),
            lifecycle=runtime_profile == "candidate" or voice_profile is not None,
        )
        state.routes["tts"] = "local:qwen3-tts-0.6b-base:" + qwen_voice_id
    elif voice_profile is not None:
        raise ValueError("configured Qwen voice assets are unavailable")
    elif kokoro_model.is_file() and kokoro_voices.is_file():
        text_to_speech = KokoroLocalTTS(str(kokoro_model), str(kokoro_voices))
        state.routes["tts"] = "local:kokoro-82m-zf-xiaobei"
    else:
        text_to_speech = EdgeNeuralTTS()
        state.routes["tts"] = "edge:zh-TW-HsiaoChenNeural"
    # SIRO_TTS_ENGINE=melo (default): the fine-tuned MeloTTS voice, with the voice chosen
    # above kept as an automatic fallback. SIRO_TTS_ENGINE=gsv selects the fine-tuned
    # GPT-SoVITS v2ProPlus voice (SIRO v3), falling back to MeloTTS and then the base voice.
    # SIRO_TTS_ENGINE=qwen restores the previous voice.
    tts_engine = os.environ.get("SIRO_TTS_ENGINE", "melo")
    if tts_engine not in {"gsv", "melo", "qwen"}:
        raise ValueError("SIRO_TTS_ENGINE must be gsv, melo, or qwen")
    if tts_engine in {"gsv", "melo"}:
        from siro.services.audio.melo_tts import FallbackTTS, melo_from_env

        melo = melo_from_env(Path.home(), project_root)
        if melo is not None:
            text_to_speech = FallbackTTS(melo, text_to_speech)
            state.routes["tts"] = (
                f"local:melo-mix-v2:siro-mix{os.environ.get('SIRO_MELO_SPEAKER_MIX', '0.8')}"
                f"+fallback:{state.routes['tts']}"
            )
    state.routes["audio"] = (
        "local:faster-whisper-small"
        if local_whisper
        else "groq:whisper-large-v3-turbo"
        if speech_to_text
        else "disabled"
    )
    if backend != "offline":
        state.setting_sources["model_route"] = "env"
    if speech_to_text is not None:
        state.setting_sources["stt_route"] = "env"
    shared_store = SQLiteStore(data_dir / "siro.db")
    asyncio.run(shared_store.initialize(), loop_factory=loop_factory)
    recap_tasks: list[asyncio.Task[None]] = []
    esp32_relay_token = os.environ.get("SIRO_ESP32_RELAY_TOKEN") or None
    reactions_setting = os.environ.get("SIRO_SENSOR_REACTIONS_ENABLED", "1")
    if reactions_setting not in {"0", "1"}:
        raise ValueError("SIRO_SENSOR_REACTIONS_ENABLED must be 0 or 1")
    sensor_reactions = _sensor_reactions_from_env() if reactions_setting == "1" else None

    async def apply_sensor_effect(effect: str) -> None:
        # `controller` is built later in this function; the relay only fires after startup.
        if effect.startswith("speak:"):
            assert sensor_reactions is not None
            trigger = effect.split(":", 1)[1]
            await controller.react_to_sensor(sensor_reactions.facts(trigger, datetime.now(UTC)))
        elif effect == "listen":
            await hub.broadcast({"type": "sensor_listen"}, urgent=True)
        else:
            await hub.broadcast({"type": "sensor_mode", "quiet": effect == "quiet_on"}, urgent=True)

    on_esp32_http_event: Esp32HttpEventHandler | None = None
    on_esp32_http_state: Callable[[], Awaitable[dict[str, Any]]] | None = None
    if esp32_relay_token is not None:
        if len(esp32_relay_token) < 32:
            raise ValueError("SIRO_ESP32_RELAY_TOKEN must contain at least 32 characters")
        device_id = os.environ.get("SIRO_ESP32_HTTP_DEVICE_ID", "siro-node-01")
        location = os.environ.get("SIRO_ESP32_HTTP_LOCATION") or None
        device_repository = SQLiteDeviceRepository(shared_store)
        device_world = WorldModel(SQLiteWorldRepository(shared_store))
        device_registry = DeviceRegistry(device_repository, device_world)

        async def ensure_http_sensor() -> None:
            existing = await device_repository.get(device_id)
            if existing is not None and existing.descriptor.adapter != "esp32_http":
                raise ValueError("ESP32 HTTP device ID belongs to another adapter")
            if existing is None:
                await device_registry.register(http_sensor_descriptor(device_id, location=location))

        asyncio.run(ensure_http_sensor(), loop_factory=loop_factory)
        projector = Esp32HttpSensorProjector(device_registry, device_id=device_id)
        bedtime = (
            BedtimeTrigger(
                dark_lux=float(os.environ.get("SIRO_DAILY_RECAP_DARK_LUX", "5")),
                zone=ProactivitySettings().timezone,
            )
            if os.environ.get("SIRO_DAILY_RECAP_ESP32", "1") != "0"
            else None
        )
        sensor_tick_task: list[asyncio.Task[None]] = []

        async def sensor_ticks() -> None:
            assert sensor_reactions is not None
            while True:
                await asyncio.sleep(60)
                for effect in sensor_reactions.tick(datetime.now(UTC)):
                    with suppress(Exception):
                        await apply_sensor_effect(effect)

        async def project_and_recap(payload: bytes, *, now: datetime) -> None:
            await projector.handle(payload, now=now)
            event, lux = parse_http_sensor_event(payload, device_id=device_id)
            if bedtime is not None and bedtime.observe(event, lux, now):

                async def recap() -> None:
                    await controller.daily_recap()

                recap_tasks.append(asyncio.create_task(recap()))
            if sensor_reactions is not None:
                if not sensor_tick_task:
                    sensor_tick_task.append(asyncio.create_task(sensor_ticks()))
                for effect in sensor_reactions.handle(event, lux, now):
                    with suppress(Exception):
                        await apply_sensor_effect(effect)

        on_esp32_http_event = project_and_recap

        async def read_esp32_http_state() -> dict[str, Any]:
            return await http_sensor_state_snapshot(
                device_world, device_id=device_id, now=datetime.now(UTC)
            )

        on_esp32_http_state = read_esp32_http_state
    esp32_mqtt: Esp32MqttSubscriber | None = None
    on_esp32_mqtt_state: Callable[[], Awaitable[dict[str, Any]]] | None = None
    if os.environ.get("SIRO_ESP32_MQTT_ENABLED") == "1":
        mqtt_host = os.environ.get("SIRO_ESP32_MQTT_HOST")
        if not mqtt_host:
            raise ValueError("SIRO_ESP32_MQTT_HOST is required when MQTT ingestion is enabled")
        mqtt_device_id = os.environ.get("SIRO_ESP32_MQTT_DEVICE_ID", "siro-node-mqtt-01")
        if mqtt_device_id == os.environ.get("SIRO_ESP32_HTTP_DEVICE_ID", "siro-node-01"):
            raise ValueError("SIRO_ESP32_MQTT_DEVICE_ID must differ from the HTTP device ID")
        mqtt_world = WorldModel(SQLiteWorldRepository(shared_store))
        mqtt_registry = DeviceRegistry(SQLiteDeviceRepository(shared_store), mqtt_world)
        mqtt_repository = SQLiteDeviceRepository(shared_store)

        asyncio.run(
            ensure_mqtt_sensor(
                mqtt_repository,
                mqtt_registry,
                mqtt_device_id,
                os.environ.get("SIRO_ESP32_MQTT_LOCATION") or None,
            ),
            loop_factory=loop_factory,
        )
        esp32_mqtt = Esp32MqttSubscriber(
            mqtt_registry,
            host=mqtt_host,
            port=int(os.environ.get("SIRO_ESP32_MQTT_PORT", "1883")),
            device_id=mqtt_device_id,
            username=os.environ.get("SIRO_ESP32_MQTT_USERNAME") or None,
            password=os.environ.get("SIRO_ESP32_MQTT_PASSWORD") or None,
            diag_log=(
                data_dir / "esp32-diag.jsonl"
                if os.environ.get("SIRO_ESP32_MQTT_DIAG_LOG") == "1"
                else None
            ),
        )

        async def read_esp32_mqtt_state() -> dict[str, Any]:
            return await mqtt_sensor_state_snapshot(
                mqtt_world, device_id=mqtt_device_id, now=datetime.now(UTC)
            )

        on_esp32_mqtt_state = read_esp32_mqtt_state
    memory_service = MemoryService(SQLiteMemoryRepository(shared_store))
    profile_setting = os.environ.get("SIRO_PROFILE_ENABLED", "1")
    if profile_setting not in {"0", "1"}:
        raise ValueError("SIRO_PROFILE_ENABLED must be 0 or 1")
    profile_source = profile_service = None
    if profile_setting == "1" and claude_ready():
        profile_source = SQLiteProfileSource(shared_store)
        profile_service = ProfileService(
            memory_service,
            ClaudePlannerModel(claude_model()),
        )

    from siro.services.tools.browser_session import BrowserSessions
    from siro.services.tools.orchestrator import BROWSER_SESSION_TOOLS

    browser_sessions = None
    if runtime_profile == "candidate":
        browser_setting = os.environ.get("SIRO_BROWSER_SESSION_ENABLED", "1")
        if browser_setting not in {"0", "1"}:
            raise ValueError("SIRO_BROWSER_SESSION_ENABLED must be 0 or 1")
        if browser_setting == "1":
            browser_sessions = BrowserSessions(ScopedBrowserDriver)

    async def browser_tool(url: str) -> dict[str, str]:
        parsed = urlsplit(url)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        async with ScopedBrowserDriver((origin,)) as browser:
            observation = await browser.navigate(url)
        result = {
            "url": observation.url,
            "title": observation.title,
            "text": observation.text[:4000],
            "screen_version": observation.screen_version,
        }
        if observation.blocked_resources:
            result.update(load_status="partial", reason="subresource_denied")
        return result

    async def application_tool(application: str) -> dict[str, str]:
        async def spawn_owned(*argv: str, **options: Any) -> asyncio.subprocess.Process:
            if runtime_profile != "candidate":
                return await asyncio.create_subprocess_exec(*argv, **options)
            from siro.services.tools.execution import _protected_cleanup

            options["start_new_session"] = True
            spawn = asyncio.create_task(asyncio.create_subprocess_exec(*argv, **options))
            try:
                return await asyncio.shield(spawn)
            except asyncio.CancelledError:
                process = await asyncio.shield(spawn)
                await _protected_cleanup(process, [])
                raise

        async def stop_unacknowledged(process: asyncio.subprocess.Process) -> None:
            if runtime_profile == "candidate":
                from siro.services.tools.execution import _protected_cleanup

                await _protected_cleanup(process, [])

        desktop_apps = {
            "files": ("檔案", "org.gnome.Nautilus"),
            "terminal": ("終端機", "org.gnome.Ptyxis"),
            "settings": ("設定", "org.gnome.Settings"),
            "calculator": ("計算機", "org.gnome.Calculator"),
            "text-editor": ("文字編輯器", "org.gnome.TextEditor"),
            "chrome": ("Google Chrome", "google-chrome"),
            "vscode": ("Visual Studio Code", "code"),
        }
        if application == "firefox":
            executable = "/usr/bin/firefox"
            if not Path(executable).is_file():
                raise FileNotFoundError(executable)
            process = await spawn_owned(
                executable,
                "--new-window",
                "about:blank",
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
                start_new_session=True,
            )
            acknowledged = False
            try:
                await asyncio.sleep(2)
                if process.returncode not in {None, 0}:
                    raise RuntimeError(f"Firefox launcher exited with {process.returncode}")
                probe = await spawn_owned(
                    "pgrep",
                    "-x",
                    "firefox",
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                try:
                    stdout, _ = await probe.communicate()
                finally:
                    if probe.returncode is None:
                        await stop_unacknowledged(probe)
                pids = stdout.decode().split()
                if not pids:
                    raise RuntimeError("Firefox process readback failed")
                acknowledged = True
                return {"application": "Firefox", "state": "running", "pid": pids[0]}
            finally:
                if not acknowledged:
                    await stop_unacknowledged(process)
        spec = desktop_apps.get(application)
        if spec is None:
            raise ValueError("application is not allowlisted")
        display_name, desktop_id = spec
        process = await spawn_owned(
            "/usr/bin/gtk-launch",
            desktop_id,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        acknowledged = False
        try:
            returncode = await asyncio.wait_for(process.wait(), timeout=15)
            if returncode != 0:
                raise RuntimeError(f"desktop launcher exited with {returncode}")
            acknowledged = True
            return {"application": display_name, "state": "launch-confirmed"}
        finally:
            if not acknowledged:
                await stop_unacknowledged(process)

    async def execute_browser(arguments: dict[str, object]) -> object:
        url = arguments.get("url")
        if not isinstance(url, str):
            raise ValueError("browser.navigate+read requires a URL")
        return await browser_tool(url)

    async def execute_application(arguments: dict[str, object]) -> object:
        application = arguments.get("application")
        if not isinstance(application, str):
            raise ValueError("process.start requires an application")
        return await application_tool(application)

    # Controller, executor and TTS share the frozen startup profile.

    async def execute_computer(
        arguments: dict[str, object], context: ExecutionContext | None = None
    ) -> object:
        raw_argv = arguments.get("argv")
        if (
            not isinstance(raw_argv, list)
            or not raw_argv
            or len(raw_argv) > 64
            or not all(isinstance(item, str) and item for item in raw_argv)
        ):
            raise ValueError("computer.execute requires 1-64 non-empty argv strings")
        argv = tuple(raw_argv)
        if argv[0] in {"sudo", "doas", "pkexec"}:
            raise PermissionError("privileged execution profile is not enabled")
        if len(argv) >= 2 and argv[0] in {"sh", "bash", "dash", "zsh"} and argv[1] == "-c":
            raise PermissionError("shell command strings are not accepted; use direct argv")
        raw_cwd = arguments.get("cwd", str(Path.home()))
        if not isinstance(raw_cwd, str):
            raise ValueError("computer.execute cwd must be a path string")
        cwd = Path(raw_cwd).expanduser().resolve(strict=True)
        timeout = arguments.get("timeout_seconds", 30)
        if not isinstance(timeout, int) or not 1 <= timeout <= 120:
            raise ValueError("computer.execute timeout must be between 1 and 120 seconds")
        detach = arguments.get("detach", False)
        if not isinstance(detach, bool):
            raise ValueError("computer.execute detach must be boolean")
        from siro.services.tools.execution import restricted_environment

        child_env = restricted_environment()
        if runtime_profile == "candidate":
            from siro.services.tools.execution import execute_bounded_argv

            if context is not None:
                deadline = asyncio.get_running_loop().time() + timeout
                context = replace(
                    context,
                    deadline=deadline
                    if context.deadline is None
                    else min(deadline, context.deadline),
                )
            return await execute_bounded_argv(
                argv,
                cwd=cwd,
                environment=child_env,
                timeout=timeout,
                detach=detach,
                context=context,
                sample_network=True,
            )
        process = await asyncio.create_subprocess_exec(
            *argv,
            cwd=cwd,
            env=child_env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL if detach else asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL if detach else asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        if detach:
            await asyncio.sleep(0.25)
            return {"argv": list(argv), "pid": process.pid, "state": "started"}
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=timeout)
        except TimeoutError:
            process.kill()
            await process.wait()
            raise TimeoutError("computer.execute exceeded its timeout") from None
        output_limit = 64 * 1024
        return {
            "argv": list(argv),
            "cwd": str(cwd),
            "returncode": process.returncode,
            "stdout": stdout[:output_limit].decode(errors="replace"),
            "stderr": stderr[:output_limit].decode(errors="replace"),
            "truncated": len(stdout) > output_limit or len(stderr) > output_limit,
        }

    from siro.services.tools.workspace import WORKSPACE_TOOLS

    workspace = (
        WorkspaceRuntime(
            Path(os.environ.get("SIRO_WORKSPACE_DIR", str(data_dir / "workspace"))),
            Path(
                os.environ.get(
                    "SIRO_RUNTIME_BINARY", str(project_root / "target/debug/siro-runtime")
                )
            ),
        )
        if runtime_profile == "candidate" and os.environ.get("SIRO_WORKSPACE_ENABLED", "1") == "1"
        else None
    )

    handlers: dict[str, ToolExecutor] = {
        "browser.navigate+read": execute_browser,
        "process.start": execute_application,
        "computer.execute": execute_computer,
    }

    async def browser_without_context(arguments: dict[str, object]) -> object:
        raise PermissionError("browser requires session context")

    async def session_browser(
        action: str, arguments: dict[str, object], context: ExecutionContext
    ) -> object:
        if browser_sessions is None:
            raise RuntimeError("browser sessions disabled")
        return await browser_sessions.execute(action, arguments, context)

    browser_contextual = {}
    if browser_sessions is not None:
        for action in ("navigate+read", "read", "fill", "click", "close"):
            name = "browser." + action
            handlers[name] = browser_without_context
            browser_contextual[name] = partial(session_browser, action)

    # Claude (Haiku) is a tool SIRO's own model may call; it only runs while the cloud switch is on.
    claude_tool_model = claude_model()
    claude_contextual = {}
    if runtime_profile == "candidate" and os.environ.get("SIRO_CLAUDE_ENABLED", "1") == "1":
        handlers[CLAUDE_TOOL] = browser_without_context
        claude_contextual[CLAUDE_TOOL] = partial(ask_claude, model=claude_tool_model)

    # Optional web search (SIRO_WEB_SEARCH); a bad setting disables it instead of blocking startup.
    web_search = None
    if runtime_profile == "candidate":
        try:
            web_search = WebSearch.from_env(os.environ)
        except ValueError as error:
            logging.getLogger(__name__).warning("web search disabled: %s", error)
    if web_search is not None:
        handlers[WEB_SEARCH_TOOL] = web_search.execute

    # Desktop control exists only with SIRO_COMPUTER_TOKEN; the owner's tray switch still gates use.
    computer_runs = computer_shared_runs() if runtime_profile == "candidate" else None
    if computer_runs is not None:
        handlers.update(computer_tool.computer_handlers(computer_runs))

    # SIRO's own hands on ordinary apps (UI Automation, tools/siro-hands); SIRO_HANDS=0 removes it.
    hands = hands_tool.from_env(data_dir) if runtime_profile == "candidate" else None
    if hands is not None:
        handlers.update(hands.handlers())

    # The cloud brain (SIRO_BRAIN=1): the claude CLI in a resident workspace (brain.task).
    brain = (
        brain_service.BrainService.from_env(data_dir) if runtime_profile == "candidate" else None
    )
    if brain is not None:
        handlers.update(brain.handlers())

    workspace_contextual = {}
    if workspace is not None:
        for definition in WORKSPACE_TOOLS:
            handlers[definition.name] = browser_without_context
            workspace_contextual[definition.name] = partial(workspace.execute, definition.name)

    definitions = {definition.name: definition for definition in DEFAULT_MODEL_TOOLS}
    if workspace is not None:
        definitions.update({d.name: d for d in WORKSPACE_TOOLS})
    if browser_sessions is not None:
        definitions.update({d.name: d for d in BROWSER_SESSION_TOOLS})
    definitions[CLAUDE_TOOL] = CLAUDE_DEFINITION
    if web_search is not None:
        definitions[WEB_SEARCH_TOOL] = WEB_SEARCH_DEFINITION
    if computer_runs is not None:
        definitions.update(computer_tool.DEFINITIONS)
    if hands is not None:
        definitions.update(hands.definitions())
    if brain is not None:
        definitions.update(brain.definitions())

    readiness = partial(
        tool_readiness,
        kill_switch=lambda key: state.kill_switches[key],
        computer_runs=computer_runs,
        workspace=workspace,
        claude_ready=claude_ready,
    )
    catalog = (
        build_tool_catalog(
            handlers=handlers,
            definitions=definitions,
            execute_computer=execute_computer,
            contextual=(browser_contextual, workspace_contextual, claude_contextual),
            readiness=readiness,
            browser_sessions_enabled=browser_sessions is not None,
        )
        if runtime_profile == "candidate"
        else None
    )
    skill_candidates = (
        SkillCandidatePreparer(catalog)
        if runtime_profile == "candidate" and catalog is not None
        else None
    )
    skill_registry = SQLiteSkillRegistry(shared_store)
    skill_activation = (
        SkillActivationOwner(
            catalog,
            skill_registry,
            SkillDispatcher(skill_registry, WorkerSupervisor(profile="python-stdlib-single")),
            data_dir / "approved-skills",
        )
        if runtime_profile == "candidate" and catalog is not None
        else None
    )
    tool_orchestrator = ToolOrchestrator(
        SQLiteToolProposalRepository(shared_store),
        handlers,
        contextual_executors={
            "computer.execute": execute_computer,
            **browser_contextual,
            **workspace_contextual,
            **claude_contextual,
        }
        if runtime_profile == "candidate"
        else None,
        catalog=catalog,
    )
    session_restore_enabled = True
    if runtime_profile == "candidate":
        restore_setting = os.environ.get("SIRO_SESSION_RESTORE_ENABLED", "1")
        if restore_setting not in {"0", "1"}:
            raise ValueError("SIRO_SESSION_RESTORE_ENABLED must be 0 or 1")
        session_restore_enabled = restore_setting == "1"
    memory_ingress_enabled = True
    if runtime_profile == "candidate":
        memory_setting = os.environ.get("SIRO_MEMORY_INGRESS_ENABLED", "1")
        if memory_setting not in {"0", "1"}:
            raise ValueError("SIRO_MEMORY_INGRESS_ENABLED must be 0 or 1")
        memory_ingress_enabled = memory_setting == "1"
    touch_setting = os.environ.get("SIRO_TOUCH_REPLY_ENABLED", "1")
    if touch_setting not in {"0", "1"}:
        raise ValueError("SIRO_TOUCH_REPLY_ENABLED must be 0 or 1")
    work_context = WorkContext(
        ScopeStore(data_dir / "work-context-scope.json"),
        clock=lambda: datetime.now(UTC),
        vision=PixelScreenAnalyzer(),
    )
    context_run = powershell_runner()
    context_observers: list[AppObserver | ScreenObserver] = (
        [
            AppObserver(work_context, context_run),
            ScreenObserver(work_context, screen_capture(context_run)),
        ]
        if context_run is not None and runtime_profile == "candidate"
        else []
    )
    work_context.providers = bool(context_observers)
    planner_factory = None
    planner_schemas = (
        {tool.name: tool.input_schema for tool in WORKSPACE_TOOLS} if workspace is not None else {}
    )
    if (
        planner_enabled(default="1" if runtime_profile == "candidate" else "0")
        and planner_schemas
        and claude_ready()
    ):
        planner_model = claude_model()

        def planner_factory(runs: SQLiteAgentRunRepository) -> Coordinator:
            return Coordinator(
                ClaudePlannerModel(planner_model),
                OrchestratorToolPort(tool_orchestrator, runs, backend=f"claude:{planner_model}"),
                read_tools=planner_schemas,
                expected_models=frozenset({planner_model}),
            )

    chat_model = model
    controller_privacy = privacy
    if brain is not None and (brain_service.chat_route_claude() or brain_service.chat_route_agy()):
        # Chat answers through Claude or agy; prompts are built cloud-safe (memories not marked
        # cloud_allowed stay out), and local model takes over on any failure.
        chat_model = brain.wrap_chat(
            model, data_dir, cloud_enabled=lambda: bool(state.kill_switches.get("cloud", False))
        )
        controller_privacy = ModelPrivacy.CLOUD_ALLOWED
    elif brain_service.chat_route_agy():
        chat_model = brain_service.wrap_agy_chat(
            model, data_dir, cloud_enabled=lambda: bool(state.kill_switches.get("cloud", False))
        )
        controller_privacy = ModelPrivacy.CLOUD_ALLOWED
    controller = IntegratedCompanion(
        data_dir,
        chat_model,
        hub,
        MinimalWebBodyAdapter(body_transport),
        privacy=controller_privacy,
        tool_orchestrator=tool_orchestrator,
        runtime_profile=runtime_profile,
        agent_planner_factory=planner_factory,
        session_restore_enabled=session_restore_enabled,
        memory_ingress_enabled=memory_ingress_enabled,
        summary_enabled=summary_enabled,
        touch_replies=TouchReplies(enabled=touch_setting == "1"),
        situation_lines=work_context.prompt_lines,
        auto_authorize=lambda: state.authorization_mode == "full" and state.kill_switches["tools"],
    )
    if route_model is not None:
        controller.turn_privacy_for = route_model.turn_privacy
        controller.chat_turn_to_groq = route_model.chat_turn_to_groq

    self_owner = (
        SelfActivityOwner(
            SQLiteAgentRunRepository(shared_store),
            tool_orchestrator,
            model,
            allowed=lambda: state.kill_switches["tools"],
            close_browser=browser_sessions.close_session if browser_sessions is not None else None,
            state_path=data_dir / "self-activity-state.json",
        )
        if runtime_profile == "candidate"
        else None
    )

    task_setting = os.environ.get("SIRO_GOAL_TASKS_ENABLED", "1")
    if task_setting not in {"0", "1"}:
        raise ValueError("SIRO_GOAL_TASKS_ENABLED must be 0 or 1")
    read_tasks = (
        ReadTaskOwner(
            shared_store,
            workspace,
            busy=lambda: (
                controller.foreground_active
                or any(
                    turn["state"] in {"responding", "awaiting_approval"}
                    for turn in state.active_turns.values()
                )
            ),
            allowed=lambda: state.kill_switches["tools"],
        )
        if runtime_profile == "candidate" and workspace is not None and task_setting == "1"
        else None
    )

    organizer = (
        MemoryOrganizer(
            memory_service,
            lambda: controller.foreground_active or (read_tasks is not None and read_tasks.busy),
            enabled=os.environ.get("SIRO_MEMORY_ORGANIZATION_ENABLED", "1") == "1",
        )
        if runtime_profile == "candidate"
        else None
    )

    profile_auto = None
    if profile_service is not None and profile_source is not None:
        auto_setting = os.environ.get("SIRO_PROFILE_AUTO", "1")
        if auto_setting not in {"0", "1"}:
            raise ValueError("SIRO_PROFILE_AUTO must be 0 or 1")
        if auto_setting == "1":
            profile_auto = ProfileAuto(
                profile_service,
                profile_source,
                lambda: (
                    controller.foreground_active or (read_tasks is not None and read_tasks.busy)
                ),
            )

    self_setting = os.environ.get("SIRO_SELF_ACTIVITY_ENABLED", "1")
    if self_setting not in {"0", "1"}:
        raise ValueError("SIRO_SELF_ACTIVITY_ENABLED must be 0 or 1")

    async def own_preferences() -> tuple[str, ...]:
        items = await SQLiteAffectRepository(shared_store).preferences("siro", "siro")
        return tuple(
            item.subject for item in items if item.status == "committed" and item.polarity > 0
        )

    self_notes_service = (
        SelfNotes(shared_store, data_dir / "self-notes-shared.json")
        if self_owner is not None
        else None
    )
    if self_notes_service is not None:
        controller.self_activity_lines = self_notes_service.recent_lines

    async def recap_summary(prompt: str) -> str:
        if not (state.kill_switches["cloud"] and claude_ready()):
            raise RuntimeError("cloud summary unavailable")
        result = await ask_claude(
            {"task": prompt}, model=claude_tool_model, prefix="", limit=6000, search=False
        )
        return str(result["answer"])

    controller.recap_summarizer = recap_summary

    async def ask_curation(
        prompt: str, *, max_tokens: int = 200, timeout: float = 30.0
    ) -> str | None:
        # Default privacy is local-only: curation never goes to a cloud route.
        request = ModelRequest(prompt, str(uuid4()), max_output_tokens=max_tokens)
        cancellation = CancellationToken()
        parts: list[str] = []

        async def collect() -> None:
            async for chunk in model.stream(request, cancellation):
                if chunk.kind == "text":
                    parts.append(chunk.text)

        try:
            await asyncio.wait_for(collect(), timeout)
        except Exception:
            cancellation.cancel()
            return None
        return "".join(parts)

    async def ask_reflection(prompt: str) -> str | None:
        # A 60-message reflection lists every supporting index: 200 tokens truncated the reply
        # (ProviderOutputTruncated) and the live run on 2026-10-29 recorded model_unavailable.
        return await ask_curation(prompt, max_tokens=1000, timeout=120.0)

    curation = MemoryCurationDryRun(
        memory_service,
        ask_curation,
        data_dir / "memory-curation" / "dry-run.jsonl",
        busy=lambda: controller.foreground_active or controller.planning,
    )

    async def observe_memory(memory: Memory, source: str, explicit: bool) -> None:
        try:
            await curation.observe(memory, source, explicit=explicit)
        except Exception:
            logging.getLogger(__name__).exception("memory curation dry-run failed")

    controller.memory_observer = observe_memory
    reflection = None
    if os.environ.get("SIRO_REFLECTION", "1") != "0":
        reflection = Reflection(
            shared_store,
            Consolidator(SQLiteConsolidationRepository(shared_store)),
            ask_reflection,
            data_dir / "memory-curation" / "reflection.jsonl",
            busy=lambda: controller.foreground_active or controller.planning,
        )

    async def share_finished_note() -> None:
        assert self_notes_service is not None
        for run_id in (await self_notes_service.unshared())[:1]:
            note = await self_notes_service.note(run_id)
            if note is not None:
                await controller.share_self_note(
                    brief_text(note), "", speak=False, remembered=share_text(note)[0]
                )
                self_notes_service.mark_shared(run_id)
                # Owner decision: sourced notes go into memory by themselves (short, deletable).
                stored = None
                with suppress(Exception):
                    stored = await remember_note(memory_service, note)
                if stored is not None:
                    await observe_memory(stored, "siro.self-research", False)

    self_scheduler = (
        SelfActivityScheduler(
            self_owner,
            InterestPicker(shared_store, model, own_preferences),
            shared_store,
            quiet=lambda: (
                not work_context.may_interrupt()
                or (sensor_reactions is not None and sensor_reactions.quiet)
            ),
            share=share_finished_note,
            foreground=lambda: (
                controller.foreground_active
                or (read_tasks is not None and read_tasks.busy)
                or any(
                    turn["state"] in {"responding", "awaiting_approval"}
                    for turn in state.active_turns.values()
                )
            ),
        )
        if self_owner is not None and self_setting == "1"
        else None
    )

    reminder_service = (
        ReminderService(data_dir / "reminders.json", controller.deliver_reminder)
        if reminders_enabled()
        else None
    )
    controller.reminders = reminder_service

    if planner_factory is not None:
        controller.auto_plan_classifier = claude_classifier(planner_model)
    if claude_ready():
        controller.addressee_classifier = addressee_classifier(claude_model())

    async def recap_daily() -> None:
        # Opt-in only (SIRO_DAILY_RECAP_ENABLED=1); manual /v1/recap always works.
        hour, minute = (int(part) for part in recap_time.split(":"))
        zone = ZoneInfo(ProactivitySettings().timezone)
        started = datetime.now(zone)
        # Started after the hour: wait for tomorrow instead of firing on every restart.
        last: date | None = (
            started.date() if (started.hour, started.minute) >= (hour, minute) else None
        )
        while True:
            await asyncio.sleep(30)
            local = datetime.now(zone)
            if (local.hour, local.minute) >= (hour, minute) and last != local.date():
                last = local.date()
                with suppress(Exception):
                    await controller.daily_recap()

    routine_setting = os.environ.get("SIRO_ROUTINE_ENABLED", "1")
    if routine_setting not in {"0", "1"}:
        raise ValueError("SIRO_ROUTINE_ENABLED must be 0 or 1")
    routine_watcher = RoutineWatcher(shared_store, zone=ProactivitySettings().timezone)

    # The same board may report over MQTT and, as fallback, HTTP: it is one node for health.
    node_groups: dict[str, str] = {}
    if esp32_mqtt is not None and esp32_relay_token is not None:
        node_groups = {device_id: "esp32-node", mqtt_device_id: "esp32-node"}
    node_health = NodeHealthWatcher(SQLiteDeviceRepository(shared_store), groups=node_groups)

    async def watch_routine() -> None:
        while True:
            await asyncio.sleep(120)
            with suppress(Exception):
                for facts in await node_health.check():
                    await controller.react_to_sensor(facts)
            with suppress(Exception):
                routine_facts = await routine_watcher.check()
                if routine_facts is not None:
                    now = datetime.now(UTC)
                    view = await routine_watcher.view(now)
                    zone = ProactivitySettings().timezone
                    routine_facts["scene"] = detect_scene(view, now=now, zone=zone)
                    chat = await last_chat_at(shared_store)
                    routine_facts["home"] = judge_home(view, last_chat=chat, now=now)[0]
                    await controller.react_to_sensor(routine_facts)

    async def owner_around() -> bool:
        now = datetime.now(UTC)
        home, why = judge_home(
            await routine_watcher.view(now), last_chat=await last_chat_at(shared_store), now=now
        )
        return home == "home" and why in {"recent_chat", "recent_motion"}

    async def untold_notes() -> list[dict[str, object]]:
        assert self_notes_service is not None
        found = [await self_notes_service.note(i) for i in await self_notes_service.unshared()]
        return [note for note in found if note is not None]

    agenda = (
        Agenda(
            data_dir,
            say=controller.say_agenda,
            present=owner_around,
            busy=lambda: (
                controller.foreground_active
                or not work_context.may_interrupt()
                or (sensor_reactions is not None and sensor_reactions.quiet)
                or (read_tasks is not None and read_tasks.busy)
            ),
            reminders=reminder_service.history if reminder_service is not None else None,
            notes=untold_notes if self_notes_service is not None else None,
            mark_told=lambda item: (
                self_notes_service.mark_shared(item["ref"]["run_id"])
                if self_notes_service is not None
                else None
            ),
        )
        if agenda_enabled()
        else None
    )
    if agenda is not None:
        controller.on_owner_text = agenda.owner_said
    if brain is not None:

        async def brain_deliver(text: str, spoken: str, remembered: str) -> None:
            await controller.share_self_note(text, spoken, remembered=remembered)

        brain.deliver = brain_deliver
        controller.brain_context = brain.memory_context

    recap_time = os.environ.get("SIRO_DAILY_RECAP_TIME", "23:00")

    async def start_controller() -> None:
        await controller.startup()
        if esp32_mqtt is not None:
            esp32_mqtt.start()
        if reminder_service is not None:
            reminder_service.start()
        if os.environ.get("SIRO_DAILY_RECAP_ENABLED") == "1":
            recap_tasks.append(asyncio.create_task(recap_daily()))
        if routine_setting == "1":
            recap_tasks.append(asyncio.create_task(watch_routine()))
        if agenda is not None:
            recap_tasks.append(asyncio.create_task(agenda.run()))
        if organizer is not None:
            await organizer.start()
        if reflection is not None:
            await reflection.start()
        if profile_auto is not None:
            await profile_auto.start()
        if workspace is not None:
            await workspace.start()
        if browser_sessions is not None:
            await browser_sessions.start()
        if self_scheduler is not None:
            self_scheduler.start()
        for observer in context_observers:
            observer.start()

    async def stop_controller() -> None:
        if esp32_mqtt is not None:
            await esp32_mqtt.close()
        for task in recap_tasks:
            task.cancel()
        for observer in context_observers:
            await observer.close()
        if reminder_service is not None:
            await reminder_service.close()
        if self_scheduler is not None:
            await self_scheduler.close()
        if self_owner is not None:
            await self_owner.close()
        try:
            if profile_auto is not None:
                await profile_auto.close()
            if organizer is not None:
                await organizer.close()
            if reflection is not None:
                await reflection.close()
        finally:
            try:
                if browser_sessions is not None:
                    await browser_sessions.close()
            finally:
                if workspace is not None:
                    await workspace.close()

    def product_features() -> dict[str, object]:
        return {
            "summary": {
                "enabled": summary_enabled,
                "mode": "extractive",
                "history_pairs": 24 if summary_enabled else 6,
                "budget_compactions": getattr(model, "summarized_requests", 0),
            },
            "memory_organization": {"enabled": organizer is not None and organizer.enabled},
            "workspace": {
                "enabled": workspace is not None,
                "available": workspace is not None and workspace.available,
                "directory": str(workspace.root) if workspace is not None else None,
                "error": workspace.error if workspace is not None else None,
            },
            "goal_tasks": {"enabled": read_tasks is not None, "profile": "document-checklist-v1"},
        }

    async def cancel_controller(turn_id: str, reason: str) -> None:
        if runtime_profile == "candidate" and turn_id != "active":
            # Keep the HTTP contract; map its existing turn ID to the owned session.
            sessions = [
                session_id
                for session_id, turn in state.active_turns.items()
                if turn["turn_id"] == turn_id
            ]
            for session_id in sessions:
                await controller.cancel(turn_id, reason, session_id=session_id)
                if browser_sessions is not None:
                    await browser_sessions.close_session(session_id)
            return
        await controller.cancel(turn_id, reason)
        if browser_sessions is not None:
            await browser_sessions.clear()

    async def stop_activity(activity_id: str) -> dict[str, object]:
        if self_owner is not None and await self_owner.stop(
            "owner stopped this activity", run_id=activity_id
        ):
            view = await ActivityMonitor(shared_store).get(activity_id)
            return {"status": "cancelling", "state": None if view is None else view["state"]}
        result = await controller.stop_activity(activity_id, "owner stopped this activity")
        session_id = result.pop("session_id", None)
        if isinstance(session_id, str) and browser_sessions is not None:
            await browser_sessions.close_session(session_id)
        return result

    log_directory = os.environ.get("SIRO_LOG_DIR")
    if log_directory:
        directory = Path(log_directory)
        directory.mkdir(parents=True, exist_ok=True)
        handler = TimedRotatingFileHandler(
            directory / "siro.log", when="midnight", backupCount=14, encoding="utf-8"
        )
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
        logging.basicConfig(level=logging.INFO, handlers=[handler])
    port_text = os.environ.get("SIRO_GATEWAY_PORT", "8000")
    try:
        port = int(port_text)
    except ValueError as error:
        raise ValueError("SIRO_GATEWAY_PORT must be an integer") from error
    if not 1024 <= port <= 65535:
        raise ValueError("SIRO_GATEWAY_PORT must be between 1024 and 65535")
    uvicorn.run(
        create_app(
            state=state,
            hub=hub,
            verified_release=verified_release,
            read_task_owner=read_tasks,
            runtime_profile=runtime_profile,
            configuration_source="gateway_env_and_defaults",
            allowed_origins={f"http://127.0.0.1:{port}", f"http://localhost:{port}"},
            body_transport=body_transport,
            memory_service=memory_service,
            profile_service=profile_service,
            profile_source=profile_source,
            profile_auto=profile_auto,
            speech_to_text=speech_to_text,
            fallback_speech_to_text=fallback_speech_to_text,
            text_to_speech=text_to_speech,
            live2d_dist=live2d_dist,
            vrm_dist=vrm_dist,
            vrm_model=vrm_model,
            on_startup=start_controller,
            on_shutdown=stop_controller,
            feature_status=product_features,
            on_recovery=controller.recovery_readback,
            on_activity_snapshot=controller.activity_snapshot,
            on_activity_changes=controller.activity_changes,
            on_activity_stop=stop_activity,
            self_activity=self_owner,
            work_context=work_context,
            self_notes=self_notes_service,
            on_share_note=controller.share_self_note,
            on_recap=controller.daily_recap,
            on_improvement_proposal=controller.improvement_proposal,
            on_turn=controller.respond,
            memory_organizer=organizer,
            memory_curation=curation,
            reflection=reflection,
            on_memory_confirm=controller.confirm_memory,
            workspace_service=workspace,
            on_memory_invalidated=controller.invalidate_memory_context,
            on_cancel=cancel_controller,
            on_body_touch=controller.react_to_touch,
            on_memory_correction=controller.memory_corrected,
            on_tool_result=controller.continue_after_tool,
            on_browser_tool=browser_tool,
            on_application_tool=application_tool,
            tool_orchestrator=tool_orchestrator,
            skill_candidates=skill_candidates,
            skill_activation=skill_activation,
            desktop_settings_path=data_dir / "desktop-settings.json",
            on_esp32_http_event=on_esp32_http_event,
            on_esp32_http_state=on_esp32_http_state,
            on_esp32_mqtt_state=on_esp32_mqtt_state,
            esp32_relay_token=esp32_relay_token,
            esp32_ota_image=Path(ota_image)
            if (ota_image := os.environ.get("SIRO_ESP32_OTA_IMAGE"))
            else None,
            esp32_ota_version=os.environ.get("SIRO_ESP32_OTA_VERSION") or None,
            computer_router=computer_router_from_env(),
            self_versions_router=self_versions_router_from_env(),
            evolve_router=evolve_router_from_env(),
            agenda_router=agenda_router_for(agenda) if agenda is not None else None,
            brain_router=brain_service.build_router(brain_service.current()),
        ),
        host="127.0.0.1",
        port=port,
        log_level="info",
        log_config=None if log_directory else uvicorn.config.LOGGING_CONFIG,
        # Uvicorn's importer accepts this callable; its published loop annotation is narrower.
        loop=loop_factory,  # type: ignore[arg-type]
    )
