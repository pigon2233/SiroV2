"""Thin Python glue layer for SIRO 2.1 silicon companion architecture.

All core logic (thresholds, state machines, decay, filtering, telemetry aggregation)
lives in the Rust PyO3 extension ``siro_companion`` (``rust/siro-companion/``).
"""

from siro.companion.flags import CompanionFlags, flags_from_env
from siro.companion.runtime import (
    CandidateEvent,
    CandidateProvider,
    CompanionRuntime,
    EventSource,
    GuardCheckResult,
    SpeakGateDecision,
    bind_shared_runtime,
    reset_shared_runtime,
    shared_runtime,
)

__all__ = [
    "CandidateEvent",
    "CandidateProvider",
    "CompanionFlags",
    "CompanionRuntime",
    "EventSource",
    "GuardCheckResult",
    "SpeakGateDecision",
    "bind_shared_runtime",
    "flags_from_env",
    "reset_shared_runtime",
    "shared_runtime",
]
