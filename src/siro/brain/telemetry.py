"""Read-only workstation telemetry: what SIRO's brains and their commands are doing right now.

The kiosk draws it as a background dashboard. It only watches: nothing here is ever sent to a
model, and every recording call swallows its own errors so an observer bug cannot break a turn.
Sources are the resident brain's and the background worker's stream-json events (tool calls
and their results) plus a process sample of whatever runs under the `claude` processes.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from collections import deque
from collections.abc import Mapping
from typing import Any

log = logging.getLogger(__name__)

MAX_EVENTS = 200
MAX_TEXT = 160
_SECRET = re.compile(
    r"(?i)((?:api[_-]?key|token|secret|password|passwd|authorization)[\"']?\s*[:=]\s*[\"']?)"
    r"(?!bearer\s)[^\s\"']+"
)
_BEARER = re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._\-]+")
SOURCES = {"main": "主腦", "worker": "背景大腦"}


def redact(text: str, limit: int = MAX_TEXT) -> str:
    """One line, secrets masked, cut to `limit` characters."""
    line = " ".join(str(text).split())
    line = _BEARER.sub(r"\1•••", _SECRET.sub(r"\1•••", line))
    return line if len(line) <= limit else line[: limit - 1] + "…"


def describe_tool(name: str, arguments: object) -> str:
    """The part of a tool call worth showing: the command, file, address or query."""
    data: Mapping[str, Any] = arguments if isinstance(arguments, Mapping) else {}
    for key in ("command", "file_path", "path", "url", "query", "pattern", "description"):
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            return redact(value)
    try:
        return redact(json.dumps(data, ensure_ascii=False)) if data else ""
    except (TypeError, ValueError):
        return ""


class Telemetry:
    """In-memory ring of recent activity; safe to call from any thread, never raises."""

    def __init__(self, *, clock: Any = time.time) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._events: deque[dict[str, object]] = deque(maxlen=MAX_EVENTS)
        self._active: dict[str, dict[str, object]] = {}
        self._states: dict[str, dict[str, object]] = {
            source: {"state": "idle", "since": clock(), "label": ""} for source in SOURCES
        }
        self._seq = 0

    # ---- recording (observer side: must never raise) ----

    def _push(self, source: str, kind: str, title: str, detail: str = "", ok: bool = True) -> None:
        self._seq += 1
        self._events.append(
            {
                "seq": self._seq,
                "at": self._clock(),
                "source": source,
                "kind": kind,
                "title": redact(title, 60),
                "detail": redact(detail),
                "ok": ok,
            }
        )
        from siro.eventlog import emit

        emit(
            "brain.telemetry.v1",
            "brain.telemetry",
            {
                "source": source,
                "kind": kind,
                "title": redact(title, 60),
                "detail": redact(detail),
                "ok": ok,
            },
        )

    def register(self, source: str) -> None:
        """Show an idle row for a worker before it ever runs."""
        with self._lock:
            self._states.setdefault(source, {"state": "idle", "since": self._clock(), "label": ""})

    def state(self, source: str, state: str, label: str = "", **extra: object) -> None:
        try:
            with self._lock:
                previous = self._states.get(source, {})
                if previous.get("state") != state or previous.get("label") != label:
                    self._push(source, state, label or state)
                self._states[source] = {
                    "state": state,
                    "since": self._clock(),
                    "label": redact(label, 120),
                    **extra,
                }
        except Exception:
            log.debug("telemetry state not recorded", exc_info=True)

    def tool_started(self, source: str, ref: str, name: str, arguments: object) -> None:
        try:
            detail = describe_tool(name, arguments)
            with self._lock:
                self._active[f"{source}:{ref}"] = {
                    "source": source,
                    "tool": redact(name, 40),
                    "detail": detail,
                    "since": self._clock(),
                }
                self._push(source, "tool", name, detail)
        except Exception:
            log.debug("telemetry tool not recorded", exc_info=True)

    def tool_finished(self, source: str, ref: str, *, ok: bool = True) -> None:
        try:
            with self._lock:
                entry = self._active.pop(f"{source}:{ref}", None)
                if entry is not None:
                    elapsed = self._clock() - float(entry["since"])  # type: ignore[arg-type]
                    self._push(
                        source,
                        "done" if ok else "error",
                        str(entry["tool"]),
                        f"{elapsed:.1f}s {entry['detail']}",
                        ok,
                    )
        except Exception:
            log.debug("telemetry result not recorded", exc_info=True)

    def clear(self, source: str) -> None:
        """A turn or task ended: nothing it started is still running."""
        try:
            with self._lock:
                for key in [k for k, v in self._active.items() if v["source"] == source]:
                    del self._active[key]
        except Exception:
            log.debug("telemetry clear failed", exc_info=True)

    def observe(self, source: str, event: Mapping[str, object]) -> None:
        """Feed one stream-json event of a claude CLI: tool calls start, tool results end."""
        try:
            kind = event.get("type")
            message = event.get("message")
            content = message.get("content") if isinstance(message, Mapping) else None
            if not isinstance(content, list):
                return
            for block in content:
                if not isinstance(block, Mapping):
                    continue
                if kind == "assistant" and block.get("type") == "tool_use":
                    self.tool_started(
                        source, str(block.get("id")), str(block.get("name")), block.get("input")
                    )
                elif kind == "user" and block.get("type") == "tool_result":
                    self.tool_finished(
                        source, str(block.get("tool_use_id")), ok=not block.get("is_error")
                    )
        except Exception:
            log.debug("telemetry event not observed", exc_info=True)

    # ---- reading ----

    def snapshot(self, after: int = 0) -> dict[str, object]:
        now = self._clock()
        with self._lock:
            events = [e for e in self._events if int(e["seq"]) > after]  # type: ignore[call-overload]
            active = [
                {**entry, "elapsed": round(now - float(entry["since"]), 1)}  # type: ignore[arg-type]
                for entry in self._active.values()
            ]
            states = {
                source: {**value, "elapsed": round(now - float(value["since"]), 1)}  # type: ignore[arg-type]
                for source, value in self._states.items()
            }
            return {
                "seq": self._seq,
                "now": now,
                "events": events,
                "active": active,
                "brains": states,
            }


TELEMETRY = Telemetry()


# ---- process and system sampling (on request only, cached for a second) ----


class ProcessSampler:
    """Processes started by the claude CLIs, plus a few system gauges."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._known: dict[int, Any] = {}
        self._cached: tuple[float, dict[str, object]] | None = None

    def sample(self) -> dict[str, object]:
        with self._lock:
            now = time.monotonic()
            if self._cached is not None and now - self._cached[0] < 1.0:
                return self._cached[1]
            try:
                result = self._sample()
            except Exception:
                log.debug("process sample failed", exc_info=True)
                result = {"processes": [], "system": {}}
            self._cached = (now, result)
            return result

    def _proc(self, process: Any) -> Any:
        known = self._known.get(process.pid)
        if known is not None and known.create_time() == process.create_time():
            return known
        process.cpu_percent(None)  # first call primes the counter
        self._known[process.pid] = process
        return process

    def _sample(self) -> dict[str, object]:
        import psutil  # type: ignore[import-untyped]

        me = os.getuid() if hasattr(os, "getuid") else None
        rows: list[dict[str, object]] = []
        seen: set[int] = set()
        for process in psutil.process_iter(["pid", "name", "cmdline", "uids"]):
            try:
                info = process.info
                if me is not None and info["uids"] is not None and info["uids"].real != me:
                    continue
                cmdline = info["cmdline"] or []
                if (
                    not cmdline
                    or "claude" not in os.path.basename(cmdline[0])
                    or "-p" not in cmdline
                ):
                    continue
                role = "main" if "--input-format" in cmdline else "worker"
                head = self._proc(process)
                rows.append(self._row(head, role, 0, f"claude · {SOURCES[role]}"))
                seen.add(process.pid)
                for child in process.children(recursive=True):
                    if child.pid in seen:
                        continue
                    seen.add(child.pid)
                    depth = 1
                    parent = child.ppid()
                    while parent != process.pid and depth < 6:
                        try:
                            parent = psutil.Process(parent).ppid()
                        except psutil.Error:
                            break
                        depth += 1
                    cmd = " ".join(child.cmdline()) or child.name()
                    rows.append(self._row(self._proc(child), role, depth, redact(cmd)))
            except (psutil.Error, OSError):
                continue
        for pid in [pid for pid in self._known if pid not in seen]:
            del self._known[pid]
        memory = psutil.virtual_memory()
        try:
            load = os.getloadavg()
        except OSError:
            load = (0.0, 0.0, 0.0)
        system = {
            "cpu": psutil.cpu_percent(None),
            "memory": memory.percent,
            "memory_used_gb": round(memory.used / 2**30, 1),
            "memory_total_gb": round(memory.total / 2**30, 1),
            "load": [round(value, 2) for value in load],
            "cores": psutil.cpu_count() or 1,
            "uptime": round(time.time() - psutil.boot_time()),
        }
        return {"processes": rows[:40], "system": system}

    @staticmethod
    def _row(process: Any, role: str, depth: int, command: str) -> dict[str, object]:
        with process.oneshot():
            return {
                "pid": process.pid,
                "role": role,
                "depth": depth,
                "command": command,
                "cpu": round(process.cpu_percent(None), 1),
                "memory_mb": round(process.memory_info().rss / 2**20),
                "elapsed": round(time.time() - process.create_time()),
            }


SAMPLER = ProcessSampler()
