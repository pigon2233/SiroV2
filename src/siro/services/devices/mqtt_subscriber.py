"""Optional MQTT subscriber that projects ESP32 sensor state into the device registry."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import aiomqtt

from siro.contracts.events import Privacy
from siro.core.devices import (
    DeviceAvailability,
    DeviceDescriptor,
    DeviceProperty,
    DeviceRegistry,
)
from siro.core.world import WorldModel, WorldStatus
from siro.persistence.devices import SQLiteDeviceRepository
from siro.services.devices.mqtt import MqttStateProjector

_LOGGER = logging.getLogger(__name__)
# The node reports every ~10 s but its Wi-Fi link can stall for tens of seconds; a short TTL made
# readings expire before they were delivered.
_TTL_MS = 60_000
_DIAG_LOG_LIMIT = 4_000_000


def mqtt_sensor_descriptor(device_id: str, *, location: str | None = None) -> DeviceDescriptor:
    return DeviceDescriptor(
        device_id=device_id,
        adapter="esp32_mqtt",
        location=location,
        properties={
            "motion": DeviceProperty(type="boolean"),
            "illuminance": DeviceProperty(type="number", unit="lx"),
            "button_down": DeviceProperty(type="boolean"),
            "button_press_count": DeviceProperty(type="number"),
            "range_cm": DeviceProperty(type="number", unit="cm"),
            "csi_energy": DeviceProperty(type="number"),
            "csi_variance": DeviceProperty(type="number"),
            "radar_present": DeviceProperty(type="boolean"),
            "radar_x": DeviceProperty(type="number", unit="cm"),
            "radar_y": DeviceProperty(type="number", unit="cm"),
            "radar_speed": DeviceProperty(type="number", unit="cm/s"),
        },
        actions={},
        availability_ttl_ms=_TTL_MS,
        privacy=Privacy.LOCAL_ONLY,
    )


_STATE_PROPERTIES = (
    "illuminance",
    "motion",
    "button_down",
    "button_press_count",
    "range_cm",
    "csi_energy",
    "csi_variance",
    "radar_present",
    "radar_x",
    "radar_y",
    "radar_speed",
)
_TELEMETRY_MAX_BYTES = 4096


async def mqtt_sensor_state_snapshot(
    world: WorldModel, *, device_id: str, now: datetime
) -> dict[str, Any]:
    properties: dict[str, dict[str, object]] = {}
    for name in _STATE_PROPERTIES:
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


async def ensure_mqtt_sensor(
    repository: SQLiteDeviceRepository,
    registry: DeviceRegistry,
    device_id: str,
    location: str | None,
) -> None:
    """Register the node, or bring an older registration (e.g. a shorter TTL) up to date."""

    desired = mqtt_sensor_descriptor(device_id, location=location)
    existing = await repository.get(device_id)
    if existing is not None and existing.descriptor.adapter != desired.adapter:
        raise ValueError("ESP32 MQTT device ID belongs to another adapter")
    if existing is None or existing.descriptor != desired:
        await registry.register(desired)


class Esp32MqttSubscriber:
    """Subscribes to one device's state and availability topics; reconnects with backoff."""

    def __init__(
        self,
        registry: DeviceRegistry,
        *,
        host: str,
        port: int,
        device_id: str,
        username: str | None = None,
        password: str | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        max_backoff: float = 30.0,
        diag_log: Path | None = None,
    ) -> None:
        self._registry = registry
        self._projector = MqttStateProjector(registry)
        self._host = host
        self._port = port
        self._device_id = device_id
        self._username = username
        self._password = password
        self._clock = clock
        self._max_backoff = max_backoff
        self._diag_log = diag_log
        self._task: asyncio.Task[None] | None = None
        self.connected = asyncio.Event()

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run())

    async def close(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _run(self) -> None:
        delay = 1.0
        while True:
            try:
                async with aiomqtt.Client(
                    self._host, self._port, username=self._username, password=self._password
                ) as client:
                    prefix = f"siro/devices/{self._device_id}/"
                    topics = [
                        (prefix + "state", 1),
                        (prefix + "availability", 1),
                        (prefix + "telemetry", 0),
                    ]
                    if self._diag_log is not None:
                        topics.append((prefix + "diag", 0))
                    await client.subscribe(topics)
                    self.connected.set()
                    delay = 1.0
                    async for message in client.messages:
                        await self._handle(
                            str(message.topic),
                            bytes(message.payload),
                            retained=message.retain,
                        )
            except asyncio.CancelledError:
                raise
            except Exception as error:
                _LOGGER.warning("ESP32 MQTT subscriber disconnected: %s", type(error).__name__)
            self.connected.clear()
            await asyncio.sleep(delay)
            delay = min(delay * 2, self._max_backoff)

    async def _handle(self, topic: str, payload: bytes, *, retained: bool = False) -> None:
        kind = topic.rsplit("/", 1)[-1]
        now = self._clock()
        try:
            if kind == "state":
                if retained:  # Replayed state may be stale; the node republishes every 10 s.
                    return
                from siro.eventlog import emit

                parsed_state = _parse_mqtt_object(payload)
                properties = parsed_state.get("properties")
                emit(
                    "sensor.mqtt.state.v1",
                    "devices.mqtt",
                    {
                        "device_id": self._device_id,
                        "bytes": len(payload),
                        "properties": properties if isinstance(properties, dict) else {},
                    },
                )
                await self._projector.handle_state(self._device_id, payload)
            elif kind == "telemetry":
                await self._handle_telemetry(payload, now=now)
            elif kind == "diag":
                self._record_diag(payload)
            elif kind == "availability":
                text = payload.decode("utf-8", "replace")
                if text == "online":
                    availability = DeviceAvailability.ONLINE
                elif text == "offline":
                    availability = DeviceAvailability.OFFLINE
                else:
                    return
                await self._registry.set_availability(
                    self._device_id, availability, observed_at=now
                )
        except (ValueError, KeyError, json.JSONDecodeError) as error:
            _LOGGER.warning("ESP32 MQTT message rejected: %s", type(error).__name__)

    async def _handle_telemetry(self, payload: bytes, *, now: datetime) -> None:
        parsed = parse_esp32_telemetry(payload)
        from siro.eventlog import emit

        emit(
            "sensor.esp32.telemetry.v1",
            "devices.mqtt",
            {"device_id": self._device_id, **parsed},
        )
        mapping = {
            "lux": "illuminance",
            "range_cm": "range_cm",
            "csi_energy": "csi_energy",
            "csi_variance": "csi_variance",
            "radar_present": "radar_present",
            "radar_x": "radar_x",
            "radar_y": "radar_y",
            "radar_speed": "radar_speed",
            "motion": "motion",
        }
        for src, dest in mapping.items():
            if src not in parsed:
                continue
            try:
                await self._registry.record_property(
                    self._device_id, dest, parsed[src], observed_at=now
                )
            except (KeyError, ValueError):
                continue

    def _record_diag(self, payload: bytes) -> None:
        """Append one node diagnostics line (numbers/strings only) to a size-capped JSONL file."""

        if self._diag_log is None or len(payload) > 2048:
            return
        parsed = json.loads(payload)
        if not isinstance(parsed, dict):
            raise ValueError("invalid diagnostics payload")
        line: dict[str, object] = {"ts": self._clock().isoformat()}
        line.update(
            {
                str(key): value
                for key, value in parsed.items()
                if isinstance(value, (int, float, str))
            }
        )
        path = self._diag_log
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and path.stat().st_size > _DIAG_LOG_LIMIT:
            path.replace(path.with_suffix(".jsonl.1"))  # Keep exactly one previous file.
        with path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(line, ensure_ascii=False, separators=(",", ":")) + "\n")


