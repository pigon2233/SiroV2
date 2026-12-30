"""Parse the laptop live ESP32 JSON relayed to the gateway over loopback."""

from __future__ import annotations

import json

import pytest

from siro.services.devices.http_sensor import (
    looks_like_live_esp32_telemetry,
    parse_live_esp32_telemetry,
)

LIVE = {
    "src": "esp32",
    "fw": "1.1.0",
    "lux": 42.5,
    "distance_cm": 86.0,
    "csi_ready": True,
    "csi_motion": True,
    "csi_score": 0.73,
    "rssi": -54,
    "btn": 0,
    "temp_c": 26.4,
    "humidity": 51.0,
}


def test_parse_laptop_live_shape_adds_trainer_aliases() -> None:
    parsed = parse_live_esp32_telemetry(json.dumps(LIVE).encode())
    assert parsed["src"] == "esp32"
    assert parsed["fw"] == "1.1.0"
    assert parsed["lux"] == 42.5
    assert parsed["range_cm"] == 86.0
    assert parsed["motion"] is True
    assert parsed["csi_energy"] == 0.73
    assert parsed["temp_c"] == 26.4
    assert parsed["humidity"] == 51.0
    assert looks_like_live_esp32_telemetry(json.dumps(LIVE).encode())


def test_legacy_http_event_is_not_live_telemetry() -> None:
    payload = b'{"device":"siro-node-01","event":"light_update","lux":235.8}'
    assert not looks_like_live_esp32_telemetry(payload)


def test_parse_rejects_bad_live_fields() -> None:
    with pytest.raises(ValueError):
        parse_live_esp32_telemetry(b'{"src":"esp32"}')
    with pytest.raises(ValueError):
        parse_live_esp32_telemetry(b'{"src":"laptop","lux":1}')
    with pytest.raises(ValueError):
        parse_live_esp32_telemetry(b'{"src":"esp32","distance_cm":-1}')
