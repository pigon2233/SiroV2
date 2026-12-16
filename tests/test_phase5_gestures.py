"""Tests for Phase 5 0-AI local webcam hand-gesture control (Open_Palm & Thumb_Up)."""

from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

from siro.brain.runner import BrainRunner
from siro.brain.service import BrainService, build_router
from siro.brain.tasks_db import TaskStore
from siro.presence.gestures import (
    GESTURE_ACTIONS,
    GestureController,
    GestureStateMachine,
    GestureTrigger,
)


def test_gesture_state_machine_requires_stable_hold_and_respects_cooldown() -> None:
    sm = GestureStateMachine(min_confidence=0.65, hold_seconds=0.6, cooldown_seconds=1.8)

    # Brief wave / flicker (< 0.6s) must NOT trigger
    assert sm.update("Open_Palm", 0.9, 10.0) is None
    assert sm.update("Open_Palm", 0.9, 10.4) is None
    assert sm.update(None, 0.0, 10.5) is None

    # Unmapped gestures (e.g. Victory, Closed_Fist) must NOT trigger
    assert sm.update("Victory", 0.99, 11.0) is None
    assert sm.update("Victory", 0.99, 12.0) is None

    # Low confidence must NOT trigger
    assert sm.update("Open_Palm", 0.4, 13.0) is None
    assert sm.update("Open_Palm", 0.4, 14.0) is None

    # Hold Open_Palm >= 0.6s -> fires `toggle_mute` ONCE
    assert sm.update("Open_Palm", 0.88, 20.0) is None
    trig = sm.update("Open_Palm", 0.91, 20.65)
    assert trig is not None
    assert trig.gesture == "Open_Palm"
    assert trig.action == "toggle_mute"

    # Continued holding must NOT double-fire
    assert sm.update("Open_Palm", 0.92, 21.0) is None
    assert sm.update("Open_Palm", 0.92, 23.0) is None

    # Releasing and immediately re-holding within cooldown (1.8s) must NOT fire
    assert sm.update(None, 0.0, 21.1) is None
    assert sm.update("Thumb_Up", 0.95, 21.2) is None
    assert sm.update("Thumb_Up", 0.95, 21.9) is None  # still < 20.65 + 1.8 = 22.45

    # After cooldown expires -> Thumb_Up held >= 0.6s fires `focus_home`
    assert sm.update("Thumb_Up", 0.95, 22.6) is not None
    assert sm.update(None, 0.0, 22.7) is None


def test_gesture_actions_contain_only_requested_two_actions() -> None:
    assert set(GESTURE_ACTIONS.keys()) == {"Open_Palm", "Thumb_Up"}
    assert GESTURE_ACTIONS["Open_Palm"][0] == "toggle_mute"
    assert GESTURE_ACTIONS["Thumb_Up"][0] == "focus_home"


def test_gesture_controller_dispatch_and_http_toggle_off_by_default(tmp_path: Path) -> None:
    executed: list[str] = []
    broadcasted: list[GestureTrigger] = []
    ctrl = GestureController(
        on_trigger=broadcasted.append,
        action_executor=lambda act: (executed.append(act), (True, "ok"))[1],
        devices_fn=lambda: [],
    )

    assert ctrl.status().enabled is False
    assert ctrl.status().running is False

    # Direct dispatch triggers both local action executor and WS broadcast callback
    trig = GestureTrigger("Open_Palm", "toggle_mute", "✋ 已暫停語音", 0.9, 100.0)
    ctrl._dispatch_trigger(trig)
    assert executed == ["toggle_mute"]
    assert broadcasted == [trig]
    assert ctrl.status().last_action == "toggle_mute"

    # HTTP endpoints work cleanly (and report friendly error when no camera is attached)
    brain_root = tmp_path / "brain"
    brain_root.mkdir()
    runner = BrainRunner(brain_root, tmp_path, {}, binary=tmp_path / "missing")
    service = BrainService(runner, task_store=TaskStore(tmp_path / "tasks.db"), gestures=ctrl)
    app = FastAPI()
    app.include_router(build_router(service))
    client = TestClient(app)

    g = client.get("/v1/brain/gestures")
    assert g.status_code == 200
    assert g.json()["enabled"] is False
    assert set(g.json()["actions"].keys()) == {"Open_Palm", "Thumb_Up"}

    t_on = client.post("/v1/brain/gestures/toggle", json={"enabled": True})
    assert t_on.status_code == 200
    assert t_on.json()["enabled"] is False
    assert "攝影機" in t_on.json()["error"]

    t_off = client.post("/v1/brain/gestures/toggle", json={"enabled": False})
    assert t_off.status_code == 200
    assert t_off.json()["enabled"] is False
