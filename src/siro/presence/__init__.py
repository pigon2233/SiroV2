"""SIRO Phase 5 camera face-presence detection for proactive speech gating."""

from __future__ import annotations

from siro.presence.detector import (
    CameraProbeResult,
    PresenceConfig,
    PresenceMonitor,
    PresenceSnapshot,
    detect_video_devices,
)
from siro.presence.gestures import (
    GESTURE_ACTIONS,
    GestureController,
    GestureStateMachine,
    GestureStatus,
    GestureTrigger,
)

__all__ = [
    "GESTURE_ACTIONS",
    "CameraProbeResult",
    "GestureController",
    "GestureStateMachine",
    "GestureStatus",
    "GestureTrigger",
    "PresenceConfig",
    "PresenceMonitor",
    "PresenceSnapshot",
    "detect_video_devices",
]
