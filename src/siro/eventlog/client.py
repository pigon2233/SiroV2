"""Best-effort event enqueue. Never raises into Siro callers."""

from __future__ import annotations

import contextlib
import json
import os
import queue
import socket
import subprocess
import threading
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

_SECRET_KEYS = ("api_key", "token", "secret", "password", "authorization", "passwd")
_MAX_PAYLOAD_BYTES = 24_000
_QUEUE_SIZE = 1024


def _truthy_off(value: str | None) -> bool:
    return (value or "").strip() == "0"


def eventd_dir() -> Path:
    explicit = os.environ.get("SIRO_EVENTD_DIR")
    if explicit:
        return Path(explicit)
    data = Path(os.environ.get("SIRO_DATA_DIR", ".siro-data"))
    return data / "eventd"


def eventd_socket() -> Path:
    explicit = os.environ.get("SIRO_EVENTD_SOCKET")
    if explicit:
        return Path(explicit)
    return eventd_dir() / "eventd.sock"


def _redact(value: Any) -> Any:
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for key, item in value.items():
            lowered = str(key).lower()
            if any(part in lowered for part in _SECRET_KEYS):
                out[str(key)] = "•••"
            else:
                out[str(key)] = _redact(item)
        return out
    if isinstance(value, list):
        return [_redact(item) for item in value[:64]]
    if isinstance(value, (str, int, float, bool)) or value is None:
        if isinstance(value, str) and len(value) > 4000:
            return value[:4000]
        return value
    return str(value)[:500]


def _binary_path() -> Path | None:
    env = os.environ.get("SIRO_EVENTD_BIN")
    candidates = []
    if env:
        candidates.append(Path(env))
    root = Path(__file__).resolve().parents[3]
    candidates.extend(
        [
            root / "native" / "siro-eventd" / "build" / "siro-eventd",
            Path("/usr/local/bin/siro-eventd"),
        ]
    )
    for path in candidates:
        if path.is_file() and os.access(path, os.X_OK):
            return path
    return None


