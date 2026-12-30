# ruff: noqa: RUF001
"""Camera-based face presence detection (Phase 5).

Privacy & reliability guarantees:
- Disabled by default unless `SIRO_CAMERA_PRESENCE=1`.
- Captures a single frame strictly in RAM and releases the camera immediately after each
  sample; images are NEVER written to disk or sent over the network.
- Prefers MediaPipe FaceDetection when installed, falls back to OpenCV Haar cascade, and
  returns `is_owner_present() -> None` when disabled or when no `/dev/video*` camera is
  attached so `owner_around()` seamlessly falls back to existing home/chat signals.
"""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

FLAG = "SIRO_CAMERA_PRESENCE"


@dataclass(frozen=True)
class PresenceConfig:
    enabled: bool = False
    device: str = "auto"
    absent_after_sec: float = 180.0
    sample_interval_sec: float = 15.0
    min_confidence: float = 0.5

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> PresenceConfig:
        values = os.environ if env is None else env
        enabled = values.get(FLAG, "0").strip() == "1"
        device = values.get("SIRO_CAMERA_DEVICE", "auto").strip() or "auto"
        try:
            absent = max(10.0, float(values.get("SIRO_PRESENCE_ABSENT_AFTER_SEC", "180")))
        except ValueError:
            absent = 180.0
        try:
            interval = max(2.0, float(values.get("SIRO_PRESENCE_SAMPLE_INTERVAL_SEC", "15")))
        except ValueError:
            interval = 15.0
        try:
            conf = min(0.99, max(0.1, float(values.get("SIRO_PRESENCE_MIN_CONFIDENCE", "0.5"))))
        except ValueError:
            conf = 0.5
        return cls(
            enabled=enabled,
            device=device,
            absent_after_sec=absent,
            sample_interval_sec=interval,
            min_confidence=conf,
        )


@dataclass(frozen=True)
class CameraProbeResult:
    camera_ok: bool
    face_count: int = 0
    confidence: float = 0.0
    backend: str = "none"
    detail: str = ""


@dataclass(frozen=True)
class PresenceSnapshot:
    enabled: bool
    camera_available: bool
    present: bool | None
    face_count: int = 0
    confidence: float = 0.0
    backend: str = "none"
    devices: list[str] = field(default_factory=list)
    last_seen_at: float | None = None
    absent_seconds: float | None = None
    detail: str = ""

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


def detect_video_devices(dev_root: Path = Path("/dev")) -> list[str]:
    """Return sorted `/dev/video*` capture device paths currently present on the host."""
    if not dev_root.is_dir():
        return []
    devices: list[str] = []
    for entry in sorted(dev_root.glob("video*")):
        if entry.name[5:].isdigit():
            devices.append(str(entry))
    return devices


def _resolve_device_index(device: str, available: list[str]) -> int | str | None:
    if device == "auto":
        if not available:
            return None
        chosen = available[0]
    else:
        chosen = device
        if not Path(chosen).exists():
            return None
    name = Path(chosen).name
    if name.startswith("video") and name[5:].isdigit():
        return int(name[5:])
    return chosen


def latest_shared_bgr_frame() -> Any | None:
    """Read the always-on eventd JPEG if present, so presence does not reopen V4L2."""
    try:
        from siro.eventlog.client import eventd_dir

        path = eventd_dir() / "frames" / "latest.jpg"
        if not path.is_file():
            return None
        import cv2  # type: ignore[import-not-found]

        frame = cv2.imread(str(path))
        return frame
    except Exception:
        return None


def probe_camera_face(
    device: str = "auto",
    *,
    min_confidence: float = 0.5,
    devices: list[str] | None = None,
) -> CameraProbeResult:
    """Capture a single frame in RAM and count faces with MediaPipe (or OpenCV fallback)."""
    found = detect_video_devices() if devices is None else devices
    target = _resolve_device_index(device, found)
    shared = latest_shared_bgr_frame()
    if target is None and shared is None:
        return CameraProbeResult(
            camera_ok=False, backend="none", detail="未偵測到 /dev/video* 攝影機"
        )

    try:
        import cv2
    except ImportError:
        return CameraProbeResult(
            camera_ok=False,
            backend="none",
            detail="尚未安裝 opencv-python-headless（請執行 setup-phase5-camera.sh）",
        )

    frame: Any = shared
    if frame is None:
        cap: Any = cv2.VideoCapture(target)
        if not cap.isOpened():
            cap.release()
            return CameraProbeResult(
                camera_ok=False,
                backend="opencv",
                detail=f"無法開啟攝影機 {target}（請確認 siro 已加入 video 群組）",
            )
        try:
            # Discard first frame (auto-exposure warm-up) and read one fresh frame in RAM
            cap.read()
            ok, frame = cap.read()
        finally:
            cap.release()
        if not ok or frame is None:
            return CameraProbeResult(
                camera_ok=False, backend="opencv", detail="無法從攝影機讀取畫面"
            )

    # Prefer MediaPipe Tasks FaceDetector (MediaPipe 1.4+) when model is present
    face_model_candidates = (
        Path("/home/siro/siro/models/mediapipe/blaze_face_short_range.tflite"),
        Path.home() / "siro" / "models" / "mediapipe" / "blaze_face_short_range.tflite",
        Path("models/mediapipe/blaze_face_short_range.tflite"),
    )
    face_model = next((p for p in face_model_candidates if p.is_file()), None)
    if face_model is not None:
        try:
            import mediapipe as mp  # type: ignore[import-not-found]
            from mediapipe.tasks import python as mp_python  # type: ignore[import-not-found]
            from mediapipe.tasks.python import vision  # type: ignore[import-not-found]

            rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
            mp_image = mp.Image(image_format=mp.ImageFormat.SRGB, data=rgb)
            opts = vision.FaceDetectorOptions(
                base_options=mp_python.BaseOptions(model_asset_path=str(face_model)),
                min_detection_confidence=min_confidence,
            )
            with vision.FaceDetector.create_from_options(opts) as detector:
                result = detector.detect(mp_image)
                detections = getattr(result, "detections", None) or []
                best_conf = 0.0
                for det in detections:
                    cats = getattr(det, "categories", None) or []
                    if cats:
                        best_conf = max(best_conf, float(getattr(cats[0], "score", 0.0)))
                return CameraProbeResult(
                    camera_ok=True,
                    face_count=len(detections),
                    confidence=round(best_conf, 3),
                    backend="mediapipe-tasks",
                    detail="ok",
                )
        except Exception:
            pass

    # Fallback: OpenCV Haar frontal face cascade
    try:
        cascade_path = Path(cv2.data.haarcascades) / "haarcascade_frontalface_default.xml"
        cascade = cv2.CascadeClassifier(str(cascade_path))
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        faces = cascade.detectMultiScale(gray, scaleFactor=1.15, minNeighbors=5, minSize=(48, 48))
        count = len(faces)
        return CameraProbeResult(
            camera_ok=True,
            face_count=count,
            confidence=0.8 if count > 0 else 0.0,
            backend="opencv-haar",
            detail="ok",
        )
    except Exception as exc:
        return CameraProbeResult(camera_ok=False, backend="opencv", detail=f"人臉偵測失敗：{exc}")


