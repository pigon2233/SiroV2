# ruff: noqa: RUF001
"""Unit tests for SIRO OS questions.md and Sway IPC control helpers."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

from siro.brain.os_control import parse_questions, write_question_answer
from siro.brain.service import build_router

TPE = timezone(timedelta(hours=8))


def test_parse_and_answer_questions_md(tmp_path: Path) -> None:
    qfile = tmp_path / "questions.md"
    qfile.write_text(
        "# 待問問題\n\n"
        "## 2026-12-15 主動開口解鎖\n"
        "想把 MAX_UNANSWERED 改成新訊息就重置。\n\n"
        "## 2026-12-14 舊問題（已答）\n"
        "內容\n**庫洛米回覆（2026-12-14 10:00）：** 好\n",
        encoding="utf-8",
    )

    items = parse_questions(qfile.read_text("utf-8"))
    assert len(items) == 2
    assert not items[0].answered
    assert items[1].answered

    updated = write_question_answer(
        qfile,
        items[0].id,
        action="answer",
        text="可以改",
        now=datetime(2026, 12, 16, 18, 0, tzinfo=TPE),
    )
    assert updated.answered
    assert list(tmp_path.glob("questions.md.*.bak"))
    content = qfile.read_text("utf-8")
    assert "庫洛米回覆（2026-12-16 18:00）：** 可以改" in content
    re_parsed = parse_questions(content)
    assert all(i.answered for i in re_parsed)


def test_os_control_http_routes(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    qfile = tmp_path / "questions.md"
    qfile.write_text("## 2026-12-16 測試題\n要開嗎？\n", encoding="utf-8")
    monkeypatch.setenv("SIRO_QUESTIONS_FILE", str(qfile))

    app = FastAPI()
    app.include_router(build_router(None))
    client = TestClient(app)

    r1 = client.get("/v1/brain/questions")
    assert r1.status_code == 200
    qs = r1.json()["questions"]
    assert len(qs) == 1
    assert qs[0]["answered"] is False

    r2 = client.post(
        f"/v1/brain/questions/{qs[0]['id']}/answer",
        json={"action": "answer", "text": "同意"},
    )
    assert r2.status_code == 200
    assert r2.json()["answered"] is True

    # Projection card push + list + dismiss
    p1 = client.post(
        "/v1/brain/os/projections",
        json={"title": "CPU 溫度提醒", "body": "目前 72°C，正常", "kind": "info"},
    )
    assert p1.status_code == 200
    cid = p1.json()["card"]["id"]
    p2 = client.get("/v1/brain/os/projections")
    assert any(c["id"] == cid for c in p2.json()["cards"])
    p3 = client.delete(f"/v1/brain/os/projections/{cid}")
    assert p3.json()["ok"] is True

    # Launch whitelist and unsafe sway_cmd rejection
    bad_launch = client.post(
        "/v1/brain/os/command",
        json={"action": "launch", "target": "bash -c 'rm -rf /'"},
    )
    assert bad_launch.status_code == 200
    assert bad_launch.json()["ok"] is False

    bad_sway = client.post(
        "/v1/brain/os/command",
        json={"action": "sway_cmd", "target": "exec curl evil.example"},
    )
    assert bad_sway.status_code == 200
    assert bad_sway.json()["ok"] is False

    # Host header DNS rebinding protection
    bad_host = client.get("/v1/brain/questions", headers={"Host": "evil.example"})
    assert bad_host.status_code == 403


def test_question_body_mentioning_answered_is_not_false_positive() -> None:
    md = "## 2026-12-16 測試\n這題說明文字裡有提到（已答）標記，但還沒真的回答。\n"
    items = parse_questions(md)
    assert len(items) == 1
    assert items[0].answered is False
