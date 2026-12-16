"""Tests for Phase 5: native .claude/skills library, camera presence gating, shared API schema."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from siro.agenda.core import Agenda
from siro.brain.runner import BrainRunner
from siro.brain.service import BrainService, build_router
from siro.brain.skills import SkillLibrary, validate_skill_name
from siro.brain.tasks_db import TaskStore
from siro.brain.workspace import seed
from siro.presence.detector import (
    CameraProbeResult,
    PresenceConfig,
    PresenceMonitor,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


# ---- 1. Native `.claude/skills/<name>/SKILL.md` library ----


def test_skill_library_creates_native_skill_with_scripts_and_migrates_legacy(
    tmp_path: Path,
) -> None:
    brain_root = tmp_path / "brain"
    # Pre-seed a legacy skill under skills/
    legacy_dir = brain_root / "skills" / "log-check"
    legacy_dir.mkdir(parents=True)
    (legacy_dir / "SKILL.md").write_text("# 檢查系統日誌\n\n步驟 1: journalctl\n", encoding="utf-8")

    # workspace.seed() should automatically create `.claude/skills/` and mirror legacy skills
    seed(brain_root)
    lib = SkillLibrary(brain_root)
    skills = lib.list_skills()
    assert [s.name for s in skills] == ["log-check"]
    assert "檢查系統日誌" in skills[0].description

    # Save a new skill with an executable helper script
    saved = lib.save_skill(
        "deploy-check",
        "部署後快速檢查三項健康狀態",
        "## 步驟\n1. 執行 scripts/check.sh\n",
        scripts={"check.sh": "#!/usr/bin/env bash\necho ok\n"},
    )
    assert saved.name == "deploy-check"
    assert saved.scripts == ["check.sh"]
    script_file = brain_root / ".claude" / "skills" / "deploy-check" / "scripts" / "check.sh"
    assert script_file.is_file()
    assert os.access(script_file, os.X_OK)

    lib.record_use("deploy-check")
    reloaded = {s.name: s for s in lib.list_skills()}
    assert reloaded["deploy-check"].use_count == 1
    assert "deploy-check" in lib.prompt_hint()

    assert lib.delete_skill("deploy-check") is True
    assert lib.delete_skill("deploy-check") is False

    for bad in ("../evil", "Has Upper", "a/b", ""):
        with pytest.raises(ValueError):
            validate_skill_name(bad)


def test_skills_and_presence_http_endpoints(tmp_path: Path) -> None:
    brain_root = tmp_path / "brain"
    brain_root.mkdir()
    store = TaskStore(tmp_path / "tasks.db")
    runner = BrainRunner(brain_root, tmp_path, {}, binary=tmp_path / "missing")
    monitor = PresenceMonitor(
        PresenceConfig(enabled=True, absent_after_sec=120.0),
        probe_fn=lambda dev, conf, devs: CameraProbeResult(
            camera_ok=True, face_count=1, confidence=0.92, backend="mediapipe", detail="ok"
        ),
        devices_fn=lambda: ["/dev/video0"],
    )
    service = BrainService(runner, task_store=store, presence=monitor)

    app = FastAPI()
    app.include_router(build_router(service))
    client = TestClient(app)

    # Skills API
    post_res = client.post(
        "/v1/brain/skills",
        json={
            "name": "restart-check",
            "description": "重啟服務後確認健康",
            "body": "## 步驟\n執行 curl /health/ready",
        },
    )
    assert post_res.status_code == 200
    assert len(client.get("/v1/brain/skills").json()["skills"]) == 1
    assert client.delete("/v1/brain/skills/restart-check").status_code == 200
    assert client.get("/v1/brain/skills").json()["skills"] == []

    # Presence API
    check_res = client.post("/v1/brain/presence/check")
    assert check_res.status_code == 200
    data = check_res.json()
    assert data["camera_available"] is True
    assert data["present"] is True
    assert data["face_count"] == 1
    assert data["backend"] == "mediapipe"


# ---- 2. Camera presence detection & Agenda proactive speech gating ----


def test_presence_monitor_hysteresis_and_no_camera_fallback() -> None:
    now = [1000.0]
    faces = [1]

    monitor = PresenceMonitor(
        PresenceConfig(enabled=True, absent_after_sec=120.0, sample_interval_sec=10.0),
        probe_fn=lambda dev, conf, devs: CameraProbeResult(
            camera_ok=True,
            face_count=faces[0],
            confidence=0.9 if faces[0] else 0.0,
            backend="mediapipe",
            detail="ok",
        ),
        devices_fn=lambda: ["/dev/video0"],
        clock=lambda: now[0],
    )

    # Owner at desk -> present
    assert monitor.is_owner_present() is True

    # Owner briefly looks away for 60s (< 120s hysteresis) -> still present
    faces[0] = 0
    now[0] += 60.0
    assert monitor.is_owner_present() is True

    # Owner away for 130s (>= 120s) -> absent!
    now[0] += 70.0
    assert monitor.is_owner_present() is False

    # Owner comes back -> immediately present again!
    faces[0] = 1
    now[0] += 15.0
    assert monitor.is_owner_present() is True

    # When no /dev/video* is attached -> returns None (graceful fallback to home signals)
    no_cam = PresenceMonitor(
        PresenceConfig(enabled=True),
        devices_fn=lambda: [],
    )
    assert no_cam.is_owner_present() is None


@pytest.mark.asyncio
async def test_agenda_stays_silent_when_camera_reports_owner_absent(tmp_path: Path) -> None:
    """Acceptance: 你不在時她不會主動開口."""
    spoken: list[str] = []

    async def fake_say(text: str, spoken_line: str) -> None:
        spoken.append(text)

    monitor = PresenceMonitor(
        PresenceConfig(enabled=True, absent_after_sec=60.0),
        probe_fn=lambda dev, conf, devs: CameraProbeResult(
            camera_ok=True, face_count=0, confidence=0.0, backend="mediapipe", detail="ok"
        ),
        devices_fn=lambda: ["/dev/video0"],
    )

    async def owner_around() -> bool:
        cam = monitor.is_owner_present()
        return cam if cam is not None else True

    agenda = Agenda(
        tmp_path,
        say=fake_say,
        present=owner_around,
        reminders=lambda: [
            {"id": "r1", "text": "記得喝水", "due_at": "2026-12-16T14:00:00+08:00", "status": "due"}
        ],
    )
    now = datetime(2026, 12, 16, 14, 5, tzinfo=UTC)
    await agenda.produce(now)
    await agenda.tick(now)
    assert spoken == []  # camera saw nobody -> did NOT speak!


# ---- 3. Shared Frontend/Backend JSON Schema Contract ----


def test_shared_brain_api_schema_matches_python_responses_and_rust_api_rs(tmp_path: Path) -> None:
    schema = json.loads((REPO_ROOT / "schemas" / "brain_api.schema.json").read_text("utf-8"))
    defs = schema["$defs"]

    brain_root = tmp_path / "brain"
    brain_root.mkdir()
    store = TaskStore(tmp_path / "tasks.db")
    runner = BrainRunner(brain_root, tmp_path, {}, binary=tmp_path / "missing")
    monitor = PresenceMonitor(PresenceConfig(enabled=False), devices_fn=lambda: [])
    service = BrainService(runner, task_store=store, presence=monitor)
    service.skills.save_skill("sample", "示範技能", "步驟 1")

    app = FastAPI()
    app.include_router(build_router(service))
    client = TestClient(app)

    # Validate Python endpoint payloads against shared JSON Schema required keys
    status_body = client.get("/v1/brain/status").json()
    for key in defs["BrainStatus"]["required"]:
        assert key in status_body, f"missing '{key}' in /v1/brain/status"

    usage_body = client.get("/v1/brain/usage").json()
    for period in defs["UsageSummary"]["required"]:
        assert period in usage_body
        for key in defs["UsagePeriod"]["required"]:
            assert key in usage_body[period], f"missing '{key}' in /v1/brain/usage.{period}"

    presence_body = client.get("/v1/brain/presence").json()
    for key in defs["PresenceSnapshot"]["required"]:
        assert key in presence_body, f"missing '{key}' in /v1/brain/presence"

    skill_body = client.get("/v1/brain/skills").json()["skills"][0]
    for key in defs["SkillEntry"]["required"]:
        assert key in skill_body, f"missing '{key}' in /v1/brain/skills[0]"

    # Validate Rust siro-os/src/api.rs stays aligned with the same canonical schema!
    rust_api = (REPO_ROOT / "rust" / "siro-os" / "src" / "api.rs").read_text("utf-8")
    for field in defs["BrainStatus"]["required"]:
        assert f"pub {field}:" in rust_api, f"Rust BrainStatus missing field '{field}'"
    for field in defs["UsagePeriod"]["required"]:
        assert f"pub {field}:" in rust_api, f"Rust UsagePeriod missing field '{field}'"
    assert '"/system/cpu"' in rust_api and '"/system/memory"' in rust_api
    assert '.get("text")' in rust_api
