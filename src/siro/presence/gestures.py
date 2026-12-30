# ruff: noqa: RUF001
"""0-AI local webcam hand-gesture controller (MediaPipe Tasks `GestureRecognizer`).

Two focused, low-false-trigger local actions (no LLM, no disk writes, RAM-only frames):
- `Open_Palm` (✋ held >= 0.6s) -> `toggle_mute` (pause/resume SIRO speech + mute toggle)
- `Thumb_Up`  (👍 held >= 0.6s) -> `focus_home`  (switch Sway focus back to SIRO OS)

Disabled by default (`enabled=False`). When turned OFF, the webcam is immediately
released and the camera LED turns off.
"""

from __future__ import annotations

import logging
import os
import subprocess
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from siro.presence.detector import detect_video_devices

log = logging.getLogger(__name__)

DEFAULT_GESTURE_MODEL_PATHS: tuple[Path, ...] = (
    Path("/home/siro/siro/models/mediapipe/gesture_recognizer.task"),
    Path.home() / "siro" / "models" / "mediapipe" / "gesture_recognizer.task",
    Path("models/mediapipe/gesture_recognizer.task"),
)

# Canonical gesture -> (action_id, human_label)
GESTURE_ACTIONS: dict[str, tuple[str, str]] = {
    "Open_Palm": ("toggle_mute", "✋ 已暫停／切換語音"),
    "Thumb_Up": ("focus_home", "👍 已切回 SIRO 主畫面"),
}


@dataclass(frozen=True)
class GestureTrigger:
    gesture: str
    action: str
    label: str
    confidence: float
    timestamp: float

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True)
class GestureStatus:
    enabled: bool
    running: bool
    model_ready: bool
    camera_available: bool
    last_gesture: str = ""
    last_action: str = ""
    last_label: str = ""
    last_triggered_at: float | None = None
    error: str = ""

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


class GestureStateMachine:
    """Anti-false-trigger hold + cooldown state machine (pure logic, 100% testable)."""

    def __init__(
        self,
        *,
        action_map: Mapping[str, tuple[str, str]] | None = None,
        min_confidence: float = 0.65,
        hold_seconds: float = 0.6,
        cooldown_seconds: float = 1.8,
    ) -> None:
        self.action_map = dict(action_map if action_map is not None else GESTURE_ACTIONS)
        self.min_confidence = min_confidence
        self.hold_seconds = hold_seconds
        self.cooldown_seconds = cooldown_seconds
        self._candidate: str | None = None
        self._candidate_since: float = 0.0
        self._cooldown_until: float = 0.0
        self._fired_for_hold: bool = False

    def reset(self) -> None:
        self._candidate = None
        self._candidate_since = 0.0
        self._fired_for_hold = False

    def update(self, gesture: str | None, confidence: float, now: float) -> GestureTrigger | None:
        """Feed one sampled frame's top gesture; returns `GestureTrigger` only when held stably."""
        if not gesture or gesture not in self.action_map or confidence < self.min_confidence:
            self.reset()
            return None

        if gesture != self._candidate:
            self._candidate = gesture
            self._candidate_since = now
            self._fired_for_hold = False
            return None

        if self._fired_for_hold or now < self._cooldown_until:
            return None

        if (now - self._candidate_since) >= self.hold_seconds:
            self._fired_for_hold = True
            self._cooldown_until = now + self.cooldown_seconds
            action, label = self.action_map[gesture]
            return GestureTrigger(
                gesture=gesture,
                action=action,
                label=label,
                confidence=round(confidence, 3),
                timestamp=now,
            )
        return None


def find_gesture_model(explicit: Path | None = None) -> Path | None:
    env_path = os.environ.get("SIRO_GESTURE_MODEL", "").strip()
    candidates = [
        explicit,
        Path(env_path) if env_path else None,
        *DEFAULT_GESTURE_MODEL_PATHS,
    ]
    for path in candidates:
        if path is not None and path.is_file():
            return path
    return None


