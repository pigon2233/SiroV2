"""Non-blocking client for the native append-only event log."""

from siro.eventlog.client import (
    EventLogClient,
    emit,
    ensure_runtime,
    flush,
    stats,
)

__all__ = ["EventLogClient", "emit", "ensure_runtime", "flush", "stats"]