class EventLogClient:
    def __init__(self) -> None:
        self._queue: queue.Queue[bytes | None] = queue.Queue(maxsize=_QUEUE_SIZE)
        self._drops = 0
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._sock: socket.socket | None = None
        self._sock_path: str | None = None

    @property
    def drops(self) -> int:
        with self._lock:
            return self._drops

    def reset(self) -> None:
        """Drop queued events and reconnect on the next emit.

        Tests switch ``SIRO_EVENTD_SOCKET`` between fixtures. Closing the socket
        from this thread while the writer is blocked in ``sendall`` can leave the
        writer attached to a dead daemon, so reset stops and restarts the writer.
        """
        self.stop()
        while True:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                break
        with self._lock:
            self._drops = 0
        self._stop.clear()

    def stop(self) -> None:
        self._stop.set()
        with contextlib.suppress(queue.Full):
            self._queue.put_nowait(None)
        thread = self._thread
        if thread is not None:
            thread.join(timeout=1.0)
        self._thread = None
        self._close_sock()

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(target=self._run, name="siro-eventlog", daemon=True)
            self._thread.start()

    def emit(
        self,
        event_type: str,
        source: str,
        payload: Mapping[str, Any] | None = None,
        *,
        session_id: str | None = None,
        intent_id: str | None = None,
    ) -> None:
        if _truthy_off(os.environ.get("SIRO_EVENTLOG", "1")):
            return
        try:
            self.start()
            body = {
                "op": "event",
                "type": event_type,
                "source": source,
                "session_id": session_id,
                "intent_id": intent_id,
                "payload": _redact(dict(payload or {})),
            }
            raw = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            if len(raw) > _MAX_PAYLOAD_BYTES:
                body["payload"] = {"truncated": True, "type": event_type}
                raw = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            self._queue.put_nowait(raw + b"\n")
        except queue.Full:
            with self._lock:
                self._drops += 1
        except Exception:
            with self._lock:
                self._drops += 1

    def flush(self, timeout: float = 2.0) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and not self._queue.empty():
            time.sleep(0.01)
        return self._request({"op": "flush"})

    def stats(self) -> dict[str, Any]:
        remote = self._request({"op": "stats"})
        remote["client_drops"] = self.drops
        return remote

    def _request(self, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.settimeout(0.5)
            sock.connect(str(eventd_socket()))
            sock.sendall(json.dumps(payload, separators=(",", ":")).encode("utf-8") + b"\n")
            data = sock.recv(4096)
            sock.close()
            parsed = json.loads(data.decode("utf-8"))
            return parsed if isinstance(parsed, dict) else {}
        except Exception:
            return {"ok": False}

    def _close_sock(self) -> None:
        if self._sock is not None:
            with contextlib.suppress(Exception):
                self._sock.close()
        self._sock = None
        self._sock_path = None

    def _connect(self) -> socket.socket | None:
        path = str(eventd_socket())
        try:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.settimeout(0.2)
            sock.connect(path)
            sock.settimeout(None)
            self._sock_path = path
            return sock
        except Exception:
            self._sock_path = None
            return None

    def _run(self) -> None:
        backoff = 0.2
        while not self._stop.is_set():
            current = str(eventd_socket())
            if self._sock is not None and self._sock_path != current:
                self._close_sock()
            if self._sock is None:
                self._sock = self._connect()
                if self._sock is None:
                    time.sleep(backoff)
                    backoff = min(backoff * 2, 0.4)
                    # Drop queued items slowly so a missing daemon cannot grow forever
                    # after the bounded queue fills; emit() already drop-counts overflow.
                    continue
                backoff = 0.2
            try:
                item = self._queue.get(timeout=0.2)
            except queue.Empty:
                continue
            if item is None:
                break
            try:
                assert self._sock is not None
                self._sock.sendall(item)
            except Exception:
                self._close_sock()
                self._sock = self._connect()
                if self._sock is not None:
                    try:
                        self._sock.sendall(item)
                        continue
                    except Exception:
                        self._close_sock()
                with self._lock:
                    self._drops += 1


_CLIENT = EventLogClient()
_SPAWNED: subprocess.Popen[bytes] | None = None


def emit(
    event_type: str,
    source: str,
    payload: Mapping[str, Any] | None = None,
    *,
    session_id: str | None = None,
    intent_id: str | None = None,
) -> None:
    try:
        _CLIENT.emit(
            event_type,
            source,
            payload,
            session_id=session_id,
            intent_id=intent_id,
        )
    except Exception:
        return


def flush(timeout: float = 2.0) -> dict[str, Any]:
    try:
        return _CLIENT.flush(timeout=timeout)
    except Exception:
        return {"ok": False}


def stats() -> dict[str, Any]:
    try:
        return _CLIENT.stats()
    except Exception:
        return {"ok": False, "client_drops": _CLIENT.drops}


def ensure_runtime() -> None:
    """Start the client thread and, when enabled, the native daemon. Never raises."""
    global _SPAWNED
    try:
        if _truthy_off(os.environ.get("SIRO_EVENTLOG", "1")):
            return
        _CLIENT.start()
        if os.environ.get("PYTEST_CURRENT_TEST"):
            return
        autostart = os.environ.get("SIRO_EVENTD_AUTOSTART", "1").strip()
        if autostart == "0":
            return
        if eventd_socket().exists():
            return
        binary = _binary_path()
        if binary is None:
            return
        directory = eventd_dir()
        directory.mkdir(parents=True, exist_ok=True)
        env = os.environ.copy()
        env.setdefault("SIRO_EVENTD_DIR", str(directory))
        env.setdefault("SIRO_EVENTD_SOCKET", str(eventd_socket()))
        log_path = directory / "eventd.log"
        log_file = log_path.open("ab")
        _SPAWNED = subprocess.Popen(
            [str(binary), "--data-dir", str(directory), "--socket", str(eventd_socket())],
            stdout=log_file,
            stderr=log_file,
            env=env,
            start_new_session=True,
        )
    except Exception:
        return
