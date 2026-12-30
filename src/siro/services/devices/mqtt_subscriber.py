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
        },
        actions={},
        availability_ttl_ms=_TTL_MS,
        privacy=Privacy.LOCAL_ONLY,
    )


_STATE_PROPERTIES = ("illuminance", "motion", "button_down", "button_press_count")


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
                    topics = [(prefix + "state", 1), (prefix + "availability", 1)]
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

                emit(
                    "sensor.mqtt.state.v1",
                    "devices.mqtt",
                    {"device_id": self._device_id, "bytes": len(payload)},
                )
                await self._projector.handle_state(self._device_id, payload)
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
        except (ValueError, KeyError) as error:
            _LOGGER.warning("ESP32 MQTT message rejected: %s", type(error).__name__)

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


__all__ = [
    "Esp32MqttSubscriber",
    "ensure_mqtt_sensor",
    "mqtt_sensor_descriptor",
    "mqtt_sensor_state_snapshot",
]