ProbeFn = Callable[[str, float, list[str]], CameraProbeResult]


class PresenceMonitor:
    """Thread-safe webcam presence monitor wired into Agenda's `owner_around()` gate."""

    def __init__(
        self,
        config: PresenceConfig | None = None,
        *,
        probe_fn: ProbeFn | None = None,
        devices_fn: Callable[[], list[str]] = detect_video_devices,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.config = config or PresenceConfig.from_env()
        self._probe_fn = probe_fn
        self._devices_fn = devices_fn
        self._clock = clock
        self._lock = threading.Lock()
        self._last_seen_at: float | None = None
        self._last_sample_at: float = 0.0
        self._snapshot = PresenceSnapshot(
            enabled=self.config.enabled,
            camera_available=False,
            present=None,
            detail="尚未偵測",
        )

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> PresenceMonitor:
        return cls(PresenceConfig.from_env(env))

    def snapshot(self) -> PresenceSnapshot:
        with self._lock:
            return self._snapshot

    def sample_once(self) -> PresenceSnapshot:
        """Run one on-demand probe (returns immediately when disabled or no camera)."""
        now = self._clock()
        devices = self._devices_fn()
        if not self.config.enabled:
            snap = PresenceSnapshot(
                enabled=False,
                camera_available=bool(devices),
                present=None,
                devices=devices,
                detail="鏡頭在場偵測未開啟（SIRO_CAMERA_PRESENCE=0）",
            )
            with self._lock:
                self._snapshot = snap
                self._last_sample_at = now
            return snap

        if self._probe_fn is not None:
            probe = self._probe_fn(self.config.device, self.config.min_confidence, devices)
        else:
            probe = probe_camera_face(
                self.config.device,
                min_confidence=self.config.min_confidence,
                devices=devices,
            )

        with self._lock:
            self._last_sample_at = now
            if not probe.camera_ok:
                self._snapshot = PresenceSnapshot(
                    enabled=True,
                    camera_available=False,
                    present=None,
                    backend=probe.backend,
                    devices=devices,
                    last_seen_at=self._last_seen_at,
                    detail=probe.detail,
                )
                return self._snapshot

            if probe.face_count > 0:
                self._last_seen_at = now
                present = True
                absent_sec = 0.0
            elif self._last_seen_at is None:
                present = False
                absent_sec = None
            else:
                absent_sec = max(0.0, now - self._last_seen_at)
                present = absent_sec < self.config.absent_after_sec

            self._snapshot = PresenceSnapshot(
                enabled=True,
                camera_available=True,
                present=present,
                face_count=probe.face_count,
                confidence=probe.confidence,
                backend=probe.backend,
                devices=devices,
                last_seen_at=self._last_seen_at,
                absent_seconds=round(absent_sec, 1) if absent_sec is not None else None,
                detail=probe.detail,
            )
            from siro.eventlog import emit

            emit(
                "presence.sample.v1",
                "presence.detector",
                {
                    "present": self._snapshot.present,
                    "face_count": self._snapshot.face_count,
                    "camera_available": self._snapshot.camera_available,
                    "backend": self._snapshot.backend,
                },
            )
            return self._snapshot

    def is_owner_present(self) -> bool | None:
        """Return True/False when camera presence is active; None to fall back to home signals."""
        if not self.config.enabled:
            return None
        now = self._clock()
        with self._lock:
            stale = (now - self._last_sample_at) >= self.config.sample_interval_sec
            cached = self._snapshot
        if stale or self._last_sample_at == 0.0:
            cached = self.sample_once()
        if not cached.camera_available:
            return None
        return cached.present
