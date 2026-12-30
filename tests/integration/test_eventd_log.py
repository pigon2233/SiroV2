"""Integration tests for the native event daemon, source fan-in, and rotation."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import time
from pathlib import Path

import pytest

from siro.eventlog.client import EventLogClient
from siro.persistence.activity_events import record_event
from siro.services.presentation.gateway_hub import GatewayHub

ROOT = Path(__file__).resolve().parents[2]
BIN = ROOT / "native" / "siro-eventd" / "build" / "siro-eventd"


def _wait_socket(path: Path, timeout: float = 3.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists():
            try:
                sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                sock.settimeout(0.2)
                sock.connect(str(path))
                sock.close()
                return
            except OSError:
                pass
        time.sleep(0.05)
    raise AssertionError(f"eventd socket not ready: {path}")


def _read_events(directory: Path) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    events = directory / "events"
    if not events.is_dir():
        return rows
    for path in sorted(events.glob("*.jsonl")):
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                rows.append(json.loads(line))
    return rows


@pytest.fixture
def eventd(tmp_path: Path) -> Path:
    if not BIN.is_file():
        subprocess.run([str(ROOT / "scripts" / "build-eventd")], check=True)
    env = os.environ.copy()
    env["SIRO_EVENTD_DIR"] = str(tmp_path)
    env["SIRO_EVENTD_SOCKET"] = str(tmp_path / "eventd.sock")
    env["SIRO_EVENTD_CAMERA_SOURCE"] = "synth"
    env["SIRO_EVENTD_CAMERA"] = "1"
    env["SIRO_EVENTD_CAMERA_FPS"] = "5"
    env["SIRO_EVENTD_MAX_FILE_BYTES"] = "800"
    proc = subprocess.Popen(
        [str(BIN), "--data-dir", str(tmp_path), "--socket", str(tmp_path / "eventd.sock")],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        _wait_socket(tmp_path / "eventd.sock")
        from siro.eventlog.client import _CLIENT

        _CLIENT.reset()
        yield tmp_path
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=3)


def test_events_from_several_sources_land_in_log(
    eventd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SIRO_EVENTD_DIR", str(eventd))
    monkeypatch.setenv("SIRO_EVENTD_SOCKET", str(eventd / "eventd.sock"))
    monkeypatch.setenv("SIRO_EVENTLOG", "1")
    monkeypatch.setenv("SIRO_EVENTD_AUTOSTART", "0")
    client = EventLogClient()
    client.emit("dialogue.user.v1", "test.dialogue", {"text": "hello"}, session_id="s1")
    client.emit("stt.transcript.v1", "audio.stt.local", {"text": "hello"})
    client.emit("sensor.http.event.v1", "devices.http", {"event": "motion_detected"})
    client.emit("affect.state.v1", "core.affect", {"emotion": "calm"})
    client.emit("agenda.saved.v1", "agenda.store", {"pending": 1})
    client.emit("brain.telemetry.v1", "brain.telemetry", {"kind": "tool"})
    client.emit("skill.used.v1", "brain.skills", {"name": "demo"})
    client.emit("computer_use.action.v1", "computer_use.loop", {"ok": True})
    client.emit("self_upgrade.gate.v1", "self_upgrade.gate", {"ok": True})
    client.flush(timeout=2.0)
    deadline = time.monotonic() + 3.0
    types: set[str] = set()
    while time.monotonic() < deadline:
        types = {str(row.get("type")) for row in _read_events(eventd)}
        needed = {
            "dialogue.user.v1",
            "stt.transcript.v1",
            "sensor.http.event.v1",
            "affect.state.v1",
            "agenda.saved.v1",
            "brain.telemetry.v1",
            "camera.frame.v1",
        }
        if needed <= types:
            break
        time.sleep(0.1)
    assert "dialogue.user.v1" in types
    assert "camera.frame.v1" in types
    sample = next(row for row in _read_events(eventd) if row.get("type") == "dialogue.user.v1")
    assert sample["schema_version"] == 1
    assert "mono_ns" in sample and "wall_time" in sample
    assert "intent_id" in sample
    latest = eventd / "frames" / "latest.jpg"
    assert latest.is_file() and latest.stat().st_size > 50


def test_activity_and_hub_hooks_reach_daemon(eventd: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SIRO_EVENTD_DIR", str(eventd))
    monkeypatch.setenv("SIRO_EVENTD_SOCKET", str(eventd / "eventd.sock"))
    monkeypatch.setenv("SIRO_EVENTLOG", "1")
    monkeypatch.setenv("SIRO_EVENTD_AUTOSTART", "0")
    from siro.eventlog.client import _CLIENT

    _CLIENT.reset()
    _CLIENT.start()
    import sqlite3

    connection = sqlite3.connect(":memory:")
    connection.execute(
        "CREATE TABLE activity_events("
        "seq INTEGER PRIMARY KEY, session_id TEXT, entity TEXT, entity_id TEXT, "
        "state TEXT, phase TEXT, recorded_at TEXT)"
    )
    record_event(
        connection,
        session_id="sess",
        entity="tool",
        entity_id="t1",
        state="running",
    )
    hub = GatewayHub()
    import asyncio

    asyncio.run(hub.broadcast({"type": "assistant_started", "session_id": "sess"}))
    from siro.eventlog import flush

    flush(timeout=3.0)
    deadline = time.monotonic() + 5.0
    types: set[str] = set()
    while time.monotonic() < deadline:
        types = {str(row.get("type")) for row in _read_events(eventd)}
        if {"activity.change.v1", "presentation.assistant_started.v1"} <= types:
            break
        time.sleep(0.1)
    assert "activity.change.v1" in types
    assert "presentation.assistant_started.v1" in types


def test_rotation_creates_multiple_event_files(eventd: Path) -> None:
    sock_path = eventd / "eventd.sock"
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.connect(str(sock_path))
    for i in range(40):
        line = json.dumps(
            {
                "op": "event",
                "type": "test.rotate.v1",
                "source": "unit",
                "payload": {"i": i, "pad": "x" * 80},
            }
        )
        sock.sendall(line.encode("utf-8") + b"\n")
    sock.close()
    deadline = time.monotonic() + 3.0
    files: list[Path] = []
    while time.monotonic() < deadline:
        files = list((eventd / "events").glob("*.jsonl"))
        if len(files) >= 2:
            break
        time.sleep(0.1)
    assert len(files) >= 2
