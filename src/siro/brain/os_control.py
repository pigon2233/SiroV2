# ruff: noqa: RUF001
"""Loopback OS control & questions.md endpoints for SIRO OS (pure Rust shell + Sway IPC)."""

from __future__ import annotations

import asyncio
import glob
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import threading
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

log = logging.getLogger("siro.brain.os_control")

_HEADING_RE = re.compile(r"^##\s+(.+)$", re.MULTILINE)
_TITLE_ANSWERED = ("（已答）", "(已答)", "[已答]")
_BODY_ANSWERED = ("**庫洛米回覆", "**庫洛米略過")
_QUESTIONS_LOCK = threading.Lock()

# Whitelisted app launchers (prevents arbitrary shell command execution via /v1/brain/os/command)
_ALLOWED_LAUNCHERS: dict[str, str] = {
    "terminal": "x-terminal-emulator",
    "x-terminal-emulator": "x-terminal-emulator",
    "browser": "google-chrome --ozone-platform=wayland --enable-wayland-ime",
    "chrome": "google-chrome --ozone-platform=wayland --enable-wayland-ime",
    "google-chrome": "google-chrome --ozone-platform=wayland --enable-wayland-ime",
    "files": "nautilus",
    "code": "code",
}
_SAFE_SWAY_CMD_RE = re.compile(
    r"^(workspace\s+(number\s+[1-9]|back_and_forth)|layout\s+(splith|splitv|tabbed|stacking)|fullscreen\s+toggle|focus\s+(left|right|up|down))$",
)


def _questions_path() -> Path:
    explicit = os.environ.get("SIRO_QUESTIONS_FILE", "").strip()
    if explicit:
        return Path(explicit)
    brain_dir = os.environ.get("SIRO_BRAIN_DIR", "").strip()
    if brain_dir:
        return Path(brain_dir) / "questions.md"
    return Path.home() / "siro" / "brain" / "questions.md"


def _question_id(title: str) -> str:
    return hashlib.sha256(title.strip().encode("utf-8")).hexdigest()[:12]


@dataclass(frozen=True, slots=True)
class QuestionItem:
    id: str
    title: str
    body: str
    answered: bool


def parse_questions(text: str) -> list[QuestionItem]:
    matches = list(_HEADING_RE.finditer(text))
    items: list[QuestionItem] = []
    for idx, match in enumerate(matches):
        title = match.group(1).strip()
        start = match.end()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(text)
        body = text[start:end].strip()
        answered = any(m in title for m in _TITLE_ANSWERED) or any(
            m in body for m in _BODY_ANSWERED
        )
        items.append(QuestionItem(_question_id(title), title, body, answered))
    return items


def write_question_answer(
    path: Path,
    question_id: str,
    *,
    action: str,
    text: str,
    now: datetime | None = None,
) -> QuestionItem:
    with _QUESTIONS_LOCK:
        if not path.exists():
            raise FileNotFoundError(f"questions file not found: {path}")
        raw = path.read_text(encoding="utf-8")
        matches = list(_HEADING_RE.finditer(raw))
        now_dt = now or datetime.now().astimezone()
        ts = now_dt.strftime("%Y-%m-%d %H:%M")

        for idx, match in enumerate(matches):
            title = match.group(1).strip()
            if _question_id(title) != question_id:
                continue
            start = match.end()
            end = matches[idx + 1].start() if idx + 1 < len(matches) else len(raw)
            body = raw[start:end].rstrip()
            if action == "skip":
                note = f"\n\n**庫洛米略過（{ts}）**\n"
                new_title = title if "已答" in title else f"{title}（已答）"
            else:
                cleaned = text.strip()
                if not cleaned:
                    raise ValueError("answer text cannot be empty")
                note = f"\n\n**庫洛米回覆（{ts}）：** {cleaned}\n"
                new_title = title if "已答" in title else f"{title}（已答）"

            updated = (
                raw[: match.start()]
                + f"## {new_title}"
                + raw[match.end() : start]
                + body
                + note
                + ("\n" if end < len(raw) else "")
                + raw[end:]
            )

            # Timestamped backup (keep latest 5) + atomic write + touch
            stamp = now_dt.strftime("%Y%m%d-%H%M%S")
            backup = path.with_name(f"{path.name}.{stamp}.bak")
            shutil.copy2(path, backup)
            old_backups = sorted(path.parent.glob(f"{path.name}.*.bak"))
            for stale in old_backups[:-5]:
                stale.unlink(missing_ok=True)
            tmp = path.with_suffix(".md.tmp")
            tmp.write_text(updated, encoding="utf-8")
            os.replace(tmp, path)
            os.utime(path, None)
            return QuestionItem(question_id, new_title, f"{body}{note}".strip(), True)

        raise KeyError(f"question not found: {question_id}")