def execute_local_gesture_action(action: str) -> tuple[bool, str]:
    """Execute one 0-AI local OS action directly (no LLM)."""
    if action == "focus_home":
        from siro.brain.os_control import execute_os_command

        res = execute_os_command("focus_home", "")
        return bool(res.get("ok")), str(res.get("detail") or res.get("error") or "focus_home")
    if action == "toggle_mute":
        try:
            proc = subprocess.run(
                ["wpctl", "set-mute", "@DEFAULT_AUDIO_SINK@", "toggle"],
                capture_output=True,
                text=True,
                timeout=3.0,
                check=False,
            )
            return proc.returncode == 0, "toggled audio mute"
        except (OSError, subprocess.SubprocessError) as exc:
            return False, str(exc)
    return False, f"unknown gesture action: {action}"


class GestureController:
    """On-demand background webcam gesture recognizer (OFF by default; releases camera on stop)."""

    def __init__(
        self,
        *,
        device: str = "auto",
        model_path: Path | None = None,
        fps: float = 8.0,
        hold_seconds: float = 0.6,
        cooldown_seconds: float = 1.8,
        on_trigger: Callable[[GestureTrigger], None] | None = None,
        action_executor: Callable[[str], tuple[bool, str]] = execute_local_gesture_action,
        devices_fn: Callable[[], list[str]] = detect_video_devices,
    ) -> None:
        self._device = device
        self._explicit_model = model_path
        self._fps = max(2.0, min(15.0, fps))
        self._machine = GestureStateMachine(
            hold_seconds=hold_seconds,
            cooldown_seconds=cooldown_seconds,
        )
        self._on_trigger = on_trigger
        self._action_executor = action_executor
        self._devices_fn = devices_fn
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._enabled = False
        self._last_gesture = ""
        self._last_action = ""
        self._last_label = ""
        self._last_triggered_at: float | None = None
        self._error = ""

    def set_on_trigger(self, callback: Callable[[GestureTrigger], None] | None) -> None:
        self._on_trigger = callback

    def status(self) -> GestureStatus:
        devices = self._devices_fn()
        model = find_gesture_model(self._explicit_model)
        with self._lock:
            running = self._thread is not None and self._thread.is_alive()
            return GestureStatus(
                enabled=self._enabled,
                running=running,
                model_ready=model is not None,
                camera_available=bool(devices),
                last_gesture=self._last_gesture,
                last_action=self._last_action,
                last_label=self._last_label,
                last_triggered_at=self._last_triggered_at,
                error=self._error,
            )

    def start(self) -> GestureStatus:
        """Enable local gesture control and start webcam sampling thread."""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                self._enabled = True
                return self._locked_status()
            model = find_gesture_model(self._explicit_model)
            devices = self._devices_fn()
            if not devices:
                self._enabled = False
                self._error = "未偵測到 /dev/video* 攝影機"
                return self._locked_status()
            if model is None:
                self._enabled = False
                self._error = (
                    "缺少 gesture_recognizer.task 模型"
                    "（請執行 setup-phase5-camera.sh --install-deps）"
                )
                return self._locked_status()

            self._error = ""
            self._enabled = True
            self._stop_event.clear()
            self._machine.reset()
            self._thread = threading.Thread(
                target=self._run_loop,
                args=(devices[0], model),
                name="siro-gesture-loop",
                daemon=True,
            )
            self._thread.start()
            return self._locked_status()

    def stop(self) -> GestureStatus:
        """Disable gesture control and immediately release the webcam."""
        with self._lock:
            self._enabled = False
            self._stop_event.set()
            thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=3.0)
        with self._lock:
            self._thread = None
            return self._locked_status()

    def _locked_status(self) -> GestureStatus:
        devices = self._devices_fn()
        model = find_gesture_model(self._explicit_model)
        running = self._thread is not None and self._thread.is_alive()
        return GestureStatus(
            enabled=self._enabled,
            running=running,
            model_ready=model is not None,
            camera_available=bool(devices),
            last_gesture=self._last_gesture,
            last_action=self._last_action,
            last_label=self._last_label,
            last_triggered_at=self._last_triggered_at,
            error=self._error,
        )

    def _dispatch_trigger(self, trigger: GestureTrigger) -> None:
        with self._lock:
            self._last_gesture = trigger.gesture
            self._last_action = trigger.action
            self._last_label = trigger.label
            self._last_triggered_at = trigger.timestamp
        try:
            self._action_executor(trigger.action)
        except Exception:
            log.warning("gesture local action failed: %s", trigger.action, exc_info=True)
        if self._on_trigger is not None:
            try:
                self._on_trigger(trigger)
            except Exception:
                log.debug("gesture on_trigger callback failed", exc_info=True)

    def _run_loop(self, device_path: str, model_path: Path) -> None:
        try:
            import cv2  # type: ignore[import-not-found]
            import mediapipe as mp  # type: ignore[import-not-found]
            from mediapipe.tasks import python as mp_python  # type: ignore[import-not-found]
            from mediapipe.tasks.python import vision  # type: ignore[import-not-found]
        except ImportError as exc:
            with self._lock:
                self._enabled = False
                self._error = f"缺少相依套件（{exc}），請執行 setup-phase5-camera.sh --install-deps"
            return

        dev_name = Path(device_path).name
        dev_idx: int | str = (
            int(dev_name[5:])
            if dev_name.startswith("video") and dev_name[5:].isdigit()
            else device_path
        )
        from siro.presence.detector import latest_shared_bgr_frame

        cap: Any = None
        if latest_shared_bgr_frame() is None:
            cap = cv2.VideoCapture(dev_idx)
            if not cap.isOpened():
                cap.release()
                with self._lock:
                    self._enabled = False
                    self._error = f"無法開啟攝影機 {device_path}"
                return
            cap.set(cv2.CAP_PROP_FRAME_WIDTH, 320)
            cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 240)

        options = vision.GestureRecognizerOptions(
            base_options=mp_python.BaseOptions(model_asset_path=str(model_path)),
            num_hands=1,
            min_hand_detection_confidence=0.6,
            min_tracking_confidence=0.5,
        )
        interval = 1.0 / self._fps
        try:
            with vision.GestureRecognizer.create_from_options(options) as recognizer:
                while not self._stop_event.is_set():
                    t0 = time.monotonic()
                    shared = latest_shared_bgr_frame()
                    if shared is not None:
                        ok, frame = True, shared
                    elif cap is not None:
                        ok, frame = cap.read()
                    else:
                        ok, frame = False, None
                    if ok and frame is not None:
                        rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
                        mp_image = mp.Image(image_format=mp.ImageFormat.SRGB, data=rgb)
                        result = recognizer.recognize(mp_image)
                        top_name: str | None = None
                        top_score = 0.0
                        if result.gestures and result.gestures[0]:
                            cat = result.gestures[0][0]
                            top_name = str(cat.category_name)
                            top_score = float(cat.score)
                        trigger = self._machine.update(top_name, top_score, time.time())
                        if trigger is not None:
                            self._dispatch_trigger(trigger)
                    sleep_s = interval - (time.monotonic() - t0)
                    if sleep_s > 0:
                        self._stop_event.wait(sleep_s)
        except Exception as exc:
            log.warning("gesture recognizer loop stopped: %s", exc, exc_info=True)
            with self._lock:
                self._enabled = False
                self._error = str(exc)[:200]
        finally:
            if cap is not None:
                cap.release()
            from siro.eventlog import emit

            emit(
                "gesture.status.v1",
                "presence.gestures",
                {"enabled": self._enabled, "error": self._error},
            )
