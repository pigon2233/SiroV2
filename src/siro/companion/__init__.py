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
)

__all__ = [
    "CandidateEvent",
    "CandidateProvider",
    "CompanionFlags",
    "CompanionRuntime",
    "EventSource",
    "GuardCheckResult",
    "SpeakGateDecision",
    "flags_from_env",
]