# ---- Sway IPC helpers ---------------------------------------------------------------


def _find_swaysock() -> str | None:
    sock = os.environ.get("SWAYSOCK", "").strip()
    if sock and Path(sock).exists():
        return sock
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    candidates = sorted(glob.glob(f"{runtime_dir}/sway-ipc.*.sock"))
    return candidates[-1] if candidates else None


def _run_swaymsg(*args: str) -> tuple[bool, str]:
    sock = _find_swaysock()
    if not sock:
        return False, "sway socket not found"
    env = {**os.environ, "SWAYSOCK": sock}
    try:
        proc = subprocess.run(
            ["swaymsg", *args],
            env=env,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, str(exc)
    if proc.returncode != 0:
        return False, (proc.stderr or proc.stdout).strip()
    return True, proc.stdout


def list_sway_windows() -> list[dict[str, object]]:
    ok, raw = _run_swaymsg("-t", "get_tree")
    if not ok:
        return []
    try:
        tree = json.loads(raw)
    except ValueError:
        return []

    windows: list[dict[str, object]] = []

    def walk(node: dict[str, Any], workspace: str) -> None:
        node_type = node.get("type")
        current_ws = str(node.get("name") or workspace) if node_type == "workspace" else workspace
        if node_type in {"con", "floating_con"} and (node.get("pid") or node.get("app_id")):
            app_id = str(node.get("app_id") or "")
            name = str(node.get("name") or app_id or "window")
            windows.append(
                {
                    "id": int(node.get("id", 0)),
                    "name": name,
                    "app_id": app_id,
                    "workspace": current_ws,
                    "focused": bool(node.get("focused", False)),
                }
            )
        for child in node.get("nodes", ()) or ():
            if isinstance(child, dict):
                walk(child, current_ws)
        for child in node.get("floating_nodes", ()) or ():
            if isinstance(child, dict):
                walk(child, current_ws)

    if isinstance(tree, dict):
        walk(tree, "1")
    return windows


def execute_os_command(action: str, target: str = "") -> dict[str, object]:
    if action == "focus_home":
        ok, out = _run_swaymsg("workspace number 1")
        return {"ok": ok, "detail": out}
    if action == "focus_window":
        if not target.isdigit():
            return {"ok": False, "detail": "target must be numeric con_id"}
        ok, out = _run_swaymsg(f"[con_id={target}] focus")
        return {"ok": ok, "detail": out}
    if action == "close_window":
        if not target.isdigit():
            return {"ok": False, "detail": "target must be numeric con_id"}
        ok, out = _run_swaymsg(f"[con_id={target}] kill")
        return {"ok": ok, "detail": out}
    if action == "launch":
        key = target.strip().lower().split()[0] if target.strip() else ""
        cmd = _ALLOWED_LAUNCHERS.get(key)
        if cmd is None:
            log.warning("siro-os audit: rejected non-whitelisted launch target=%r", target)
            return {"ok": False, "detail": f"launch target not in whitelist: {key}"}
        log.info("siro-os audit: launch key=%s", key)
        ok, out = _run_swaymsg("exec", "--", cmd)
        return {"ok": ok, "detail": out}
    if action == "split_side_by_side":
        ok, out = _run_swaymsg("layout splith")
        return {"ok": ok, "detail": out}
    if action == "sway_cmd":
        cmd = target.strip()
        if not _SAFE_SWAY_CMD_RE.fullmatch(cmd):
            log.warning("siro-os audit: rejected unsafe sway_cmd=%r", cmd)
            return {"ok": False, "detail": "sway_cmd restricted to safe layout/workspace commands"}
        ok, out = _run_swaymsg(cmd)
        return {"ok": ok, "detail": out}
    return {"ok": False, "detail": f"unknown action: {action}"}


def read_os_system_status() -> dict[str, object]:
    """Reads live host vitals for SIRO OS: CPU temp, power profile, volume/mute."""
    temp_c: float | None = None
    for zone in sorted(glob.glob("/sys/class/thermal/thermal_zone*/temp")):
        try:
            raw = Path(zone).read_text(encoding="utf-8").strip()
            val = int(raw) / 1000.0
            if 10.0 < val < 120.0:
                temp_c = round(val, 1) if temp_c is None else max(temp_c, round(val, 1))
        except (OSError, ValueError):
            continue

    power_profile = "unknown"
    try:
        proc = subprocess.run(
            ["powerprofilesctl", "get"],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            power_profile = proc.stdout.strip()
    except OSError:
        pass

    volume_pct: int | None = None
    muted = False
    try:
        proc = subprocess.run(
            ["wpctl", "get-volume", "@DEFAULT_AUDIO_SINK@"],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
        if proc.returncode == 0:
            out = proc.stdout.strip()
            muted = "[MUTED]" in out
            m = re.search(r"Volume:\s*([0-9.]+)", out)
            if m:
                volume_pct = round(float(m.group(1)) * 100)
    except OSError:
        pass

    return {
        "temp_c": temp_c,
        "power_profile": power_profile,
        "volume_pct": volume_pct,
        "muted": muted,
    }


def apply_os_system_action(action: str, value: str = "") -> dict[str, object]:
    """Lets SIRO control host volume, mute, and power/cooling profile."""
    try:
        if action == "set_volume":
            pct = max(0, min(150, int(float(value))))
            proc = subprocess.run(
                ["wpctl", "set-volume", "@DEFAULT_AUDIO_SINK@", f"{pct}%"],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            return {"ok": proc.returncode == 0, "volume_pct": pct, "detail": proc.stderr.strip()}
        if action == "toggle_mute":
            proc = subprocess.run(
                ["wpctl", "set-mute", "@DEFAULT_AUDIO_SINK@", "toggle"],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            return {"ok": proc.returncode == 0, "detail": proc.stderr.strip()}
        if action == "power_profile":
            if value not in {"power-saver", "balanced", "performance"}:
                return {"ok": False, "detail": "profile must be power-saver|balanced|performance"}
            proc = subprocess.run(
                ["powerprofilesctl", "set", value],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            return {
                "ok": proc.returncode == 0,
                "power_profile": value,
                "detail": proc.stderr.strip(),
            }
    except (OSError, ValueError) as exc:
        return {"ok": False, "detail": str(exc)}
    return {"ok": False, "detail": f"unknown system action: {action}"}


class _AvatarStateStore:
    """Tracks SIRO's current VRM pose/caption; falls back to brain/state/now.json if fresh."""

    def __init__(self) -> None:
        self._override: dict[str, object] | None = None

    def set(
        self, *, pose: str, caption: str = "", expression: str = "neutral"
    ) -> dict[str, object]:
        self._override = {
            "pose": pose,
            "caption": caption,
            "expression": expression,
            "updated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        }
        return dict(self._override)

    def current(self) -> dict[str, object]:
        if self._override is not None:
            return dict(self._override)
        xdg_state = os.environ.get("XDG_STATE_HOME", "").strip()
        state_base = Path(xdg_state) if xdg_state else Path.home() / ".local" / "state"
        writable_signal = state_base / "siro-os" / "siro-state.json"
        now_file = Path.home() / "siro" / "brain" / "state" / "now.json"
        for candidate in (writable_signal, now_file):
            if candidate.is_file():
                try:
                    data = json.loads(candidate.read_text(encoding="utf-8"))
                    pose = str(data.get("action") or data.get("pose") or "idle")
                    caption = str(data.get("action_why") or data.get("reason") or "")
                    updated = str(data.get("at") or "")
                    return {
                        "pose": pose,
                        "caption": caption,
                        "expression": "neutral",
                        "updated_at": updated,
                    }
                except (OSError, ValueError):
                    continue
        return {"pose": "idle", "caption": "", "expression": "neutral", "updated_at": ""}


AVATAR_STATE = _AvatarStateStore()


# ---- Projection cards (SIRO -> Rust shell HUD) --------------------------------------


class _ProjectionStore:
    def __init__(self) -> None:
        self._cards: list[dict[str, object]] = []

    def list(self) -> list[dict[str, object]]:
        return list(self._cards[-12:])

    def push(
        self,
        *,
        title: str,
        body: str,
        kind: str = "info",
        image_path: str | None = None,
    ) -> dict[str, object]:
        card: dict[str, object] = {
            "id": uuid4().hex[:10],
            "title": title,
            "body": body,
            "kind": kind,
            "image_path": image_path,
            "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        }
        self._cards.append(card)
        self._cards = self._cards[-24:]
        return card

    def dismiss(self, card_id: str) -> bool:
        before = len(self._cards)
        self._cards = [c for c in self._cards if c.get("id") != card_id]
        return len(self._cards) < before


PROJECTIONS = _ProjectionStore()


class AnswerBody(BaseModel):
    text: str = Field(default="", max_length=2000)
    action: str = Field(default="answer", pattern="^(answer|skip)$")


class OsCommandBody(BaseModel):
    action: str = Field(min_length=2, max_length=64)
    target: str = Field(default="", max_length=512)


class ProjectionBody(BaseModel):
    title: str = Field(min_length=1, max_length=120)
    body: str = Field(default="", max_length=4000)
    kind: str = Field(default="info", max_length=32)
    image_path: str | None = Field(default=None, max_length=512)


class SystemActionBody(BaseModel):
    action: str = Field(min_length=2, max_length=64)
    value: str = Field(default="", max_length=64)


class AvatarBody(BaseModel):
    pose: str = Field(default="idle", max_length=32)
    caption: str = Field(default="", max_length=200)
    expression: str = Field(default="neutral", max_length=32)


def register_os_routes(router: APIRouter) -> None:
    def local(request: Request) -> None:
        if request.client is None or request.client.host not in {"127.0.0.1", "testclient"}:
            raise HTTPException(status_code=403, detail="loopback only")
        host = (request.headers.get("host") or "").split(":")[0].lower()
        if host and host not in {"127.0.0.1", "localhost", "testserver"}:
            raise HTTPException(status_code=403, detail="invalid host header")

    @router.get("/questions")
    async def list_questions(request: Request) -> dict[str, object]:
        local(request)
        path = _questions_path()
        if not path.exists():
            return {"questions": [], "path": str(path)}
        raw = await asyncio.to_thread(path.read_text, "utf-8")
        items = parse_questions(raw)
        return {
            "path": str(path),
            "questions": [
                {
                    "id": item.id,
                    "title": item.title,
                    "body": item.body,
                    "answered": item.answered,
                }
                for item in items
            ],
        }

    @router.post("/questions/{question_id}/answer")
    async def answer_question(
        request: Request, question_id: str, body: AnswerBody
    ) -> dict[str, object]:
        local(request)
        path = _questions_path()
        try:
            updated = await asyncio.to_thread(
                write_question_answer,
                path,
                question_id,
                action=body.action,
                text=body.text,
            )
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"ok": True, "id": updated.id, "title": updated.title, "answered": updated.answered}

    @router.get("/os/windows")
    async def os_windows(request: Request) -> dict[str, object]:
        local(request)
        windows = await asyncio.to_thread(list_sway_windows)
        return {"windows": windows}

    @router.post("/os/command")
    async def os_command(request: Request, body: OsCommandBody) -> dict[str, object]:
        local(request)
        return await asyncio.to_thread(execute_os_command, body.action, body.target)

    @router.get("/os/projections")
    async def os_projections(request: Request) -> dict[str, object]:
        local(request)
        return {"cards": PROJECTIONS.list()}

    @router.post("/os/projections")
    async def push_projection(request: Request, body: ProjectionBody) -> dict[str, object]:
        local(request)
        card = PROJECTIONS.push(
            title=body.title,
            body=body.body,
            kind=body.kind,
            image_path=body.image_path,
        )
        return {"ok": True, "card": card}

    @router.delete("/os/projections/{card_id}")
    async def dismiss_projection(request: Request, card_id: str) -> dict[str, object]:
        local(request)
        return {"ok": PROJECTIONS.dismiss(card_id)}

    @router.get("/os/system")
    async def os_system_get(request: Request) -> dict[str, object]:
        local(request)
        return await asyncio.to_thread(read_os_system_status)

    @router.post("/os/system")
    async def os_system_post(request: Request, body: SystemActionBody) -> dict[str, object]:
        local(request)
        return await asyncio.to_thread(apply_os_system_action, body.action, body.value)

    @router.get("/os/avatar")
    async def os_avatar_get(request: Request) -> dict[str, object]:
        local(request)
        return await asyncio.to_thread(AVATAR_STATE.current)

    @router.post("/os/avatar")
    async def os_avatar_post(request: Request, body: AvatarBody) -> dict[str, object]:
        local(request)
        return AVATAR_STATE.set(pose=body.pose, caption=body.caption, expression=body.expression)
