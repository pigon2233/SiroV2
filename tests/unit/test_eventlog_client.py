"""Unit tests for the non-blocking event log client."""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from siro.eventlog.client import EventLogClient, emit


def test_emit_never_raises_when_daemon_is_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SIRO_EVENTD_DIR", str(tmp_path))
    monkeypatch.setenv("SIRO_EVENTD_SOCKET", str(tmp_path / "missing.sock"))
    monkeypatch.setenv("SIRO_EVENTLOG", "1")
    emit("test.absent.v1", "unit", {"ok": True})
    time.sleep(0.05)


def test_reset_reconnects_after_socket_path_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SIRO_EVENTLOG", "1")
    monkeypatch.setenv("SIRO_EVENTD_SOCKET", str(tmp_path / "missing.sock"))
    client = EventLogClient()
    client.start()
    client.emit("test.before_reset.v1", "unit", {"ok": True})
    client.reset()
    assert client._thread is None
    client.start()
    assert client._thread is not None and client._thread.is_alive()
    client.stop()


def test_full_queue_increments_drop_counter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SIRO_EVENTLOG", "1")
    monkeypatch.setenv("SIRO_EVENTD_SOCKET", str(tmp_path / "missing.sock"))
    client = EventLogClient()
    client.start()
    for _ in range(2000):
        client.emit("test.flood.v1", "unit", {"n": 1})
    assert client.drops >= 1
    client.stop()
