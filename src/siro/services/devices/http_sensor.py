"""Validate the existing ESP32 HTTP events before projecting local observations.

This service is transport-neutral: an authenticated gateway route may call it,
but the standalone Windows receiver does not call it yet.
"""

from __future__ import annotations

import json
import math
from datetime import datetime
from typing import Any

from siro.contracts.events import Privacy
from siro.core.devices import DeviceDescriptor, DeviceProperty, DeviceRegistry
from siro.core.world import WorldModel, WorldStatus

_EVENTS = {"light_update", "motion_detected", "motion_cleared", "button_pressed"}
_MAX_LUX = 65535 / 1.2
_LIVE_SENSOR_KEYS = {
    "lux",
    "distance_cm",
    "csi_ready",
    "csi_motion",
    "csi_score",
    "rssi",
    "btn",
    "temp_c",
    "humidity",
}


def http_sensor_descriptor(device_id: str, *, location: str | None = None) -> DeviceDescriptor:
    return DeviceDescriptor(
        device_id=device_id,
        adapter="esp32_http",
        location=location,
        properties={
            "motion": DeviceProperty(type="boolean"),
            "illuminance": DeviceProperty(type="number", unit="lx"),
            "last_button_press_at": DeviceProperty(type="string"),
        },
        actions={},
        availability_ttl_ms=20_000,
        privacy=Privacy.LOCAL_ONLY,
    )


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON field")
        result[key] = value
    return result


def parse_http_sensor_event(payload: bytes, *, device_id: str) -> tuple[str, float | None]:
    if not payload or len(payload) > 4096:
        raise ValueError("sensor payload size is invalid")
    try:
        parsed = json.loads(payload.decode("utf-8"), object_pairs_hook=_unique_object)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError("invalid sensor JSON") from error
    if not isinstance(parsed, dict) or parsed.get("device") != device_id:
        raise ValueError("unknown sensor device")
    event = parsed.get("event")
    if not isinstance(event, str) or event not in _EVENTS:
        raise ValueError("unknown sensor event")
    expected = {"device", "event", "lux"} if event == "light_update" else {"device", "event"}
    if set(parsed) != expected:
        raise ValueError("unexpected or missing sensor fields")
    if event != "light_update":
        return event, None
    lux = parsed["lux"]
    if type(lux) not in (int, float):
        raise ValueError("invalid illuminance")
    try:
        measured = float(lux)
    except OverflowError as error:
        raise ValueError("invalid illuminance") from error
    if not math.isfinite(measured) or not 0 <= measured <= _MAX_LUX:
        raise ValueError("invalid illuminance")
    return event, measured


