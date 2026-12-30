"""Python body adapter logs motion intents for JEPA action tokens."""

from __future__ import annotations

import pytest

from siro.adapters.body.web import MinimalWebBodyAdapter
from siro.ports.body import EmotionIntent, GestureIntent, LookIntent


class RecordingTransport:
    def __init__(self) -> None:
        self.connected = True
        self.messages: list[dict[str, object]] = []

    async def send(self, message: dict[str, object]) -> None:
        self.messages.append(message)


@pytest.mark.asyncio
async def test_body_adapter_emits_motion_events(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[str, dict[str, object]]] = []

    def fake_emit(
        event_type: str, source: str, payload: dict[str, object] | None = None, **_: object
    ) -> None:
        seen.append((event_type, dict(payload or {})))

    monkeypatch.setattr("siro.eventlog.emit", fake_emit)
    body = MinimalWebBodyAdapter(RecordingTransport())
    assert await body.set_emotion(EmotionIntent("happy", 0.7))
    assert await body.gesture(GestureIntent("wave", 1.0))
    assert await body.look(LookIntent(0.2, -0.1))
    types = [item[0] for item in seen]
    assert "body.expression.v1" in types
    assert "body.gesture.v1" in types
    assert "body.gaze.v1" in types
