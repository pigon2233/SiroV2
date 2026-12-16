"""SIRO Phase 5 camera face-presence detection for proactive speech gating."""

from __future__ import annotations

from siro.presence.detector import (
    CameraProbeResult,
    PresenceConfig,
    PresenceMonitor,
    PresenceSnapshot,
    detect_video_devices,
)

__all__ = [
    "CameraProbeResult",
    "PresenceConfig",
    "PresenceMonitor",
    "PresenceSnapshot",
    "detect_video_devices",
]
