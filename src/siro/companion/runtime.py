"""Thin orchestration facade connecting SiroV2 hooks to Rust ``siro_companion``."""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

from siro.companion.bridge import load_native
from siro.companion.flags import CompanionFlags, flags_from_env

log = logging.getLogger("siro.companion.runtime")

_SHARED_RUNTIME: CompanionRuntime | None = None
_SHARED_KEY: tuple[object, ...] | None = None

DEFAULT_CONFIG_PATH = Path("config/companion.yaml")
DEFAULT_STANCE_PATH = Path("config/core_stance.yaml")
DEFAULT_FEP_RULES_PATH = Path("memory_ace/rules_fep.json")
DEFAULT_TELEMETRY_LOG_PATH = Path("logs/telemetry.jsonl")


@dataclass(frozen=True, slots=True)
class CandidateEvent:
    """Extension point for Phase 2-4 proactive candidate events (FEP, DGM, Agenda)."""

    event_id: str
    trigger_source: str
    created_at: datetime
    value_score: float
    prompt: str
    fallback: str | None = None


class CandidateProvider(Protocol):
    """Phase 2-4 provider interface for proactive speaking candidates."""

    def source_name(self) -> str: ...

    def candidates(self, now: datetime) -> Sequence[CandidateEvent]: ...


class EventSource(Protocol):
    """Phase 2-4 event source registration interface."""

    def register_provider(self, provider: CandidateProvider) -> None: ...


@dataclass(frozen=True, slots=True)
class GuardCheckResult:
    allowed: bool
    reason: str
    realtime_used: int = 0
    realtime_limit: int = 0
    background_used: int = 0
    background_limit: int = 0


@dataclass(frozen=True, slots=True)
class SpeakGateDecision:
    allowed: bool
    reason: str
    energy: float | None = None


@dataclass(frozen=True, slots=True)
class FilterCheckResult:
    flagged: bool
    matched_patterns: tuple[str, ...]
    should_rewrite: bool
    rewrite_instruction: str


@dataclass(slots=True)
class _PendingOpening:
    event_id: str
    trigger_source: str
    spoken_at: datetime
    topic_age_minutes: float
    user_system_state: str
    interactions_in_window: int


