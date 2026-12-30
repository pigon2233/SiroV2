"""Non-blocking client for the native append-only event log."""

from siro.eventlog.client import (
    EventLogClient,
    emit,
    ensure_runtime,
    flush,
    stats,
)
from siro.eventlog.routing import log_decision, log_followup, log_outcome, shadow_consult

__all__ = [
    "EventLogClient",
    "emit",
    "ensure_runtime",
    "flush",
    "log_decision",
    "log_followup",
    "log_outcome",
    "shadow_consult",
    "stats",
]