def _finite_number(value: object, *, lo: float, hi: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("expected a finite number")
    measured = float(value)
    if not math.isfinite(measured) or not lo <= measured <= hi:
        raise ValueError("number out of range")
    return measured


def _as_bool(value: object) -> bool:
    if type(value) is bool:
        return value
    if type(value) is int and value in (0, 1):
        return bool(value)
    raise ValueError("expected boolean")


def looks_like_live_esp32_telemetry(payload: bytes) -> bool:
    """True when the loopback relay forwarded the laptop's live ESP32 JSON."""

    if not payload or len(payload) > 4096:
        return False
    try:
        parsed = json.loads(payload.decode("utf-8"), object_pairs_hook=_unique_object)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return False
    if not isinstance(parsed, dict) or "event" in parsed:
        return False
    if parsed.get("src") == "esp32":
        return True
    return bool(_LIVE_SENSOR_KEYS & parsed.keys()) and "device" not in parsed


def parse_live_esp32_telemetry(payload: bytes) -> dict[str, Any]:
    """Validate the laptop live ESP32 JSON and add trainer aliases."""

    if not payload or len(payload) > 4096:
        raise ValueError("sensor payload size is invalid")
    try:
        parsed = json.loads(payload.decode("utf-8"), object_pairs_hook=_unique_object)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError("invalid sensor JSON") from error
    if not isinstance(parsed, dict):
        raise ValueError("sensor payload must be an object")
    if "src" in parsed and parsed["src"] != "esp32":
        raise ValueError("unknown telemetry source")
    out: dict[str, Any] = {}
    if "src" in parsed:
        out["src"] = "esp32"
    if "fw" in parsed:
        fw = parsed["fw"]
        if not isinstance(fw, str) or not fw or len(fw) > 32:
            raise ValueError("invalid firmware version")
        out["fw"] = fw
    if "lux" in parsed:
        out["lux"] = _finite_number(parsed["lux"], lo=0.0, hi=_MAX_LUX)
    if "distance_cm" in parsed:
        out["distance_cm"] = _finite_number(parsed["distance_cm"], lo=0.0, hi=800.0)
        out["range_cm"] = out["distance_cm"]
    if "csi_ready" in parsed:
        out["csi_ready"] = _as_bool(parsed["csi_ready"])
    if "csi_motion" in parsed:
        out["csi_motion"] = _as_bool(parsed["csi_motion"])
        out["motion"] = out["csi_motion"]
    if "csi_score" in parsed:
        out["csi_score"] = _finite_number(parsed["csi_score"], lo=0.0, hi=1_000_000.0)
        out["csi_energy"] = out["csi_score"]
    if "rssi" in parsed:
        out["rssi"] = _finite_number(parsed["rssi"], lo=-120.0, hi=0.0)
    if "btn" in parsed:
        btn = parsed["btn"]
        if type(btn) is bool or (type(btn) is int and 0 <= btn <= 1_000_000):
            out["btn"] = btn
        else:
            raise ValueError("invalid button field")
    if "temp_c" in parsed:
        out["temp_c"] = _finite_number(parsed["temp_c"], lo=-40.0, hi=85.0)
    if "humidity" in parsed:
        out["humidity"] = _finite_number(parsed["humidity"], lo=0.0, hi=100.0)
    if not (_LIVE_SENSOR_KEYS & out.keys()):
        raise ValueError("telemetry payload has no usable fields")
    return out


class Esp32HttpSensorProjector:
    def __init__(self, registry: DeviceRegistry, *, device_id: str) -> None:
        self._registry = registry
        self._device_id = device_id

    async def handle(self, payload: bytes, *, now: datetime) -> None:
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("sensor observation time must include a timezone")
        from siro.eventlog import emit

        if looks_like_live_esp32_telemetry(payload):
            parsed = parse_live_esp32_telemetry(payload)
            emit(
                "sensor.esp32.telemetry.v1",
                "devices.http",
                {"device_id": self._device_id, **parsed},
            )
            if "lux" in parsed:
                await self._registry.record_property(
                    self._device_id, "illuminance", parsed["lux"], observed_at=now
                )
            motion = parsed.get("motion")
            if isinstance(motion, bool):
                await self._registry.record_property(
                    self._device_id, "motion", motion, observed_at=now
                )
            btn = parsed.get("btn")
            if btn is True or (isinstance(btn, int) and btn > 0):
                await self._registry.record_property(
                    self._device_id, "last_button_press_at", now.isoformat(), observed_at=now
                )
            return
        event, lux = parse_http_sensor_event(payload, device_id=self._device_id)
        emit(
            "sensor.http.event.v1",
            "devices.http",
            {"device_id": self._device_id, "event": event, "lux": lux},
        )
        if event == "light_update":
            assert lux is not None
            await self._registry.record_property(
                self._device_id, "illuminance", lux, observed_at=now
            )
        elif event in {"motion_detected", "motion_cleared"}:
            await self._registry.record_property(
                self._device_id, "motion", event == "motion_detected", observed_at=now
            )
        else:
            await self._registry.record_property(
                self._device_id, "last_button_press_at", now.isoformat(), observed_at=now
            )


async def http_sensor_state_snapshot(
    world: WorldModel, *, device_id: str, now: datetime
) -> dict[str, Any]:
    properties: dict[str, dict[str, object]] = {}
    for name in ("illuminance", "motion", "last_button_press_at"):
        current = await world.current(device_id, name, now=now)
        if current.status is WorldStatus.KNOWN and current.observation is not None:
            properties[name] = {
                "status": "known",
                "value": current.observation.value,
                "observed_at": current.observation.observed_at.isoformat(),
                "source_id": current.observation.source_id,
            }
        else:
            properties[name] = {"status": "unknown", "value": None}
    return {"device_id": device_id, "properties": properties}