class CompanionRuntime:
    """Holds optional Rust-backed SIRO 2.1 components gated by independent env flags.

    When a flag is OFF (default), the corresponding method is a zero-cost pass-through
    that leaves existing SiroV2 behavior 100% unchanged.
    When a flag is ON but the Rust extension cannot be loaded, an explicit error is logged
    and the method falls back safely to legacy behavior.
    """

    def __init__(
        self,
        *,
        flags: CompanionFlags | None = None,
        config_path: Path = DEFAULT_CONFIG_PATH,
        stance_path: Path = DEFAULT_STANCE_PATH,
        fep_rules_path: Path = DEFAULT_FEP_RULES_PATH,
        telemetry_log_path: Path = DEFAULT_TELEMETRY_LOG_PATH,
        native_module: Any | None = None,
    ) -> None:
        self.flags = flags or flags_from_env()
        self.config_path = config_path
        self.stance_path = stance_path
        self.fep_rules_path = fep_rules_path
        self.telemetry_log_path = telemetry_log_path
        self._providers: list[CandidateProvider] = []
        self._pending: _PendingOpening | None = None
        self._interactions_in_window: int = 0

        self._native: Any | None = None
        if self.flags.any_enabled():
            self._native = (
                native_module if native_module is not None else load_native(warn_if_missing=True)
            )

        self._stance: Any | None = None
        self._guard: Any | None = None
        self._cooldown: Any | None = None
        self._rhythm: Any | None = None
        self._filter: Any | None = None
        self._fep: Any | None = None

        if self._native is not None:
            self._init_components()

    @classmethod
    def from_env(
        cls,
        env: Mapping[str, str] | None = None,
        *,
        root: Path | None = None,
    ) -> CompanionRuntime:
        base = root or Path.cwd()
        return cls(
            flags=flags_from_env(env),
            config_path=base / DEFAULT_CONFIG_PATH,
            stance_path=base / DEFAULT_STANCE_PATH,
            fep_rules_path=base / DEFAULT_FEP_RULES_PATH,
            telemetry_log_path=base / DEFAULT_TELEMETRY_LOG_PATH,
        )

    def _init_components(self) -> None:
        assert self._native is not None
        cfg = str(self.config_path)
        try:
            if self.flags.core_stance:
                self._stance = self._native.CoreStance.from_file(str(self.stance_path))
            if self.flags.heartbeat_guard:
                self._guard = self._native.HeartbeatGuard.from_config_file(cfg)
            if self.flags.cooldown_gate:
                self._cooldown = self._native.CooldownGate.from_config_file(cfg)
            if self.flags.rhythm:
                self._rhythm = self._native.RhythmEngine.from_config_file(cfg)
            if self.flags.anti_sycophancy:
                self._filter = self._native.AntiSycophancyFilter.from_config_file(cfg)
            if self.flags.fep and self.fep_rules_path.exists():
                self._fep = self._native.FepRuleStore.from_files(str(self.fep_rules_path), cfg)
        except Exception as exc:
            log.error(
                "Failed to initialize SIRO 2.1 component (%s: %s); falling back to legacy behavior",
                type(exc).__name__,
                exc,
            )
            self._stance = None
            self._guard = None
            self._cooldown = None
            self._rhythm = None
            self._filter = None
            self._fep = None

    # ---- Extension points (Phase 2-4) --------------------------------------------------

    def register_provider(self, provider: CandidateProvider) -> None:
        self._providers.append(provider)

    def pick_best_candidate(self, now: datetime) -> CandidateEvent | None:
        best: CandidateEvent | None = None
        for provider in self._providers:
            for item in provider.candidates(now):
                if best is None or item.value_score > best.value_score:
                    best = item
        return best

    # ---- Module 0: Core Stance ---------------------------------------------------------

    @property
    def core_stance_active(self) -> bool:
        return self.flags.core_stance and self._stance is not None

    def core_stance_prompt_block(self) -> str | None:
        if not self.core_stance_active:
            return None
        assert self._stance is not None
        return str(self._stance.render_prompt_block())

    # ---- Module 1a: HeartbeatGuard -----------------------------------------------------

    @property
    def heartbeat_guard_active(self) -> bool:
        return self.flags.heartbeat_guard and self._guard is not None

    def check_llm_budget(
        self,
        *,
        lane: str,
        now: datetime,
        estimated_tokens: int = 0,
        is_proactive_or_background: bool = False,
    ) -> GuardCheckResult:
        if not self.heartbeat_guard_active:
            return GuardCheckResult(allowed=True, reason="disabled")
        assert self._guard is not None
        allowed, reason, rt_used, rt_lim, bg_used, bg_lim = self._guard.check_and_consume(
            lane,
            now.isoformat(),
            estimated_tokens,
            is_proactive_or_background,
        )
        return GuardCheckResult(
            allowed=bool(allowed),
            reason=str(reason),
            realtime_used=int(rt_used),
            realtime_limit=int(rt_lim),
            background_used=int(bg_used),
            background_limit=int(bg_lim),
        )

    def peek_llm_budget(
        self,
        *,
        lane: str,
        now: datetime,
        is_proactive_or_background: bool = False,
    ) -> GuardCheckResult:
        """Read remaining budget without consuming a call."""
        if not self.heartbeat_guard_active:
            return GuardCheckResult(allowed=True, reason="disabled")
        self._roll_guard_day(now)
        if is_proactive_or_background and self.is_quiet_hours(now):
            snapshot = self._guard_snapshot()
            return GuardCheckResult(
                allowed=False,
                reason="quiet_hours",
                realtime_used=snapshot[0],
                realtime_limit=snapshot[1],
                background_used=snapshot[2],
                background_limit=snapshot[3],
            )
        rt_used, rt_lim, bg_used, bg_lim = self._guard_snapshot()[:4]
        if lane == "realtime":
            allowed = rt_used < rt_lim
            reason = "allowed" if allowed else "realtime_call_limit_exceeded"
        elif lane == "background":
            allowed = bg_used < bg_lim
            reason = "allowed" if allowed else "background_call_limit_exceeded"
        else:
            allowed = False
            reason = f"unknown_lane:{lane}"
        return GuardCheckResult(
            allowed=allowed,
            reason=reason,
            realtime_used=rt_used,
            realtime_limit=rt_lim,
            background_used=bg_used,
            background_limit=bg_lim,
        )

    def _roll_guard_day(self, now: datetime) -> None:
        assert self._guard is not None
        roll = getattr(self._guard, "roll_day", None)
        if callable(roll):
            roll(now.isoformat())

    def _guard_snapshot(self) -> tuple[int, int, int, int]:
        assert self._guard is not None
        snapshot = getattr(self._guard, "snapshot", None)
        if callable(snapshot):
            values = snapshot()
            return int(values[0]), int(values[1]), int(values[2]), int(values[3])
        return 0, 0, 0, 0

    def is_quiet_hours(self, now: datetime) -> bool:
        if not self.heartbeat_guard_active:
            return False
        assert self._guard is not None
        return bool(self._guard.is_quiet_hours(now.isoformat()))

    # ---- Module 1b & 1c: CooldownGate + RhythmEngine -----------------------------------

    @property
    def cooldown_gate_active(self) -> bool:
        return self.flags.cooldown_gate and self._cooldown is not None

    @property
    def rhythm_active(self) -> bool:
        return self.flags.rhythm and self._rhythm is not None

    def classify_user_state(
        self,
        now: datetime,
        *,
        idle_minutes: int = 0,
        active_app_class: str | None = None,
        active_process: str | None = None,
        is_fullscreen: bool = False,
        minutes_since_last_work_chat: int | None = None,
    ) -> str:
        if self._native is None:
            return "idle_light"
        return str(
            self._native.py_classify_user_state(
                str(self.config_path),
                now.isoformat(),
                idle_minutes,
                active_app_class,
                active_process,
                is_fullscreen,
                minutes_since_last_work_chat,
            )
        )

    def check_proactive_gate(
        self,
        *,
        now: datetime,
        current_user_state: str,
        topic_created_at: datetime,
        minutes_since_last_chat: int = 30,
    ) -> SpeakGateDecision:
        if self.heartbeat_guard_active and self.is_quiet_hours(now):
            return SpeakGateDecision(allowed=False, reason="quiet_hours")

        energy: float | None = None
        if self.rhythm_active:
            assert self._rhythm is not None
            ok, energy_val, reason = self._rhythm.can_open_window(
                now.isoformat(),
                current_user_state,
                minutes_since_last_chat,
            )
            energy = float(energy_val)
            if not ok:
                return SpeakGateDecision(allowed=False, reason=str(reason), energy=energy)

        if self.cooldown_gate_active:
            assert self._cooldown is not None
            ok, reason = self._cooldown.can_speak(
                now.isoformat(),
                current_user_state,
                topic_created_at.isoformat(),
            )
            if not ok:
                return SpeakGateDecision(allowed=False, reason=str(reason), energy=energy)

        return SpeakGateDecision(allowed=True, reason="allowed", energy=energy)

    def record_proactive_opening(
        self,
        *,
        event_id: str,
        trigger_source: str,
        now: datetime,
        topic_created_at: datetime,
        user_system_state: str,
    ) -> None:
        if not (self.cooldown_gate_active or self.flags.telemetry):
            return
        age_minutes = max(0.0, (now - topic_created_at).total_seconds() / 60.0)
        self._pending = _PendingOpening(
            event_id=event_id,
            trigger_source=trigger_source,
            spoken_at=now,
            topic_age_minutes=age_minutes,
            user_system_state=user_system_state,
            interactions_in_window=self._interactions_in_window,
        )

    def flush_ignored_if_expired(self, now: datetime) -> str | None:
        """If a pending proactive opening timed out with no reply, records ``ignored``."""
        if self._pending is None or self._native is None:
            return None
        elapsed_min = max(0.0, (now - self._pending.spoken_at).total_seconds() / 60.0)
        outcome = str(
            self._native.py_classify_outcome(
                str(self.config_path),
                None,
                elapsed_min,
                None,
                0,
            )
        )
        if outcome != "ignored":
            return None
        pending = self._pending
        self._pending = None
        if self.cooldown_gate_active:
            assert self._cooldown is not None
            self._cooldown.record_outcome("ignored", pending.user_system_state, now.isoformat())
        self._write_telemetry(pending, outcome="ignored", latency_sec=None, turns_continued=0)
        return "ignored"

    def record_user_message(
        self,
        *,
        text: str,
        now: datetime,
        user_system_state: str,
        turns_continued: int = 1,
    ) -> str:
        """Records user reply (classifying welcome/annoyed/user_initiated) and updates gate."""
        self._interactions_in_window += 1
        if self._native is None:
            return "user_initiated"

        if self._pending is not None:
            pending = self._pending
            elapsed_sec = max(0.0, (now - pending.spoken_at).total_seconds())
            elapsed_min = elapsed_sec / 60.0
            outcome = str(
                self._native.py_classify_outcome(
                    str(self.config_path),
                    text,
                    elapsed_min,
                    None,
                    turns_continued,
                )
            )
            self._pending = None
            if self.cooldown_gate_active:
                assert self._cooldown is not None
                self._cooldown.record_outcome(outcome, pending.user_system_state, now.isoformat())
            self._write_telemetry(
                pending,
                outcome=outcome,
                latency_sec=elapsed_sec,
                turns_continued=turns_continued if outcome == "welcome" else 0,
            )
            return outcome

        if self.cooldown_gate_active:
            assert self._cooldown is not None
            self._cooldown.record_outcome("user_initiated", user_system_state, now.isoformat())
        return "user_initiated"

    def record_ui_closed(self, *, now: datetime) -> str | None:
        """Optional callback reserved for UI close events within the annoyed window."""
        if self._pending is None or self._native is None:
            return None
        elapsed_sec = int(max(0.0, (now - self._pending.spoken_at).total_seconds()))
        outcome = str(
            self._native.py_classify_outcome(
                str(self.config_path),
                None,
                elapsed_sec / 60.0,
                elapsed_sec,
                0,
            )
        )
        if outcome != "annoyed":
            return None
        pending = self._pending
        self._pending = None
        if self.cooldown_gate_active:
            assert self._cooldown is not None
            self._cooldown.record_outcome("annoyed", pending.user_system_state, now.isoformat())
        self._write_telemetry(
            pending,
            outcome="annoyed",
            latency_sec=float(elapsed_sec),
            turns_continued=0,
        )
        return "annoyed"

    def _write_telemetry(
        self,
        pending: _PendingOpening,
        *,
        outcome: str,
        latency_sec: float | None,
        turns_continued: int,
    ) -> None:
        if not self.flags.telemetry or self._native is None:
            return
        try:
            self._native.py_append_telemetry(
                str(self.telemetry_log_path),
                pending.spoken_at.isoformat(),
                pending.event_id,
                pending.trigger_source,
                pending.topic_age_minutes,
                pending.user_system_state,
                pending.interactions_in_window,
                outcome,
                latency_sec,
                turns_continued,
            )
        except Exception:
            log.exception("Failed to append SIRO 2.1 telemetry record")

    # ---- Module 3: AntiSycophancyFilter ------------------------------------------------

    @property
    def anti_sycophancy_active(self) -> bool:
        return self.flags.anti_sycophancy and self._filter is not None

    def inspect_reply(self, text: str) -> FilterCheckResult:
        if not self.anti_sycophancy_active:
            return FilterCheckResult(False, (), False, "")
        assert self._filter is not None
        flagged, matched, should_rewrite, instruction = self._filter.inspect(text)
        return FilterCheckResult(
            flagged=bool(flagged),
            matched_patterns=tuple(str(p) for p in matched),
            should_rewrite=bool(should_rewrite),
            rewrite_instruction=str(instruction),
        )

    # ---- Module 4: FEP Rules Core ------------------------------------------------------

    @property
    def fep_store(self) -> Any | None:
        return self._fep


