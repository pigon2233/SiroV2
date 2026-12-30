"""Parse optional ESP32 training telemetry without talking to hardware."""

from __future__ import annotations

import json

import pytest

from siro.services.devices.mqtt_subscriber import parse_esp32_telemetry


def test_parse_lux_range_csi_and_radar() -> None:
    payload = {
        "lux": 12.5,
        "range_cm": 84.0,
        "motion": True,
        "csi": {
            "amp_mean": 11.0,
            "amp_var": 3.5,
            "motion_energy": 1.2,
            "bins": [1.0, 2.0, 3.0],
        },
        "radar": [{"present": True, "x_cm": 10.0, "y_cm": 80.0, "speed_cms": -20.0}],
    }
    parsed = parse_esp32_telemetry(json.dumps(payload).encode())
    assert parsed["lux"] == 12.5
    assert parsed["range_cm"] == 84.0
    assert parsed["csi_energy"] == 1.2
    assert parsed["radar_present"] is True
    assert parsed["radar_y"] == 80.0


def test_parse_rejects_empty_or_non_finite() -> None:
    with pytest.raises(ValueError):
        parse_esp32_telemetry(b"{}")
    with pytest.raises(ValueError):
        parse_esp32_telemetry(b'{"lux": -1}')