def _parse_mqtt_object(payload: bytes) -> dict[str, Any]:
    if not payload or len(payload) > _TELEMETRY_MAX_BYTES:
        raise ValueError("MQTT payload size is invalid")
    parsed = json.loads(payload)
    if not isinstance(parsed, dict):
        raise ValueError("MQTT payload must be an object")
    return parsed


def _finite_number(value: object, *, lo: float, hi: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("expected a finite number")
    measured = float(value)
    if measured != measured or measured in (float("inf"), float("-inf")):
        raise ValueError("expected a finite number")
    if not lo <= measured <= hi:
        raise ValueError("number out of range")
    return measured


def parse_esp32_telemetry(payload: bytes) -> dict[str, Any]:
    """Validate a compact ESP32 telemetry object for the event log and World State."""

    parsed = _parse_mqtt_object(payload)
    out: dict[str, Any] = {}
    if "lux" in parsed:
        out["lux"] = _finite_number(parsed["lux"], lo=0.0, hi=65535 / 1.2)
    if "range_cm" in parsed:
        out["range_cm"] = _finite_number(parsed["range_cm"], lo=0.0, hi=800.0)
    if "distance_cm" in parsed:
        out["distance_cm"] = _finite_number(parsed["distance_cm"], lo=0.0, hi=800.0)
        out["range_cm"] = out["distance_cm"]
    if "motion" in parsed:
        if type(parsed["motion"]) is not bool:
            raise ValueError("motion must be boolean")
        out["motion"] = parsed["motion"]
    if "csi_motion" in parsed:
        if type(parsed["csi_motion"]) is not bool:
            raise ValueError("csi_motion must be boolean")
        out["csi_motion"] = parsed["csi_motion"]
        out["motion"] = parsed["csi_motion"]
    if "csi_score" in parsed:
        out["csi_score"] = _finite_number(parsed["csi_score"], lo=0.0, hi=1_000_000.0)
        out["csi_energy"] = out["csi_score"]
    if "csi_ready" in parsed:
        if type(parsed["csi_ready"]) is not bool:
            raise ValueError("csi_ready must be boolean")
        out["csi_ready"] = parsed["csi_ready"]
    if "rssi" in parsed:
        out["rssi"] = _finite_number(parsed["rssi"], lo=-120.0, hi=0.0)
    if "temp_c" in parsed:
        out["temp_c"] = _finite_number(parsed["temp_c"], lo=-40.0, hi=85.0)
    if "humidity" in parsed:
        out["humidity"] = _finite_number(parsed["humidity"], lo=0.0, hi=100.0)
    if "src" in parsed:
        if parsed["src"] != "esp32":
            raise ValueError("unknown telemetry source")
        out["src"] = "esp32"
    if "fw" in parsed:
        fw = parsed["fw"]
        if not isinstance(fw, str) or not fw or len(fw) > 32:
            raise ValueError("invalid firmware version")
        out["fw"] = fw
    csi = parsed.get("csi")
    if isinstance(csi, dict):
        if "motion_energy" in csi:
            out["csi_energy"] = _finite_number(csi["motion_energy"], lo=0.0, hi=1_000_000.0)
        if "amp_var" in csi:
            out["csi_variance"] = _finite_number(csi["amp_var"], lo=0.0, hi=1_000_000.0)
        if "amp_mean" in csi:
            out["csi_amp_mean"] = _finite_number(csi["amp_mean"], lo=0.0, hi=1_000_000.0)
        bins = csi.get("bins")
        if isinstance(bins, list):
            out["csi_bins"] = [_finite_number(item, lo=0.0, hi=1_000_000.0) for item in bins[:16]]
    radar = parsed.get("radar")
    if isinstance(radar, list) and radar:
        first = radar[0] if isinstance(radar[0], dict) else {}
        present = bool(first.get("present"))
        out["radar_present"] = present
        if present:
            out["radar_x"] = _finite_number(first.get("x_cm", 0.0), lo=-1000.0, hi=1000.0)
            out["radar_y"] = _finite_number(first.get("y_cm", 0.0), lo=-1000.0, hi=1000.0)
            out["radar_speed"] = _finite_number(first.get("speed_cms", 0.0), lo=-1000.0, hi=1000.0)
        out["radar"] = radar[:3]
    if not out:
        raise ValueError("telemetry payload has no usable fields")
    return out


__all__ = [
    "Esp32MqttSubscriber",
    "ensure_mqtt_sensor",
    "mqtt_sensor_descriptor",
    "mqtt_sensor_state_snapshot",
    "parse_esp32_telemetry",
]