def _runtime_key(
    env: Mapping[str, str] | None,
    root: Path | None,
) -> tuple[object, ...]:
    flags = flags_from_env(env)
    base = root or Path.cwd()
    return (
        flags.core_stance,
        flags.heartbeat_guard,
        flags.cooldown_gate,
        flags.rhythm,
        flags.anti_sycophancy,
        flags.fep,
        flags.telemetry,
        str(base.resolve()),
    )


def shared_runtime(
    env: Mapping[str, str] | None = None,
    *,
    root: Path | None = None,
) -> CompanionRuntime:
    """Process-wide runtime so conversation and agenda share heartbeat counters."""
    global _SHARED_RUNTIME, _SHARED_KEY
    key = _runtime_key(env, root)
    if _SHARED_RUNTIME is None or key != _SHARED_KEY:
        _SHARED_RUNTIME = CompanionRuntime.from_env(env, root=root)
        _SHARED_KEY = key
    return _SHARED_RUNTIME


def bind_shared_runtime(runtime: CompanionRuntime) -> CompanionRuntime:
    """Register an existing runtime as the process-wide instance."""
    global _SHARED_RUNTIME, _SHARED_KEY
    _SHARED_RUNTIME = runtime
    _SHARED_KEY = (
        runtime.flags.core_stance,
        runtime.flags.heartbeat_guard,
        runtime.flags.cooldown_gate,
        runtime.flags.rhythm,
        runtime.flags.anti_sycophancy,
        runtime.flags.fep,
        runtime.flags.telemetry,
        str(runtime.config_path.parent.parent.resolve())
        if runtime.config_path.name == "companion.yaml"
        else str(runtime.config_path.resolve()),
    )
    return runtime


def reset_shared_runtime() -> None:
    """Drop the process-wide runtime (tests)."""
    global _SHARED_RUNTIME, _SHARED_KEY
    _SHARED_RUNTIME = None
    _SHARED_KEY = None
