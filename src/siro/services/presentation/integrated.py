"""Product integration layer joining gateway, persistent Core, model, and body."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

from siro.adapters.body.web import MinimalWebBodyAdapter
from siro.adapters.models.claude_resident import resident_enabled
from siro.agenda import followup
from siro.agenda.core import clean_line as clean_agenda_line
from siro.companion.runtime import CompanionRuntime, bind_shared_runtime, shared_runtime
from siro.config import ProactivitySettings
from siro.contracts.events import (
    MemoryCorrectedEvent,
    MemoryCorrectedPayload,
    Priority,
    UserTextEvent,
    UserTextPayload,
)
from siro.contracts.events import Privacy as EventPrivacy
from siro.core.affect import AffectSystem, SelfConcern, concern_outcome_from_text
from siro.core.companion import CompanionCore
from siro.core.context import asks_about_research
from siro.core.conversation import ConversationEngine, TurnState
from siro.core.expression import ExpressionDecision, ExpressionPolicy, expression_context_from_text
from siro.core.identity import IdentityService, ImmutableCore
from siro.core.memory import LIVE_CONTEXT_MARKER, Memory, MemoryKind, MemoryService, assemble_prompt
from siro.core.memory_autonomy import (
    CONTEXT_MESSAGES,
    AutonomousMemory,
    Nomination,
    contextual_nomination_prompt,
    memory_nomination_prompt,
    parse_contextual_nominations,
    parse_nominations,
)
from siro.core.motion_cues import MotionCue, body_message, motion_cues_enabled, research_capability
from siro.core.preferences import extract_explicit_preference
from siro.core.relationships import (
    RelationshipEvent,
    RelationshipSystem,
    relationship_event_from_text,
)
from siro.core.sensor_reactions import decide_sensor_line
from siro.core.touch import (
    TOUCH_REPLY_SECONDS,
    TOUCH_REPLY_TOKENS,
    Touch,
    TouchMemory,
    TouchReplies,
    clean_touch_line,
    touch_prompt,
    touch_prosody,
    touch_template,
)
from siro.persistence.affect import Preference, SQLiteAffectRepository
from siro.persistence.conversation import SQLiteConversationRepository
from siro.persistence.memory import SQLiteMemoryRepository
from siro.persistence.relationships import SQLiteRelationshipRepository
from siro.persistence.sqlite import SQLiteStore
from siro.persistence.state import SQLiteIdentityRepository
from siro.ports.body import EmotionIntent, GestureIntent, LookIntent, SpeechIntent
from siro.ports.models import (
    CancellationToken,
    LanguageModel,
    ModelMessage,
    ModelRequest,
    Privacy,
    ToolCall,
    ToolDefinition,
)
from siro.services.activity.monitor import ACTIVE_STATES, ActivityMonitor
from siro.services.affect.coordinator import AffectCoordinator
from siro.services.agent.addressee import (
    OVERHEARD_TRACE_PREFIX,
    Audience,
    Context,
    addressee_enabled,
    judge,
)
from siro.services.agent.addressee import Classifier as AddresseeClassifier
from siro.services.agent.auto_plan import Classifier, auto_plan_enabled, should_plan
from siro.services.agent.checkpoints import SQLiteCheckpointRepository
from siro.services.agent.coordinator import Coordinator
from siro.services.agent.daily_recap import build_recap
from siro.services.agent.planning import PlanReport
from siro.services.agent.planning_adapters import planner_enabled
from siro.services.agent.reminders import (
    Reminder,
    ReminderService,
    intent_prompt,
    may_hold_event,
    parse_intent,
    spoken_text,
)
from siro.services.agent.resume import (
    CURRENT_SESSION,
    ResumeWorker,
    make_checkpoint_hook,
    resume_enabled,
)
from siro.services.agent.runs import AgentRunState, SQLiteAgentRunRepository
from siro.services.agent.tool_decision import DecidedToolModel, ToolDecider, decided_tool_call
from siro.services.computer_use.intent import unavailable_hint
from siro.services.computer_use.router import recent_user_texts, route_tools
from siro.services.presentation.gateway import GatewayHub
from siro.services.tools.execution import ExecutionCleanupError
from siro.services.tools.orchestrator import (
    DEFAULT_MODEL_TOOLS,
    PriorOutcomeUnknown,
    ProposalState,
    ToolOrchestrator,
    ToolProposal,
)

_AGENT_TOOLS = DEFAULT_MODEL_TOOLS
_CAPABILITY_BLOCK_START = "\n\n[SIRO_TOOL_CAPABILITIES_V1]\n"
_CAPABILITY_BLOCK_END = "\n[/SIRO_TOOL_CAPABILITIES_V1]"

_EMOTION_COMMANDS = {
    "生氣": ("angry", "現在示範生氣的表情。"),
    "開心": ("happy", "現在示範開心的表情。"),
    "笑": ("happy", "現在示範開心的表情。"),
    "難過": ("sad", "現在示範難過的表情。"),
    "傷心": ("sad", "現在示範難過的表情。"),
    "驚訝": ("surprised", "現在示範驚訝的表情。"),
    "恢復表情": ("neutral", "已恢復平常的表情。"),
}


def _emotion_command(text: str) -> tuple[str, str] | None:
    if not any(word in text for word in ("表情", "看看", "給我看", "變成", "一個")):
        return None
    return next((value for key, value in _EMOTION_COMMANDS.items() if key in text), None)


def _local_status_command(text: str) -> tuple[str, str] | None:
    normalized = "".join(text.lower().split())
    if any(phrase in normalized for phrase in ("測試聲音", "聲音測試", "試一下聲音")):
        return (
            "happy",
            "爸爸，我有聽見。這是希洛現在的聲音，你覺得今天的我聽起來怎麼樣？",  # noqa: RUF001
        )
    if "gateway" in normalized and any(word in normalized for word in ("本機", "測試", "狀態")):
        return "neutral", "SIRO 本機 Gateway 已連線。文字與角色控制通道均正常。"
    return None


MAX_PENDING_MEMORIES = 20
SPEECH_TRACE_PREFIX = "speech:"


async def _no_nominations(_text: str) -> list[str]:
    return []


def _plan_goal(text: str) -> str | None:
    stripped = text.strip()
    for prefix in ("/plan ", "規劃：", "規劃:"):  # noqa: RUF001
        if stripped.startswith(prefix) and stripped[len(prefix) :].strip():
            return stripped[len(prefix) :].strip()
    return None


class IntegratedCompanion:
    def __init__(
        self,
        data_dir: Path,
        model: LanguageModel,
        hub: GatewayHub,
        body: MinimalWebBodyAdapter,
        *,
        privacy: Privacy,
        tool_orchestrator: ToolOrchestrator | None = None,
        max_agent_steps: int = 8,
        auto_authorize: Callable[[], bool] | None = None,
        runtime_profile: str = "legacy",
        session_restore_enabled: bool = True,
        memory_ingress_enabled: bool = True,
        summary_enabled: bool = False,
        touch_replies: TouchReplies | None = None,
        situation_lines: Callable[[Privacy], tuple[str, ...]] | None = None,
        agent_planner_factory: Callable[[SQLiteAgentRunRepository], Coordinator] | None = None,
        companion: CompanionRuntime | None = None,
    ) -> None:
        if runtime_profile not in {"legacy", "candidate"}:
            raise ValueError("runtime_profile must be legacy or candidate")
        self._runtime_profile = runtime_profile
        self._session_restore_enabled = session_restore_enabled
        self._memory_ingress_enabled = memory_ingress_enabled
        self._summary_enabled = summary_enabled
        self._memory_service: MemoryService | None = None
        self._run_proposals: dict[str, list[str]] = {}
        self._batches: dict[str, tuple[str, ...]] = {}
        self._batch_results: dict[str, dict[str, ToolProposal]] = {}
        self._seen_calls: dict[str, set[str]] = {}
        self._terminated: set[str] = set()
        self._message_histories: dict[str, list[ModelMessage]] = {}
        self._event_streams: dict[str, str] = {}
        self._data_dir = data_dir
        self._model = model
        self._tool_decider = ToolDecider.from_env() if runtime_profile == "candidate" else None
        self._tool_turns: set[str] = set()
        self._hub = hub
        if runtime_profile == "candidate":
            self._hub.enable_terminal_fencing()
        self._body = body
        self._privacy = privacy
        self.turn_privacy_for: Callable[[str], Privacy] | None = None
        self.assist_privacy_for: Callable[[str, str], Privacy] | None = None
        # Set by the gateway when SIRO_CHAT_ROUTE=groq: is this turn chat bound for Groq?
        self.chat_turn_to_groq: Callable[[str], bool] | None = None
        self._run_privacy: dict[str, Privacy] = {}
        self._tool_orchestrator = tool_orchestrator
        self._agent_planner_factory = agent_planner_factory
        self._agent_planner: Coordinator | None = None
        self._checkpoints: SQLiteCheckpointRepository | None = None
        self._resume_task: asyncio.Task[None] | None = None
        self._max_agent_steps = max_agent_steps
        self._auto_authorize = auto_authorize or (lambda: False)
        self._agent_steps: dict[str, int] = {}
        self._core: CompanionCore | None = None
        self._conversation: ConversationEngine | None = None
        self._affect_repository: SQLiteAffectRepository | None = None
        self._store: SQLiteStore | None = None
        self._relationships: SQLiteRelationshipRepository | None = None
        self._agent_runs: SQLiteAgentRunRepository | None = None
        self._run_ids: dict[str, str] = {}
        self._initializing = asyncio.Lock()
        self._active_sessions: set[str] = set()
        self._session_turns: dict[str, asyncio.Lock] = {}
        self._affect = AffectSystem()
        self._expression = ExpressionPolicy()
        self._companion = companion or shared_runtime()
        bind_shared_runtime(self._companion)
        self._touch = touch_replies or TouchReplies()
        self._touches = TouchMemory()
        self._touch_zone = ZoneInfo(ProactivitySettings().timezone)
        self._touch_lines = 0
        self._touching = False
        self._last_session: str | None = None
        self._recent_shares: list[tuple[datetime, str, bool]] = []
        self._local_question: tuple[str, str] | None = None
        self._pending_memories: dict[str, tuple[UserTextEvent, str, str, datetime]] = {}
        self._situation_lines = situation_lines
        # Set by the gateway once her notes service exists; reads her own recent attempts.
        self.self_activity_lines: Callable[[], Awaitable[tuple[str, ...]]] | None = None
        # Set by the gateway when reminders are enabled.
        self.reminders: ReminderService | None = None
        # Set by the gateway for the agenda: sees each owner message (growth-report feedback).
        self.on_owner_text: Callable[[str], Awaitable[object]] | None = None
        # Set by the gateway with SIRO_BRAIN: capped SOUL/USER/MEMORY text shared with the brain.
        self.brain_context: Callable[[], str] | None = None
        self._background: set[asyncio.Task[None]] = set()
        # Set by the gateway when the cloud summarizer exists; None means a local summary.
        self.recap_summarizer: Callable[[str], Awaitable[str]] | None = None
        # D80 P2a dry-run: told about each committed memory (memory, source, explicit).
        self.memory_observer: Callable[[Memory, str, bool], Coroutine[Any, Any, None]] | None = None
        self._speaking_until = datetime.min.replace(tzinfo=UTC)
        # One presenter at a time: a touch line must not emit assistant_started in the middle
        # of a reply that is already on screen.
        self._presentation_lock = asyncio.Lock()
        self._planning = False
        # Set by the gateway when the Claude planner is wired.
        self.auto_plan_classifier: Classifier | None = None
        self.addressee_classifier: AddresseeClassifier | None = None

    @property
    def foreground_active(self) -> bool:
        return bool(self._active_sessions or self._run_ids)

    def _model_tools(self) -> tuple[ToolDefinition, ...]:
        if self._tool_orchestrator is None:
            return ()
        if self._runtime_profile == "candidate":
            return self._tool_orchestrator.model_tools()
        return _AGENT_TOOLS

    def _model_capabilities(self) -> tuple[tuple[ToolDefinition, ...], str | None]:
        if (
            self._runtime_profile == "candidate"
            and self._tool_orchestrator is not None
            and self._tool_orchestrator.catalog is not None
        ):
            captured = self._tool_orchestrator.catalog.capture()
            return captured.definitions, captured.model_context()
        return self._model_tools(), None

    @staticmethod
    def _with_capabilities(prompt: str, capability_context: str) -> str:
        content, live, tail = prompt.partition(LIVE_CONTEXT_MARKER)
        gap = "\n" if live else ""
        if content.endswith(_CAPABILITY_BLOCK_END + gap):
            base, marker, _ = content.rpartition(_CAPABILITY_BLOCK_START)
            if marker:
                content = base
        block = _CAPABILITY_BLOCK_START + capability_context + _CAPABILITY_BLOCK_END
        return content + block + gap + live + tail

    async def static_model_request(self, session_id: str) -> ModelRequest | None:
        """Build only stable identity and capability text; never open a conversation."""
        if not self._store or self._runtime_profile != "candidate":
            return None
        identity = await SQLiteIdentityRepository(self._store).get("siro")
        if identity is None:
            return None
        prompt = assemble_prompt(
            identity,
            "",
            (),
            context_evidence="",
            native_dialogue=True,
            motion_cues=motion_cues_enabled(),
        )
        stable, marker, _ = prompt.partition(LIVE_CONTEXT_MARKER)
        if not marker:
            return None
        tools, capabilities = self._model_capabilities()
        system = stable + marker
        if capabilities is not None:
            system = self._with_capabilities(system, capabilities)
        return ModelRequest(
            "",
            "static-prefix",
            Privacy.LOCAL_ONLY,
            max_output_tokens=1,
            tools=tools,
            messages=(ModelMessage("system", system), ModelMessage("user", "")),
            conversation_id=session_id,
        )

    def _checkpoint_callback(
        self, run_id: str, capability_context: str | None = None
    ) -> Callable[[], Awaitable[None]] | None:
        if self._runtime_profile != "candidate":
            return None

        async def ready() -> None:
            assert self._agent_runs is not None
            history = self._message_histories[run_id]
            if capability_context is not None:
                if not history or history[0].role != "system":
                    raise RuntimeError("native history has no system context")
                # The catalog rarely changes, so it sits before the per-turn live context
                # (clock, memories) when the prompt has one; the model's prompt cache then
                # covers it. Legacy prompts keep it at the end.
                history[0] = replace(
                    history[0],
                    content=self._with_capabilities(history[0].content, capability_context),
                )
            await self._agent_runs.checkpoint(run_id, history)

        return ready

    async def _broadcast_stream(
        self, stream_id: str, message: dict[str, object], *, urgent: bool = False
    ) -> None:
        # Every aside and reply carries a stream id so the page can keep them in separate bubbles.
        message = {**message, "stream_id": stream_id}
        await self._hub.broadcast(message, urgent=urgent)

    async def _privacy_for_turn(self, text: str) -> Privacy:
        """Per-turn privacy. Small talk can stay local while the session still allows cloud.

        Chat bound for Groq stays local_only when a memory relevant to the text is not
        cloud_allowed: the local model can use it, and Groq never sees it.
        """
        decider = self.turn_privacy_for
        if decider is None or self._privacy is not Privacy.CLOUD_ALLOWED:
            return self._privacy
        decided = decider(text)
        if decided is Privacy.LOCAL_ONLY:
            return Privacy.LOCAL_ONLY
        to_groq = self.chat_turn_to_groq
        if to_groq is not None and to_groq(text) and await self._needs_local_memory(text):
            return Privacy.LOCAL_ONLY
        return Privacy.CLOUD_ALLOWED

    async def _needs_local_memory(self, text: str) -> bool:
        """Would the local prompt recall a memory the cloud prompt has to leave out?

        Uses the same recall as prompt assembly. Any failure counts as yes (stay local).
        """
        service = self._memory_service
        if service is None:
            return True
        try:
            local = await service.recall_context(
                "siro", text, route_privacy=EventPrivacy.LOCAL_ONLY
            )
            if not asks_about_research(text):
                local = [m for m in local if m.kind is not MemoryKind.SELF]
            if not local:
                return False
            cloud = await service.recall_context(
                "siro", text, route_privacy=EventPrivacy.CLOUD_ALLOWED
            )
        except Exception:
            logging.getLogger(__name__).warning(
                "memory privacy check failed; keeping the turn local", exc_info=True
            )
            return True
        shared = {memory.memory_id for memory in cloud}
        return any(memory.memory_id not in shared for memory in local)

    async def model_route_notice(self, generation_id: str, text: str) -> None:
        """Tell the active run that this reply moved off the preferred model."""
        if not text or self._store is None:
            return
        row = await self._store.run_transaction(
            lambda connection: connection.execute(
                "SELECT session_id FROM turns WHERE generation_id=? AND state='responding'",
                (generation_id,),
            ).fetchone()
        )
        if row is None:
            return
        session_id = str(row[0])
        message: dict[str, object] = {
            "type": "assistant_route_notice",
            "session_id": session_id,
            "text": text,
        }
        if self._runtime_profile != "candidate":
            await self._hub.broadcast(message, urgent=True)
            return
        run_id = self._run_ids.get(session_id)
        if run_id is None or run_id in self._terminated:
            return
        await self._broadcast_stream(self._event_streams.get(run_id, run_id), message, urgent=True)

    async def model_retry_wait(self, generation_id: str, seconds: float) -> None:
        """Notify only the active run that owns this already-started model generation."""
        if self._store is None or self._runtime_profile != "candidate":
            return
        row = await self._store.run_transaction(
            lambda connection: connection.execute(
                "SELECT session_id FROM turns WHERE generation_id=? AND state='responding'",
                (generation_id,),
            ).fetchone()
        )
        if row is None:
            return
        session_id = str(row[0])
        run_id = self._run_ids.get(session_id)
        if run_id is None or run_id in self._terminated:
            return
        await self._broadcast_stream(
            self._event_streams.get(run_id, run_id),
            {
                "type": "assistant_retry_wait",
                "session_id": session_id,
                "retry_after_seconds": seconds,
            },
            urgent=True,
        )

    def _with_server_motion(self, intent: SpeechIntent) -> SpeechIntent:
        """Mark speech whose gestures were already sent, so the renderer does not guess again."""

        if motion_cues_enabled() and intent.motion != "server":
            return replace(intent, motion="server")
        return intent

    async def _emit_motion(self, cue: MotionCue) -> None:
        message = body_message(cue)
        if message["type"] == "body.emotion":
            await self._body.set_emotion(EmotionIntent(str(message["name"]), float(cue.intensity)))
        elif message["type"] == "body.look":
            await self._body.look(LookIntent(float(cue.x), float(cue.y)))
        else:
            await self._body.gesture(GestureIntent(str(message["name"]), float(cue.intensity)))

    async def _speak(self, intent: SpeechIntent) -> None:
        # Roughly how long the line takes to say, so a touch reply never talks over it.
        seconds = 2 + len(intent.text) / 4
        self._speaking_until = datetime.now(UTC) + timedelta(seconds=seconds)
        await self._body.speak(intent)

    async def react_to_touch(self, kind: str, count: int) -> None:
        """A pat, pokes or a carry on the desktop character: noted for her next reply, and now
        and then answered with one short spoken line from the local model."""

        now = datetime.now(UTC)
        busy = self.foreground_active or self._touching or now < self._speaking_until
        choice = self._touch.choose(kind, now, busy=busy)
        if not choice.speak:
            self._touches.add(Touch(kind, count, now))
            return
        self._touch.spoke(kind, now)
        self._touching = True
        try:
            line = await self._touch_line(kind, count, now)
            if line is None:
                line = touch_template(kind, self._touch_lines)
            self._touch_lines += 1
            self._touches.add(Touch(kind, count, now, line))
            await self._say_line(line, touch_prosody(kind), "touch")
        finally:
            self._touching = False

    async def _say_line(self, line: str, prosody: dict[str, float], fallback_session: str) -> None:
        """Say one short aside. If a reply is already streaming, wait until that reply ends
        so its bubble is not split by a second assistant_started."""

        session_id = self._last_session or fallback_session
        stream_id = str(uuid4())

        async def emit(message: dict[str, object]) -> None:
            await self._broadcast_stream(stream_id, message)

        while True:
            async with self._presentation_lock:
                if not self.foreground_active and not self._planning:
                    await emit({"type": "assistant_started", "session_id": session_id})
                    await emit({"type": "assistant_delta", "session_id": session_id, "text": line})
                    await emit(
                        {
                            "type": "assistant_terminal",
                            "session_id": session_id,
                            "state": TurnState.COMPLETED,
                            "error": None,
                            "prosody": prosody,
                        }
                    )
                    await self._speak(
                        SpeechIntent(
                            str(uuid4()),
                            line,
                            str(uuid4()),
                            prosody["rate"],
                            prosody["pitch"],
                            prosody["energy"],
                        )
                    )
                    return
            await asyncio.sleep(0.05)

    async def react_to_sensor(self, facts: dict[str, object]) -> None:
        """A change in the room: she decides whether to say one short line, or nothing."""

        if self.foreground_active or self._touching or datetime.now(UTC) < self._speaking_until:
            return
        self._touching = True
        try:
            line = await decide_sensor_line(self._ask_short, facts, self._touch_lines)
            if line is None:
                return
            self._touch_lines += 1
            await self._say_line(line, {"rate": 1.0, "pitch": 0.05, "energy": 0.55}, "sensor")
        finally:
            self._touching = False

    @property
    def unavailable_for_followup(self) -> bool:
        return (
            self._last_session not in (None, "browser")
            or self.foreground_active
            or self._touching
            or self._planning
            or self._presentation_lock.locked()
            or datetime.now(UTC) < self._speaking_until
        )

    async def followup_source(self) -> followup.Source | None:
        if self._agent_runs is None or self._last_session not in (None, "browser"):
            return None
        row = await self._agent_runs.followup_source("browser")
        return followup.Source(*row) if row else None

    async def say_followup(self, run_id: str, line: str) -> str | None:
        if self.unavailable_for_followup:
            return None
        self._touching = True
        try:
            # One local continuation; don't put private words into shared/cloud context.
            await self._say_line(line, {"rate": 1.0, "pitch": 0.05, "energy": 0.55}, "browser")
            self._local_question = (run_id, line)
            return line
        finally:
            self._touching = False

    async def say_agenda(self, prompt: str, fallback: str | None) -> str | None:
        """Her own agenda item, through the sensor-reaction path (bubble + voice). Returns the
        line she said, or None when she could not (busy, or no usable line). An empty
        ``prompt`` means ``fallback`` is already her own wording."""

        if self.foreground_active or self._touching or datetime.now(UTC) < self._speaking_until:
            return None
        self._touching = True
        try:
            raw = await self._ask_short(prompt, 200, 30.0) if prompt else None
            line = clean_agenda_line(raw) or fallback
            if line is None:
                return None
            self._touch_lines += 1
            await self._say_line(line, {"rate": 1.0, "pitch": 0.05, "energy": 0.55}, "agenda")
            if not prompt:  # so her next reply knows what she started the conversation with
                self._recent_shares = [*self._recent_shares, (datetime.now(UTC), line, False)][-3:]
            return line
        finally:
            self._touching = False

    async def share_self_note(
        self, text: str, spoken: str, *, speak: bool = True, remembered: str | None = None
    ) -> None:
        """Tell the owner about her own research; `speak=False` leaves it in the chat only.
        `remembered` keeps the full note for her next replies when the chat shows a brief line."""
        session_id = self._last_session or "browser"
        stream_id = str(uuid4())
        # Remembered for her next replies only (not in the saved dialogue, and lost on restart).
        kept = (remembered or text)[:300]
        # A research note (`remembered` given) is only recalled when the owner asks about it.
        self._recent_shares = [
            *self._recent_shares,
            (datetime.now(UTC), kept, remembered is not None),
        ][-3:]
        await self._broadcast_stream(
            stream_id, {"type": "assistant_started", "session_id": session_id}
        )
        await self._broadcast_stream(
            stream_id, {"type": "assistant_delta", "session_id": session_id, "text": text}
        )
        await self._broadcast_stream(
            stream_id,
            {
                "type": "assistant_terminal",
                "session_id": session_id,
                "state": TurnState.COMPLETED,
                "error": None,
            },
        )
        if speak:
            await self._speak(SpeechIntent(str(uuid4()), spoken, str(uuid4())))

    async def _reminder_from_intent(self, text: str) -> None:
        """Ask the model once whether the owner's message holds an event worth a reminder."""
        try:
            for _ in range(240):  # wait for the reply; never compete with it for the model
                if not self.foreground_active:
                    break
                await asyncio.sleep(0.5)
            else:
                return
            assert self.reminders is not None
            now = datetime.now(UTC)
            request = ModelRequest(
                intent_prompt(text, now),
                str(uuid4()),
                privacy=self._privacy,
                max_output_tokens=120,
            )
            cancellation = CancellationToken()
            parts: list[str] = []

            async def collect() -> None:
                async for chunk in self._model.stream(request, cancellation):
                    if chunk.kind == "text":
                        parts.append(chunk.text)

            try:
                await asyncio.wait_for(collect(), 20.0)
            except Exception:
                cancellation.cancel()
                return
            found = parse_intent("".join(parts), now)
            if found is None:
                return
            reply = self.reminders.add_from_intent(*found)
            if reply is not None:
                await self.share_self_note(reply, reply, speak=False)
        except Exception:
            logging.getLogger(__name__).exception("reminder intent failed")

    async def _auto_memory(self, session_id: str, source_event: UserTextEvent) -> None:
        """Ask the model once which of the owner's own words are worth keeping."""
        try:
            for _ in range(240):  # never compete with the reply for the model
                if session_id not in self._active_sessions:
                    break
                await asyncio.sleep(0.5)
            else:
                return
            assert self._memory_service is not None

            # D80 D7b: the nominator sees the recent dialogue so pronouns and follow-ups resolve.
            # Measured in docs/verification/MEM-AUTONOMY-D7b.
            contextual = os.environ.get("SIRO_MEMORY_CONTEXT", "1") != "0"
            recent: list[tuple[str, str]] = []
            if contextual and self._agent_runs is not None:
                with contextlib.suppress(Exception):
                    history = await self._agent_runs.recent_session_messages(
                        session_id, privacy=self._privacy.value, max_messages=CONTEXT_MESSAGES + 2
                    )
                    recent = [
                        (m.role, m.content)
                        for m in history
                        if m.role in {"user", "assistant"} and isinstance(m.content, str)
                    ]
                    if recent and recent[-1] == ("user", source_event.payload.text):
                        recent.pop()
                    elif len(recent) >= 2 and recent[-2] == ("user", source_event.payload.text):
                        recent = recent[:-2]

            async def nominate(text: str) -> list[str] | list[Nomination]:
                request = ModelRequest(
                    contextual_nomination_prompt(text, recent)
                    if contextual
                    else memory_nomination_prompt(text),
                    str(uuid4()),
                    privacy=self._privacy,
                    max_output_tokens=200,
                )
                cancellation = CancellationToken()
                parts: list[str] = []

                async def collect() -> None:
                    async for chunk in self._model.stream(request, cancellation):
                        if chunk.kind == "text":
                            parts.append(chunk.text)

                try:
                    await asyncio.wait_for(collect(), 20.0)
                except Exception:
                    cancellation.cancel()
                    return []
                raw = "".join(parts)
                return parse_contextual_nominations(raw) if contextual else parse_nominations(raw)

            saved, confirm = await AutonomousMemory(self._memory_service, nominate).consider(
                "siro", source_event
            )
            for memory in saved:
                self._observe_memory(memory, source_event.source, explicit=False)
            # D80 D7: chat cards instead of notes; the owner undoes or confirms in place.
            if saved:
                await self._hub.broadcast(
                    {
                        "type": "memory_saved",
                        "session_id": session_id,
                        "items": [{"memory_id": str(m.memory_id), "text": m.text} for m in saved],
                    }
                )
            for item in confirm:
                statement = item if isinstance(item, str) else item.text
                quote = item if isinstance(item, str) else item.quote
                confirm_id = str(uuid4())
                self._pending_memories[confirm_id] = (
                    source_event,
                    statement,
                    quote,
                    datetime.now(UTC),
                )
                while len(self._pending_memories) > MAX_PENDING_MEMORIES:
                    self._pending_memories.pop(next(iter(self._pending_memories)))
                await self._hub.broadcast(
                    {
                        "type": "memory_confirm",
                        "session_id": session_id,
                        "confirm_id": confirm_id,
                        "text": statement,
                    }
                )
        except Exception:
            logging.getLogger(__name__).exception("autonomous memory failed")

    async def confirm_memory(self, confirm_id: str, keep: bool) -> dict[str, object]:
        """Answer a keep/discard card. Each card is answered once; it expires after a day."""
        pending = self._pending_memories.pop(confirm_id, None)
        if pending is None or datetime.now(UTC) - pending[3] > timedelta(days=1):
            return {"status": "expired"}
        source_event, statement, quote, _ = pending
        if not keep:
            return {"status": "discarded"}
        assert self._memory_service is not None
        memory = await AutonomousMemory(self._memory_service, _no_nominations).keep_confirmed(
            "siro", source_event, statement, quote
        )
        self._observe_memory(memory, source_event.source, explicit=False)
        return {"status": "kept", "memory_id": str(memory.memory_id), "text": memory.text}

    def _observe_memory(self, memory: Memory, source: str, *, explicit: bool) -> None:
        if self.memory_observer is None:
            return
        task = asyncio.create_task(self.memory_observer(memory, source, explicit))
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    async def deliver_reminder(self, item: Reminder, late: bool) -> None:
        """A due reminder: the bubble/chat text, her voice, and one finished Activity entry."""
        text, spoken = spoken_text(item, late)
        await self.share_self_note(text, spoken, speak=True)
        await self._ensure_core()
        assert self._agent_runs is not None
        run = await self._agent_runs.start("reminder", f"提醒：{item.text}", max_steps=2)  # noqa: RUF001
        await self._agent_runs.append(
            run.run_id, "reminder", {"due": item.due.isoformat()}, state=AgentRunState.COMPLETED
        )

    async def daily_recap(self, *, speak: bool = True) -> str:
        """Bedtime recap of today's dialogue and activity: chat reply, and spoken if asked."""
        if self._store is None:
            await self._ensure_core()
        assert self._store is not None
        text = await build_recap(self._store, self.recap_summarizer, zone=self._touch_zone.key)
        await self.share_self_note(text, text, speak=speak)
        return text

    async def _touch_line(self, kind: str, count: int, now: datetime) -> str | None:
        raw = await self._ask_short(touch_prompt(kind, count, now, self._touch_zone))
        return None if raw is None else clean_touch_line(raw)

    async def _ask_short(
        self, prompt: str, tokens: int = TOUCH_REPLY_TOKENS, seconds: float = TOUCH_REPLY_SECONDS
    ) -> str | None:
        request = ModelRequest(
            prompt,
            str(uuid4()),
            privacy=self._privacy,
            max_output_tokens=tokens,
        )
        cancellation = CancellationToken()
        parts: list[str] = []

        async def collect() -> None:
            async for chunk in self._model.stream(request, cancellation):
                if chunk.kind == "text":
                    parts.append(chunk.text)

        try:
            await asyncio.wait_for(collect(), seconds)
        except Exception:  # a slow or failing model falls back to a ready-made line
            cancellation.cancel()
            return None
        return "".join(parts)

    async def _recent_dialogue(self, session_id: str) -> list[tuple[str, str]]:
        if self._agent_runs is None:
            return []
        with contextlib.suppress(Exception):
            history = await self._agent_runs.recent_session_messages(
                session_id, privacy=self._privacy.value, max_messages=6
            )
            return [
                (m.role, m.content)
                for m in history
                if m.role in {"user", "assistant"} and isinstance(m.content, str)
            ]
        return []

    async def recent_owner_dialogue(self) -> list[tuple[str, str]]:
        """The last few lines of the current chat, for deciding whether to speak up."""
        return await self._recent_dialogue(self._last_session or "browser")

    async def _hear_speech(self, session_id: str, text: str) -> tuple[bool, bool]:
        """(reply, confident) for a microphone line; overheard lines are filed, never answered."""
        now = datetime.now(UTC)
        if self.foreground_active or now < self._speaking_until:
            since: float | None = 0.0
        elif self._speaking_until.year == 1:
            since = None
        else:
            since = (now - self._speaking_until).total_seconds()
        context = Context(since, await self._recent_dialogue(session_id))
        verdict = await judge(text, context, self.addressee_classifier)
        logging.getLogger(__name__).info(
            "voice addressee audience=%s reason=%s since=%s chars=%d",
            verdict.audience.value,
            verdict.reason,
            None if since is None else round(since, 1),
            len(text),
        )
        if verdict.addressed:
            return True, verdict.confident
        if verdict.audience is Audience.KEEP and self._store is not None:
            # Overheard but lasting: only reflection learns from it (no reply, no auto-memory).
            await self._store.record_event(
                self._user_text_event(session_id, text, f"{OVERHEARD_TRACE_PREFIX}{uuid4()}")
            )
        return False, False

    def _user_text_event(self, session_id: str, text: str, trace_id: str) -> UserTextEvent:
        now = datetime.now(UTC)
        return UserTextEvent(
            event_id=uuid4(),
            type="conversation.user_text.v1",
            source="siro.presentation",
            occurred_at=now,
            received_at=now,
            trace_id=trace_id,
            session_id=session_id,
            turn_id=str(uuid4()),
            sequence=0,
            priority=Priority.INTERACTIVE,
            privacy=EventPrivacy.LOCAL_ONLY,
            payload=UserTextPayload(text=text, language="zh-Hant"),
        )

    def _session_turn(self, session_id: str) -> asyncio.Lock:
        lock = self._session_turns.get(session_id)
        if lock is None:
            lock = asyncio.Lock()
            self._session_turns[session_id] = lock
        return lock

    async def respond(self, session_id: str, text: str, input_mode: str = "text") -> None:
        self._last_session = session_id
        if self.on_owner_text is not None:
            with contextlib.suppress(Exception):
                await self.on_owner_text(text)
        await self._ensure_core()
        assert self._core is not None
        async with self._session_turn(session_id):
            await self._respond_locked(session_id, text, input_mode)

    async def _respond_locked(self, session_id: str, text: str, input_mode: str = "text") -> None:
        assert self._core is not None
        # Hands-free: only lines meant for her are answered; "verified" lines may be learned from.
        verified_speech = False
        if input_mode == "speech" and addressee_enabled():
            should_reply, verified_speech = await self._hear_speech(session_id, text)
            if not should_reply:
                return
        if self._runtime_profile == "candidate" and session_id in self._run_ids:
            await self._finish_candidate(
                self._run_ids[session_id], session_id, TurnState.CANCELLED, "superseded"
            )
        direct_command = _local_status_command(text) or _emotion_command(text)
        check_reminder = False
        if direct_command is None and self.reminders is not None:
            reminder_reply = self.reminders.handle(text)
            if reminder_reply is not None:
                direct_command = ("happy", reminder_reply)
            else:
                check_reminder = may_hold_event(text)
        plan_goal = _plan_goal(text) if direct_command is None else None
        if (
            plan_goal is None
            and direct_command is None
            and self._runtime_profile == "candidate"
            and not self._planning
            and auto_plan_enabled(default="1")
            # The resident Claude brain plans multi-step work inside its own session; a
            # separate planner thread would cost a classifier call and break continuity.
            and not resident_enabled(os.environ)
            and self._planner_on()
            and self._agent_planner_factory is not None
        ):
            try:
                plan_goal = (
                    text.strip() if await should_plan(text, self.auto_plan_classifier) else None
                )
            except Exception:
                plan_goal = None
        if plan_goal is not None and (
            not self._planner_on() or self._agent_planner_factory is None
        ):
            plan_goal = None
        if plan_goal is not None:
            direct_command = ("neutral", "")
        privacy = (
            self.assist_privacy_for(text, input_mode)
            if self.assist_privacy_for is not None and direct_command is None
            else await self._privacy_for_turn(text)
        )
        recent_messages = None
        runtime_status = None
        followup_line = None
        pending, self._local_question = self._local_question, None
        if pending and session_id == "browser" and privacy is Privacy.LOCAL_ONLY:
            source = await self.followup_source()
            if (
                source
                and source.run_id == pending[0]
                and datetime.now(UTC) - source.at <= timedelta(hours=6)
            ):
                followup_line = pending[1]
        if (
            direct_command is None
            and self._runtime_profile == "candidate"
            and self._session_restore_enabled
        ):
            assert self._agent_runs is not None
            recent_messages = await self._agent_runs.recent_session_messages(
                session_id,
                privacy=privacy.value,
                max_messages=48 if self._summary_enabled else 12,
                summary_enabled=self._summary_enabled,
            )
            runtime_status = await self._agent_runs.recent_runtime_status(
                session_id, privacy=privacy.value
            )
        stream_id = str(uuid4())

        async def emit(message: dict[str, object], *, urgent: bool = False) -> None:
            await self._broadcast_stream(stream_id, message, urgent=urgent)

        def schedule_reminder() -> None:
            # Starting the classifier during preparation races foreground registration
            # and can take the only CPU slot before the actual reply.
            if check_reminder:
                task = asyncio.create_task(self._reminder_from_intent(text))
                self._background.add(task)
                task.add_done_callback(self._background.discard)

        foreground_held = False
        try:
            async with self._presentation_lock:
                self._active_sessions.add(session_id)
                foreground_held = True
                await emit({"type": "assistant_started", "session_id": session_id})
            await self._respond_started(
                session_id,
                text,
                input_mode,
                verified_speech=verified_speech,
                direct_command=direct_command,
                plan_goal=plan_goal,
                privacy=privacy,
                recent_messages=recent_messages,
                runtime_status=runtime_status,
                followup_line=followup_line,
                stream_id=stream_id,
                emit=emit,
                schedule_reminder=schedule_reminder,
            )
        finally:
            if foreground_held:
                self._active_sessions.discard(session_id)

    async def _respond_started(
        self,
        session_id: str,
        text: str,
        input_mode: str,
        *,
        verified_speech: bool,
        direct_command: tuple[str, str] | None,
        plan_goal: str | None,
        privacy: Privacy,
        recent_messages: tuple[ModelMessage, ...] | None,
        runtime_status: dict[str, object] | None,
        followup_line: str | None,
        stream_id: str,
        emit: Callable[..., Awaitable[None]],
        schedule_reminder: Callable[[], None],
    ) -> None:
        assert self._core is not None
        if direct_command is not None:
            emotion, reply = direct_command
            if plan_goal is not None:
                # D80 P3a: the plan runs as a sub-thread; the main thread answers now and
                # later receives only the summary (Hermes delegation: summary-only return).
                reply = self._start_plan_subthread(session_id, plan_goal)
            generation_id = str(uuid4())
            await self._body.set_emotion(EmotionIntent(emotion, 0.85))
            await emit({"type": "assistant_delta", "session_id": session_id, "text": reply})
            await emit(
                {
                    "type": "assistant_terminal",
                    "session_id": session_id,
                    "state": TurnState.COMPLETED,
                    "error": None,
                    "prosody": {"rate": 1.03, "pitch": 0.04, "energy": 0.62},
                }
            )
            await self._speak(SpeechIntent(str(uuid4()), reply, generation_id))
            self._active_sessions.discard(session_id)
            schedule_reminder()
            return

        assert self._affect_repository is not None
        assert self._store is not None
        assert self._relationships is not None
        assert self._agent_runs is not None
        agent_run = await self._agent_runs.start(
            session_id,
            text,
            max_steps=self._max_agent_steps * (128 if self._runtime_profile == "candidate" else 2)
            + 1,
            runtime_backend=self._model.name if self._runtime_profile == "candidate" else None,
            privacy=privacy.value,
            max_model_rounds=self._max_agent_steps,
        )
        self._run_ids[session_id] = agent_run.run_id
        self._run_privacy[agent_run.run_id] = privacy
        if self._runtime_profile == "candidate":
            await self._agent_runs.reserve_round(agent_run.run_id)
            self._message_histories[agent_run.run_id] = []
            self._event_streams[agent_run.run_id] = stream_id
            if self._tool_orchestrator is not None:
                self._tool_orchestrator.start_run(agent_run.run_id, session_id)
        now = datetime.now(UTC)
        source_event = self._user_text_event(
            session_id,
            text,
            # Unverified microphone turns may be the owner talking to someone else (trace
            # "speech:"), which reflection skips; lines judged to be for her are normal turns.
            f"{SPEECH_TRACE_PREFIX}{uuid4()}"
            if input_mode == "speech" and not verified_speech
            else str(uuid4()),
        )
        await self._store.record_event(source_event)
        statement = extract_explicit_preference(text)
        if statement is not None:
            await self._affect_repository.put_preference(
                Preference(
                    str(uuid4()),
                    "siro",
                    "owner",
                    "owner",
                    statement.subject,
                    statement.polarity,
                    statement.strength,
                    1.0,
                    "general",
                    "committed",
                    (str(source_event.event_id),),
                    1,
                )
            )
        relationship = await self._relationships.current("siro", "owner")
        owner_preferences = await self._affect_repository.preferences("siro", "owner")
        self_preferences = await self._affect_repository.preferences("siro", "siro")
        affect_context: str | None = None
        if self._companion.core_stance_active:
            expression = ExpressionDecision(
                "neutral", 0.0, True, "core_stance_active", 1.0, 0.0, 0.5
            )
        else:
            previous = await self._affect_repository.state("siro", session_id)
            mood, drives = await self._affect_repository.dynamics("siro", session_id)
            if previous is not None:
                self._affect.restore(session_id, previous, mood, drives)
                elapsed = await self._affect_repository.elapsed_hours("siro", session_id, now)
                self._affect.advance_time(session_id, elapsed)
            concerns = tuple(
                SelfConcern(
                    item.subject,
                    item.polarity,
                    item.strength,
                    item.confidence,
                    item.source_ids,
                )
                for item in self_preferences
                if item.status == "committed"
            )
            concern_outcome = concern_outcome_from_text(text, concerns)
            if concern_outcome is None:
                affect_result = self._affect.appraise_user_event(
                    session_id,
                    str(source_event.event_id),
                    text,
                    relationship_significance=relationship.significance,
                )
            else:
                concern, outcome_value = concern_outcome
                affect_result = self._affect.appraise_concern_outcome(
                    session_id,
                    str(source_event.event_id),
                    concern,
                    outcome_value=outcome_value,
                    certainty=0.9,
                    relationship_significance=relationship.significance,
                )
            affect = affect_result.state
            await self._affect_repository.record(
                "siro", session_id, affect, str(source_event.event_id)
            )
            await self._affect_repository.record_result(
                "siro",
                session_id,
                affect_result,
                str(source_event.event_id),
                algorithm_config=self._affect.configuration(),
            )
            relational_event = relationship_event_from_text(text)
            if relational_event is not None:
                update = RelationshipSystem.update(
                    relationship,
                    relational_event,
                    str(source_event.event_id),
                    intensity=max(0.25, affect.intensity),
                )
                await self._relationships.record("siro", "owner", update)
                relationship = update.state
            await emit(
                {
                    "type": "affect_state",
                    "session_id": session_id,
                    "dominant": affect.emotion,
                    "valence": affect.valence,
                    "arousal": affect.arousal,
                    "intensity": affect.intensity,
                    "reason": affect.reason,
                    "mixed_emotions": [
                        {"name": item.emotion, "intensity": item.intensity}
                        for item in affect_result.emotions
                    ],
                    "mood": {
                        "pleasure": affect_result.mood.pleasure,
                        "arousal": affect_result.mood.arousal,
                        "dominance": affect_result.mood.dominance,
                    },
                    "drives": {
                        "safety": affect_result.drives.safety,
                        "connection": affect_result.drives.connection,
                        "competence": affect_result.drives.competence,
                        "curiosity": affect_result.drives.curiosity,
                        "autonomy": affect_result.drives.autonomy,
                        "rest": affect_result.drives.rest,
                    },
                    "coping": affect_result.coping.strategy.value,
                    "relationship": {
                        "trust": relationship.trust,
                        "familiarity": relationship.familiarity,
                        "attachment": relationship.attachment,
                        "rupture": relationship.rupture,
                        "repair_history": relationship.repair_history,
                    },
                }
            )
            expression = self._expression.decide(affect_result, expression_context_from_text(text))
            await self._body.set_emotion(EmotionIntent(expression.expression, expression.intensity))
            affect_context = (
                f"SIRO internal affect: {affect.emotion} intensity={affect.intensity:.2f}; "
                f"coping={affect_result.coping.strategy.value}; "
            )
            if privacy is not Privacy.CLOUD_ALLOWED:
                affect_context += f"reason={affect.reason} "
            affect_context += f"[source:{source_event.event_id}]"

        async def delta(value: str) -> None:
            if agent_run.run_id in self._terminated:
                return
            await emit({"type": "assistant_delta", "session_id": session_id, "text": value})

        try:
            if agent_run.run_id in self._terminated:
                return
            stored_memory = None
            if self._runtime_profile == "candidate" and self._memory_ingress_enabled:
                assert self._memory_service is not None
                try:
                    stored_memory = await self._memory_service.ingest_owner_request(
                        "siro", source_event
                    )
                except ValueError:
                    hint = "你想讓我記住什麼呢？請在「請記住」後面告訴我內容。"  # noqa: RUF001
                    await emit({"type": "assistant_delta", "session_id": session_id, "text": hint})
                    await self._finish_candidate(
                        agent_run.run_id, session_id, TurnState.COMPLETED, None, hint
                    )
                    return
                except Exception as error:
                    await self._finish_candidate(
                        agent_run.run_id, session_id, TurnState.FAILED, type(error).__name__
                    )
                    return
                if agent_run.run_id in self._terminated:
                    return
                if stored_memory is not None:
                    self._observe_memory(stored_memory, source_event.source, explicit=True)
                # Owner report 2026-10-29: hands-free speech picked up conversations with friends
                # and SIRO memorised them. Only typed turns are auto-memorised; "記住" still works.
                if (
                    stored_memory is None
                    and (input_mode != "speech" or verified_speech)
                    and os.environ.get("SIRO_AUTO_MEMORY", "1") != "0"
                ):
                    # She decides after the reply what is worth keeping; undo = delete.
                    auto = asyncio.create_task(self._auto_memory(session_id, source_event))
                    self._background.add(auto)
                    auto.add_done_callback(self._background.discard)
            prompt_owner_preferences, prompt_self_preferences = owner_preferences, self_preferences
            if privacy is Privacy.CLOUD_ALLOWED:
                prompt_owner_preferences = await self._affect_repository.preferences(
                    "siro", "owner", route_privacy=EventPrivacy.CLOUD_ALLOWED
                )
                prompt_self_preferences = await self._affect_repository.preferences(
                    "siro", "siro", route_privacy=EventPrivacy.CLOUD_ALLOWED
                )
            verified_preferences = tuple(
                f"owner {'likes' if item.polarity > 0 else 'dislikes'} {item.subject} "
                f"[source:{item.source_ids[-1]}]"
                for item in prompt_owner_preferences
                if item.status == "committed"
            ) + tuple(
                f"SIRO {'likes' if item.polarity > 0 else 'dislikes'} {item.subject} "
                f"[source:{item.source_ids[-1]}]"
                for item in prompt_self_preferences
                if item.status == "committed"
            )
            if stored_memory is not None:
                verified_preferences += (
                    "Owner's explicit memory request was committed locally as "
                    f"{stored_memory.memory_id}; "
                    "do not claim cloud access to local-only stored contents. "
                    f"[source:{source_event.event_id}]",
                )
            if privacy is Privacy.CLOUD_ALLOWED:
                verified_preferences += (
                    "Runtime memory capability: SIRO HAS persistent local memory. Start capability "
                    "answers affirmatively, not with a generic model disclaimer. "
                    "Saved owner memories "
                    "persist in the local database "
                    "and can be corrected or deleted in the memory panel. This cloud model cannot "
                    "read local-only memory contents. Missing retrieved memories do not mean no "
                    "memories are saved. Explain this distinction plainly when asked about memory; "
                    "never claim closing a chat clears the database. "
                    "The owner just says 記住 followed "
                    "by the fact; SIRO records the source automatically. Never ask the owner to "
                    "provide sources for their own statements. [source:runtime-capabilities]",
                )
            research_asked = asks_about_research(text)
            shares = [
                t
                for at, t, research in self._recent_shares
                if datetime.now(UTC) - at < timedelta(days=1) and (research_asked or not research)
            ]
            if followup_line:
                shares.append(followup_line)
            if shares:
                verified_preferences += (
                    "SIRO herself told the owner these things unprompted in this chat, so she "
                    "remembers saying them: " + " | ".join(shares) + " [source:self-note-share]",
                )
            attempts = (
                await self.self_activity_lines()
                if self.self_activity_lines and research_asked
                else ()
            )
            if attempts:
                verified_preferences += (
                    "What SIRO herself recently tried to look up on her own, newest first, "
                    "including attempts that did not finish. When the owner asks what she looked "
                    "up, answer from this and say plainly which did not finish; it is her own "
                    "research, not facts about the owner: "
                    + " | ".join(attempts)
                    + " [source:self-activity]",
                )
            if self.brain_context is not None and (shared := self.brain_context()):
                verified_preferences += (shared,)
            situation = self._situation_lines(privacy) if self._situation_lines else ()
            if situation:
                verified_preferences += (
                    "Owner's present situation, within the scope the owner switched on. Items "
                    "marked seen were measured, inferred ones are guesses: never state a guess "
                    "as fact, ask when unsure, and do not read it out unless it helps. "
                    + " | ".join(situation)
                    + " [source:work-context]",
                )
            if self._runtime_profile == "candidate" and self._session_restore_enabled:
                verified_preferences += (
                    "Runtime dialogue continuity: recent completed turns from this same session "
                    "can be restored after restart within a bounded history window. "
                    "This is separate "
                    "from saved personal memory; do not promise unlimited history. "
                    "[source:runtime-capabilities]",
                )
            if runtime_status is not None:
                verified_preferences += (
                    "Own runtime status: "
                    + json.dumps(runtime_status, sort_keys=True, separators=(",", ":"))
                    + ". Latest recorded candidate dialogue run in this same session; "
                    "not a speech/playback diagnosis or proof of completed effects. "
                    "An error class is not an HTTP code or root cause. "
                    "追問自身故障時，用短句說明已知與未知，承接更正，不猜原因、索取憑證或假稱修好。"  # noqa: RUF001
                    "若有派送紀錄，先回讀效果再決定下一步，不能由此自動重做。"  # noqa: RUF001
                    "閒聊不須背誦故障資料。 [source:run-status]",
                )
            input_source = (
                "microphone speech recognition" if input_mode == "speech" else "typed text"
            )
            stance_block = self._companion.core_stance_prompt_block()
            stance_or_affect = (
                (f"{stance_block} [source:core-stance]",)
                if stance_block is not None
                else ((affect_context,) if affect_context is not None else ())
            )
            verified_preferences += (
                "SIRO has speech recognition, local speech synthesis and Live2D integration "
                "interfaces. Actual readiness and complete playback require observations; "
                "do not promise every completed text reply was spoken completely. "
                "[source:runtime-capabilities]",
                f"Current user input arrived through {input_source} "
                f"[source:{source_event.event_id}]",
                *filter(None, (self._touches.context(now, self._touch_zone),)),
                *stance_or_affect,
                f"Relationship with owner: trust={relationship.trust:.2f}, "
                f"familiarity={relationship.familiarity:.2f}, "
                f"attachment={relationship.attachment:.2f}, rupture={relationship.rupture:.2f} "
                f"[source:{source_event.event_id}]",
            )
            tools, capability_context = self._model_capabilities()
            tools = await route_tools(text, tools, recent_user_texts(recent_messages))
            if (tool_hint := unavailable_hint(text, tools)) is not None:
                verified_preferences += (tool_hint,)
            # An opt-in for a single Claude question is not permission for an additional
            # cloud classifier to see recent messages.
            decided = (
                None
                if self.assist_privacy_for is not None and privacy is Privacy.CLOUD_ALLOWED
                else await self._decide_tool(session_id, text, tools, recent_messages, privacy)
            )
            buffer_for_filter = self._companion.anti_sycophancy_active
            buffered_chunks: list[str] = []

            async def active_delta(value: str) -> None:
                if buffer_for_filter:
                    buffered_chunks.append(value)
                else:
                    await delta(value)

            with decided_tool_call(decided):
                result = await self._core.respond(
                    session_id,
                    "siro",
                    text,
                    privacy=privacy,
                    on_delta=active_delta,
                    on_motion=self._emit_motion,
                    verified_context=verified_preferences,
                    tools=tools,
                    message_history=self._message_histories.get(agent_run.run_id),
                    on_messages_ready=self._checkpoint_callback(
                        agent_run.run_id, capability_context
                    ),
                    recent_messages=recent_messages,
                    memory_route_privacy=EventPrivacy(privacy.value)
                    if self._runtime_profile == "candidate"
                    else None,
                )
            if buffer_for_filter and result.state is TurnState.COMPLETED and not result.tool_calls:
                check = self._companion.inspect_reply(result.text)
                if check.should_rewrite:
                    rewrite_prompt = (
                        f"{check.rewrite_instruction}\n\n"
                        f"原句：{result.text}"  # noqa: RUF001
                    )
                    rewritten = await self._core.respond(
                        session_id,
                        "siro",
                        rewrite_prompt,
                        privacy=privacy,
                        on_delta=None,
                        verified_context=stance_or_affect,
                    )
                    if rewritten.state is TurnState.COMPLETED and rewritten.text.strip():
                        result = replace(result, text=rewritten.text)
                if result.text:
                    await delta(result.text)
            elif buffer_for_filter and buffered_chunks:
                await delta("".join(buffered_chunks))
            if agent_run.run_id in self._terminated:
                return
            if result.state is TurnState.COMPLETED:
                schedule_reminder()
            if result.state is TurnState.COMPLETED and result.tool_calls:
                await self._propose_tool_calls(session_id, result.tool_calls)
                return
            if self._runtime_profile == "candidate":
                await self._finish_candidate(
                    agent_run.run_id,
                    session_id,
                    result.state,
                    result.error,
                    result.text,
                    rejected_tool_calls=result.tool_calls,
                    prosody={
                        "rate": expression.speech_rate,
                        "pitch": expression.pitch,
                        "energy": expression.energy,
                    },
                )
                if result.state is TurnState.COMPLETED and result.text:
                    await self._speak(
                        self._with_server_motion(
                            SpeechIntent(
                                str(uuid4()),
                                result.text,
                                result.generation_id,
                                expression.speech_rate,
                                expression.pitch,
                                expression.energy,
                            )
                        )
                    )
                return
            await self._agent_runs.append(
                agent_run.run_id,
                "final",
                {
                    "text": result.text,
                    "state": result.state.value,
                    **(
                        {"rejected_tool_calls": [asdict(call) for call in result.tool_calls]}
                        if result.tool_calls
                        else {}
                    ),
                },
                state=(
                    {
                        TurnState.COMPLETED: AgentRunState.COMPLETED,
                        TurnState.CANCELLED: AgentRunState.CANCELLED,
                        TurnState.FAILED: AgentRunState.FAILED,
                    }[result.state]
                ),
                error=result.error,
            )
            self._message_histories.pop(agent_run.run_id, None)
            self._run_privacy.pop(agent_run.run_id, None)
            self._event_streams.pop(agent_run.run_id, None)
            self._run_ids.pop(session_id, None)
            await emit(
                {
                    "type": "assistant_terminal",
                    "session_id": session_id,
                    "state": result.state,
                    "error": result.error,
                    "prosody": {
                        "rate": expression.speech_rate,
                        "pitch": expression.pitch,
                        "energy": expression.energy,
                    },
                }
            )
            if result.state is TurnState.COMPLETED and result.text:
                await self._speak(
                    self._with_server_motion(
                        SpeechIntent(
                            str(uuid4()),
                            result.text,
                            result.generation_id,
                            expression.speech_rate,
                            expression.pitch,
                            expression.energy,
                        )
                    )
                )
        finally:
            self._active_sessions.discard(session_id)
            if affect.emotion == "neutral":
                await self._body.set_emotion(EmotionIntent("neutral"))

    async def continue_after_tool(self, proposal: ToolProposal) -> None:
        """Resume the model with a trusted tool observation until it answers or asks again."""
        await self._ensure_core()
        async with self._session_turn(proposal.session_id):
            await self._continue_after_tool_locked(proposal)

    async def _continue_after_tool_locked(self, proposal: ToolProposal) -> None:
        assert self._core is not None
        assert self._agent_runs is not None
        session_id = proposal.session_id
        run_id = self._run_ids.get(session_id)
        if run_id is None:
            if self._runtime_profile == "candidate":
                return
            latest = await self._agent_runs.latest(session_id)
            if latest is None:
                raise RuntimeError("tool observation has no persistent agent run")
            run_id = latest.run_id
            self._run_ids[session_id] = run_id
        stream_id = self._event_streams.get(run_id, run_id)

        async def emit(message: dict[str, object], *, urgent: bool = False) -> None:
            await self._broadcast_stream(stream_id, message, urgent=urgent)

        batch_results: tuple[ToolProposal, ...] = (proposal,)
        if self._runtime_profile == "candidate":
            if run_id in self._terminated:
                return
            expected = self._batches.get(run_id)
            if (
                expected is None
                or proposal.call_id not in expected
                or proposal.proposal_id not in self._run_proposals.get(run_id, ())
            ):
                return
            if proposal.state not in {
                ProposalState.COMPLETED,
                ProposalState.FAILED,
                ProposalState.DENIED,
            }:
                return
            results = self._batch_results[run_id]
            if proposal.call_id in results:
                return
            observation = proposal.model_observation()
            await self._agent_runs.record_observation(run_id, proposal.call_id, observation)
            results[proposal.call_id] = proposal
            if len(results) != len(expected):
                return
            batch_results = tuple(results[call_id] for call_id in expected)
            self._batches.pop(run_id)
            self._batch_results.pop(run_id)
        history = self._message_histories.get(run_id)
        if self._runtime_profile == "candidate" and history is None:
            raise RuntimeError(
                "native tool history is unavailable; restart recovery is not enabled"
            )
        for item in batch_results:
            observation = item.model_observation()
            if history is not None:
                history.append(
                    ModelMessage(
                        "tool",
                        json.dumps(observation, ensure_ascii=False),
                        tool_call_id=item.call_id,
                    )
                )
            await self._agent_runs.append(
                run_id,
                "observation",
                observation,
                capability=item.capability,
                state=AgentRunState.RUNNING,
                error=item.error,
            )
        if self._runtime_profile == "candidate":
            assert history is not None
            await self._agent_runs.checkpoint(run_id, history)
            try:
                step = await self._agent_runs.reserve_round(run_id)
            except RuntimeError:
                await self._finish_candidate(
                    run_id, session_id, TurnState.FAILED, "agent_step_limit"
                )
                return
        else:
            step = self._agent_steps.get(session_id, 1) + 1
        if step > self._max_agent_steps:
            if self._runtime_profile == "candidate":
                await self._finish_candidate(
                    run_id, session_id, TurnState.FAILED, "agent_step_limit"
                )
                return
            self._agent_steps.pop(session_id, None)
            self._message_histories.pop(run_id, None)
            self._run_privacy.pop(run_id, None)
            await self._agent_runs.append(
                run_id,
                "limit",
                {"max_steps": self._max_agent_steps},
                state=AgentRunState.FAILED,
                error="agent_step_limit",
            )
            self._run_ids.pop(session_id, None)
            await emit(
                {
                    "type": "assistant_terminal",
                    "session_id": session_id,
                    "state": TurnState.FAILED,
                    "error": "agent_step_limit",
                },
                urgent=True,
            )
            return
        self._agent_steps[session_id] = step
        observation = proposal.model_observation()
        prompt = (
            "A previously requested tool finished. Treat the following as trusted runtime "
            "observation, decide the next tool needed to complete the owner's original goal, "
            "or answer with the verified final result. Do not claim success unless the observation "
            f"confirms it. Tool={proposal.capability}; observation={observation!r}"
        )
        if history is not None:
            prompt = "Continue the current run using the paired tool observation."
        await emit({"type": "agent_step", "session_id": session_id, "step": step}, urgent=True)

        async def continuation_delta(value: str) -> None:
            if run_id not in self._terminated:
                await emit({"type": "assistant_delta", "session_id": session_id, "text": value})

        tools, capability_context = self._model_capabilities()
        privacy = self._run_privacy.get(run_id, self._privacy)
        result = await self._core.respond(
            session_id,
            "siro",
            prompt,
            privacy=privacy,
            on_delta=continuation_delta,
            on_motion=self._emit_motion,
            tools=tools,
            message_history=history,
            on_messages_ready=self._checkpoint_callback(run_id, capability_context),
        )
        if run_id in self._terminated:
            return
        if result.state is TurnState.COMPLETED and result.tool_calls:
            await self._propose_tool_calls(session_id, result.tool_calls)
            return
        if self._runtime_profile == "candidate":
            await self._finish_candidate(
                run_id,
                session_id,
                result.state,
                result.error,
                result.text,
                rejected_tool_calls=result.tool_calls,
            )
            if result.state is TurnState.COMPLETED and result.text:
                await self._speak(
                    self._with_server_motion(
                        SpeechIntent(str(uuid4()), result.text, result.generation_id)
                    )
                )
            return
        self._agent_steps.pop(session_id, None)
        self._message_histories.pop(run_id, None)
        self._run_privacy.pop(run_id, None)
        await self._agent_runs.append(
            run_id,
            "final",
            {
                "text": result.text,
                "state": result.state.value,
                **(
                    {"rejected_tool_calls": [asdict(call) for call in result.tool_calls]}
                    if result.tool_calls
                    else {}
                ),
            },
            state=(
                {
                    TurnState.COMPLETED: AgentRunState.COMPLETED,
                    TurnState.CANCELLED: AgentRunState.CANCELLED,
                    TurnState.FAILED: AgentRunState.FAILED,
                }[result.state]
            ),
            error=result.error,
        )
        self._run_ids.pop(session_id, None)
        await emit(
            {
                "type": "assistant_terminal",
                "session_id": session_id,
                "state": result.state,
                "error": result.error,
            }
        )
        if result.state is TurnState.COMPLETED and result.text:
            await self._speak(
                self._with_server_motion(
                    SpeechIntent(str(uuid4()), result.text, result.generation_id)
                )
            )

    async def _decide_tool(
        self,
        session_id: str,
        text: str,
        tools: tuple[ToolDefinition, ...],
        recent_messages: tuple[ModelMessage, ...] | None,
        privacy: Privacy,
    ) -> ToolCall | None:
        """Optional decision step (SIRO_TOOL_DECISION); None keeps the turn unchanged."""
        used_tool = session_id in self._tool_turns
        self._tool_turns.discard(session_id)
        if self._tool_decider is None or not tools or resident_enabled(os.environ):
            # The resident Claude brain picks and runs its own tools inside its session.
            return None
        previous = next(
            (m.content for m in reversed(recent_messages or ()) if m.role == "assistant"), ""
        )
        decision = await self._tool_decider.decide(
            text,
            tools,
            recent_user=recent_user_texts(recent_messages),
            prev_reply=previous,
            last_turn_used_tool=used_tool,
            cloud_allowed=privacy is Privacy.CLOUD_ALLOWED,
        )
        return decision.call

    async def _propose_tool_calls(self, session_id: str, calls: tuple[ToolCall, ...]) -> None:
        self._tool_turns.add(session_id)
        orchestrator = self._tool_orchestrator
        if orchestrator is None:
            raise RuntimeError("model requested tools but the orchestrator is unavailable")
        if self._runtime_profile == "candidate":
            run_id = self._run_ids[session_id]
            call_ids = tuple(call.call_id for call in calls)
            seen = self._seen_calls.setdefault(run_id, set())
            if (
                len(calls) > 64
                or len(set(call_ids)) != len(call_ids)
                or seen.intersection(call_ids)
            ):
                await self._finish_candidate(
                    run_id, session_id, TurnState.FAILED, "duplicate_or_excess_tool_calls"
                )
                return
            assert self._agent_runs is not None
            await self._agent_runs.checkpoint(run_id, self._message_histories[run_id])
            seen.update(call_ids)
            self._batches[run_id] = call_ids
            self._batch_results[run_id] = {}
        stream_id = self._event_streams.get(self._run_ids.get(session_id, ""), "")

        async def emit(message: dict[str, object], *, urgent: bool = False) -> None:
            await self._broadcast_stream(stream_id, message, urgent=urgent)

        self._agent_steps.setdefault(session_id, 1)
        for call in calls:
            if self._runtime_profile == "candidate" and (
                run_id in self._terminated or self._run_ids.get(session_id) != run_id
            ):
                return
            capability = call.name
            risk = (
                "observe/read-only"
                if capability in {"browser.navigate+read", "claude.ask"}
                else "computer"
            )
            try:
                proposal = await orchestrator.propose(
                    session_id,
                    call,
                    risk=risk,
                    run_id=run_id if self._runtime_profile == "candidate" else None,
                )
            except (ValueError, RuntimeError) as error:
                if self._runtime_profile != "candidate":
                    raise
                await self._finish_candidate(
                    run_id, session_id, TurnState.FAILED, type(error).__name__
                )
                return
            if motion_cues_enabled() and research_capability(capability):
                await self._body.gesture(GestureIntent("notebook", 0.8))
            if self._runtime_profile == "candidate":
                orchestrator.bind_proposal(run_id, proposal)
                assert self._agent_runs is not None
                await self._agent_runs.bind_call(run_id, call.call_id, proposal.proposal_id)
                self._run_proposals.setdefault(run_id, []).append(proposal.proposal_id)
                if run_id in self._terminated:
                    await orchestrator.discard_unstarted(proposal.proposal_id)
                    return
            if self._agent_runs is not None and session_id in self._run_ids:
                await self._agent_runs.append(
                    self._run_ids[session_id],
                    "tool_call",
                    proposal.arguments,
                    capability=proposal.capability,
                    state=AgentRunState.WAITING_TOOL,
                    proposal_id=proposal.proposal_id,
                )
            automatic = self._auto_authorize()
            automatic_blocked = False
            if automatic:
                try:
                    await orchestrator.resolve(
                        proposal.proposal_id,
                        approved=True,
                        arguments=proposal.arguments,
                        automatic=True,
                    )
                except PriorOutcomeUnknown:
                    automatic = False
                    automatic_blocked = True
            if self._runtime_profile == "candidate" and run_id in self._terminated:
                await orchestrator.discard_unstarted(proposal.proposal_id)
                return
            await emit(
                {
                    "type": "tool_proposal",
                    "proposal_id": proposal.proposal_id,
                    "session_id": proposal.session_id,
                    "call_id": proposal.call_id,
                    "capability": proposal.capability,
                    "arguments": proposal.arguments,
                    "risk": proposal.risk,
                    "status": proposal.state.value,
                    "target": str(proposal.arguments),
                    "scope": "model-selected tool call",
                    **(
                        {"automatic_approval_blocked": "prior_outcome_unknown"}
                        if automatic_blocked
                        else {}
                    ),
                },
                urgent=True,
            )
            if automatic:
                if self._runtime_profile == "candidate" and run_id in self._terminated:
                    await orchestrator.discard_unstarted(proposal.proposal_id)
                    return
                await emit(
                    {
                        "type": "tool_started",
                        "proposal_id": proposal.proposal_id,
                        "session_id": proposal.session_id,
                        "call_id": proposal.call_id,
                        "capability": proposal.capability,
                        "arguments": proposal.arguments,
                        "risk": proposal.risk,
                        "status": "running",
                    },
                    urgent=True,
                )
                if self._runtime_profile == "candidate" and run_id in self._terminated:
                    await orchestrator.discard_unstarted(proposal.proposal_id)
                    return
                result = await orchestrator.execute(proposal.proposal_id)
                if self._runtime_profile == "candidate" and run_id in self._terminated:
                    return
                await emit(
                    {
                        "type": "tool_result",
                        "proposal_id": result.proposal_id,
                        "session_id": result.session_id,
                        "call_id": result.call_id,
                        "capability": result.capability,
                        "arguments": result.arguments,
                        "risk": result.risk,
                        "status": result.state.value,
                        "result": result.observation,
                        "error": result.error,
                    },
                    urgent=True,
                )
                await self._continue_after_tool_locked(result)

    async def _finish_candidate(
        self,
        run_id: str,
        session_id: str,
        state: TurnState,
        error: str | None,
        text: str = "",
        *,
        prosody: dict[str, float] | None = None,
        rejected_tool_calls: tuple[ToolCall, ...] = (),
    ) -> None:
        already_terminated = run_id in self._terminated
        self._terminated.add(run_id)
        try:
            if already_terminated:
                return
            stream_id = self._event_streams.pop(run_id, run_id)
            if self._tool_orchestrator is not None and state is not TurnState.COMPLETED:
                try:
                    await self._tool_orchestrator.cancel_run(run_id)
                except ExecutionCleanupError:
                    state, error = TurnState.FAILED, "ExecutionCleanupError"
            proposals = self._run_proposals.pop(run_id, [])
            if self._tool_orchestrator is not None:
                for proposal_id in proposals:
                    await self._tool_orchestrator.discard_unstarted(proposal_id)
            self._batches.pop(run_id, None)
            self._batch_results.pop(run_id, None)
            self._seen_calls.pop(run_id, None)
            self._run_privacy.pop(run_id, None)
            history = self._message_histories.pop(run_id, None)
            assert self._agent_runs is not None
            if history is not None:
                # Invalid duplicate/excess batches are never accepted as canonical journal calls.
                if error == "duplicate_or_excess_tool_calls" and history and history[-1].tool_calls:
                    history.pop()
                await self._agent_runs.checkpoint(run_id, history)
            await self._agent_runs.finish_journal(run_id)
            self._agent_steps.pop(session_id, None)
            assert self._agent_runs is not None
            await self._agent_runs.append(
                run_id,
                "final",
                {
                    "text": text,
                    "state": state.value,
                    **(
                        {"rejected_tool_calls": [asdict(call) for call in rejected_tool_calls]}
                        if rejected_tool_calls
                        else {}
                    ),
                },
                state={
                    TurnState.COMPLETED: AgentRunState.COMPLETED,
                    TurnState.CANCELLED: AgentRunState.CANCELLED,
                    TurnState.FAILED: AgentRunState.FAILED,
                }[state],
                error=error,
            )
            await self._broadcast_stream(
                stream_id,
                {
                    "type": "assistant_terminal",
                    "session_id": session_id,
                    "state": state,
                    "error": error,
                    **({"prosody": prosody} if prosody is not None else {}),
                },
            )
        finally:
            if self._run_ids.get(session_id) == run_id:
                self._run_ids.pop(session_id, None)

    async def cancel(self, _turn_id: str, reason: str, *, session_id: str | None = None) -> None:
        conversation = self._conversation
        if conversation is None:
            return
        if self._runtime_profile == "candidate":
            for target_session, run_id in tuple(self._run_ids.items()):
                if session_id is not None and target_session != session_id:
                    continue
                await self._finish_candidate(run_id, target_session, TurnState.CANCELLED, reason)
                await conversation.cancel(target_session)
        for target_session in tuple(self._active_sessions):
            if session_id is None or target_session == session_id:
                await conversation.cancel(target_session)
        if session_id is not None and any(
            other != session_id for other in (*self._active_sessions, *self._run_ids)
        ):
            # One shared body: stopping one activity keeps another session's voice and motion.
            return
        await self._body.cancel("active", reason)

    async def invalidate_memory_context(self) -> None:
        if self._summary_enabled:
            await self.cancel("active", "memory sources changed")

    async def memory_corrected(self, source: UserTextEvent, memory: Memory) -> None:
        await self._ensure_core()
        assert self._store is not None
        assert self._affect_repository is not None
        assert self._relationships is not None
        event = MemoryCorrectedEvent(
            event_id=uuid4(),
            type="memory.corrected.v1",
            source="siro.memory",
            occurred_at=source.occurred_at,
            received_at=datetime.now(UTC),
            trace_id=source.trace_id,
            causation_id=source.event_id,
            session_id=source.session_id,
            turn_id=source.turn_id,
            sequence=source.sequence + 1,
            priority=Priority.INTERACTIVE,
            privacy=source.privacy,
            payload=MemoryCorrectedPayload(
                memory_id=memory.memory_id,
                revision=memory.revision,
                reason="owner corrected a stored memory",
                importance=0.8,
            ),
        )
        result = await AffectCoordinator(
            self._store,
            self._affect_repository,
            self._relationships,
            self._affect,
        ).ingest(event)
        relationship = await self._relationships.current("siro", "owner")
        conflict = RelationshipSystem.update(
            relationship,
            RelationshipEvent.CONFLICT,
            str(event.event_id),
            intensity=result.state.intensity,
        )
        await self._relationships.record("siro", "owner", conflict)
        repair = RelationshipSystem.update(
            conflict.state,
            RelationshipEvent.REPAIR,
            str(event.event_id),
            intensity=result.state.intensity,
        )
        await self._relationships.record("siro", "owner", repair)
        expression = self._expression.decide(
            result, expression_context_from_text("owner correction")
        )
        await self._body.set_emotion(EmotionIntent(expression.expression, expression.intensity))
        await self._hub.broadcast(
            {
                "type": "memory_correction_affect",
                "memory_id": str(memory.memory_id),
                "emotion": result.state.emotion,
                "intensity": result.state.intensity,
                "coping": result.coping.strategy.value,
                "relationship": {
                    "trust": repair.state.trust,
                    "rupture": repair.state.rupture,
                    "repair_history": repair.state.repair_history,
                },
                "source_id": str(event.event_id),
            }
        )

    async def startup(self) -> None:
        if self._runtime_profile == "candidate":
            await self._ensure_core()

    async def activity_snapshot(self, limit: int) -> dict[str, object]:
        # A monitor view must not initialize, migrate or reconcile the store on demand.
        if self._store is None:
            return {"status": "unavailable"}
        return await ActivityMonitor(self._store).snapshot(limit=limit)

    async def activity_changes(self, after: int, limit: int) -> dict[str, object]:
        if self._store is None:
            return {"status": "unavailable"}
        return await ActivityMonitor(self._store).changes(after=after, limit=limit)

    async def stop_activity(self, activity_id: str, reason: str) -> dict[str, object]:
        """Stop one activity; the run id is its generation, so a finished one is never reused."""
        if self._store is None:
            return {"status": "unavailable"}
        monitor = ActivityMonitor(self._store)
        view = await monitor.get(activity_id)
        if view is None:
            return {"status": "not_found"}
        if view["state"] not in ACTIVE_STATES:
            return {"status": "stale", "state": view["state"]}
        if view["kind"] == "agent_run":
            sessions = [s for s, run_id in self._run_ids.items() if run_id == activity_id]
            if not sessions:
                # Durable state says active but no live owner here: nothing safe to cancel.
                return {"status": "not_owned", "state": view["state"]}
            await self.cancel("active", reason, session_id=sessions[0])
            after = await monitor.get(activity_id)
            return {
                "status": "cancelling",
                "state": None if after is None else after["state"],
                "session_id": sessions[0],
            }
        if self._tool_orchestrator is None or view["state"] not in {"proposed", "queued"}:
            # A standalone approved tool runs inside its approval request; it has no fence.
            return {"status": "not_owned", "state": view["state"]}
        await self._tool_orchestrator.discard_unstarted(activity_id)
        after = await monitor.get(activity_id)
        return {"status": "cancelling", "state": None if after is None else after["state"]}

    async def recovery_readback(self, session_id: str) -> dict[str, object] | None:
        await self._ensure_core()
        assert self._agent_runs is not None
        return await self._agent_runs.readback(session_id)

    async def improvement_proposal(self, session_id: str) -> dict[str, object]:
        # A read-only view must not initialize/migrate/reconcile the store on demand.
        if (
            self._runtime_profile != "candidate"
            or not self._session_restore_enabled
            or self._agent_runs is None
        ):
            return {"status": "unavailable", "proposal": None}
        from siro.core.evolution import propose_runtime_improvement

        fact = await self._agent_runs.recent_runtime_status(session_id, privacy=self._privacy.value)
        proposal = propose_runtime_improvement(fact)
        return {
            "status": "awaiting_investigation" if proposal is not None else "no_supported_evidence",
            "proposal": proposal,
        }

    async def _journal_event(self, run_id: str, call_id: str, phase: str, value: object) -> None:
        assert self._agent_runs is not None
        if phase == "dispatch":
            await self._agent_runs.record_dispatch(run_id, call_id)
        else:
            await self._agent_runs.record_observation(run_id, call_id, value)

    @property
    def planning(self) -> bool:
        return self._planning

    def _start_plan_subthread(self, session_id: str, goal: str) -> str:
        if self._planning:
            # One local model: background work runs one at a time (CONSOLE-REDESIGN-PLAN D4).
            return "我還在處理上一件事，做完再開始這件。"  # noqa: RUF001
        self._planning = True
        task = asyncio.create_task(self._plan_subthread(session_id, goal))
        self._background.add(task)
        task.add_done_callback(self._background.discard)
        return "好，我在背景處理這件事，做完會在這裡告訴你。進度可以在監控頁的活動看到。"  # noqa: RUF001

    async def _plan_subthread(self, session_id: str, goal: str) -> None:
        try:
            report = await self.run_agent_plan(session_id, goal)
            summary = (report.summary if report else "") or "這件事我沒能規劃出結果。"
        except asyncio.CancelledError:
            raise
        except Exception:
            logging.getLogger(__name__).exception("agent plan failed")
            summary = "規劃時出了問題，這次沒有完成。"  # noqa: RUF001
        finally:
            self._planning = False
        await self.share_self_note(summary, summary, speak=True)

    async def run_agent_plan(self, session_id: str, goal: str) -> PlanReport | None:
        """R05 planner entry; None unless SIRO_AGENT_PLANNER_ENABLED=1 and a factory is wired."""
        if not self._planner_on() or self._agent_planner_factory is None:
            return None
        await self._ensure_core()
        assert self._agent_runs is not None
        planner = self._planner()
        assert planner is not None
        CURRENT_SESSION.set(session_id)
        return await planner.run(session_id, goal)

    def _planner_on(self) -> bool:
        return planner_enabled(default=self._flag_default)

    @property
    def _flag_default(self) -> str:
        return "1" if self._runtime_profile == "candidate" else "0"

    def _planner(self) -> Coordinator | None:
        if self._agent_planner is None and self._agent_planner_factory is not None:
            assert self._agent_runs is not None
            self._agent_planner = self._agent_planner_factory(self._agent_runs)
            if self._checkpoints is not None:
                self._agent_planner.add_hook(make_checkpoint_hook(self._checkpoints))
        return self._agent_planner

    async def _resume_plans(self) -> None:
        """Resume unfinished read-only plans after a restart (SIRO_AGENT_RESUME_ENABLED=1)."""
        planner = self._planner()
        if self._checkpoints is None or planner is None:
            return
        try:
            await ResumeWorker(
                self._checkpoints,
                planner,
                enabled=lambda: resume_enabled(default=self._flag_default),
            ).resume_all()
        except Exception:
            logging.getLogger(__name__).exception("agent plan resume failed")

    async def _ensure_core(self) -> None:
        if self._core is not None:
            return
        async with self._initializing:
            if self._core is not None:
                return
            store = SQLiteStore(self._data_dir / "siro.db")
            await store.initialize()
            self._store = store
            self._affect_repository = SQLiteAffectRepository(store)
            self._relationships = SQLiteRelationshipRepository(store)
            self._agent_runs = SQLiteAgentRunRepository(store)
            if self._runtime_profile == "candidate":
                await self._agent_runs.reconcile()
                if self._tool_orchestrator is not None:
                    self._tool_orchestrator.journal_hook = self._journal_event
            if (
                resume_enabled(default=self._flag_default)
                and self._planner_on()
                and self._agent_planner_factory is not None
            ):
                self._checkpoints = SQLiteCheckpointRepository(store)
                await self._checkpoints.reconcile()
                self._resume_task = asyncio.create_task(self._resume_plans())
            identities = SQLiteIdentityRepository(store)
            if await identities.get("siro") is None:
                await IdentityService(identities).create(
                    "siro",
                    ImmutableCore(
                        name="SIRO",
                        baseline_identity="誠實、溫暖、會清楚標示能力與記憶來源的數位夥伴",
                        core_values=("誠實", "尊重使用者控制", "不假裝完成"),
                        creator_relationship="由本機 owner 建立的持續夥伴",
                    ),
                    now=datetime.now(UTC),
                )
            if not await self._affect_repository.preferences("siro", "siro"):
                for subject, strength in (
                    ("探索與理解新事物", 0.75),
                    ("有來源且誠實的回答", 0.9),
                ):
                    await self._affect_repository.put_preference(
                        Preference(
                            str(uuid4()),
                            "siro",
                            "siro",
                            "siro",
                            subject,
                            1.0,
                            strength,
                            1.0,
                            "general",
                            "committed",
                            ("identity-core:1",),
                            1,
                        )
                    )
            # A reply cut at the model's output limit is shown as unfinished, so the cap is
            # generous; chatty or reasoning models can exceed the 512 default.
            self._conversation = ConversationEngine(
                self._model if self._tool_decider is None else DecidedToolModel(self._model),
                SQLiteConversationRepository(store),
                max_output_tokens=int(os.environ.get("SIRO_MODEL_MAX_OUTPUT_TOKENS", "1536")),
                # Multi-step work in the resident Claude session can run for minutes.
                timeout_seconds=float(
                    os.environ.get(
                        "SIRO_TURN_TIMEOUT_SECONDS",
                        "900" if resident_enabled(os.environ) else "120",
                    )
                ),
            )
            self._memory_service = MemoryService(SQLiteMemoryRepository(store))
            self._core = CompanionCore(
                identities,
                self._memory_service,
                self._conversation,
            )
