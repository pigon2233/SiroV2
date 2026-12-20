# ruff: noqa: RUF001
"""Gateway and SQLite integration checks for opt-in local Pups follow-up."""

from __future__ import annotations

import logging
import os
import threading
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast

import pytest
import uvicorn
from fastapi import FastAPI
from fastapi.testclient import TestClient

from siro.adapters.body.web import MinimalWebBodyAdapter, WebSocketBodyTransport
from siro.adapters.models.pups import PupsModel
from siro.persistence.sqlite import SQLiteStore
from siro.ports.models import CancellationToken, ModelChunk, ModelMessage, ModelRequest, Privacy
from siro.services.agent.runs import AgentRunState, SQLiteAgentRunRepository
from siro.services.presentation.gateway import GatewayHub, create_app
from siro.services.presentation.integrated import IntegratedCompanion


class RecordingModel:
    name = "synthetic-local"

    def __init__(self) -> None:
        self.requests: list[ModelRequest] = []

    async def stream(
        self, request: ModelRequest, _cancellation: CancellationToken
    ) -> AsyncIterator[ModelChunk]:
        self.requests.append(request)
        yield ModelChunk("text", "知道了。")
        yield ModelChunk("finished")


async def _record_plain_run(
    repo: SQLiteAgentRunRepository,
    store: SQLiteStore,
    *,
    session_id: str,
    goal: str,
    privacy: str = "local_only",
    profile: str = "candidate",
    with_tool_call: bool = False,
    complete: bool = True,
) -> tuple[str, datetime]:
    run = await repo.start(session_id, goal)
    await repo.start_journal(run.run_id, backend="pups:synthetic", privacy=privacy, max_rounds=4)
    assistant = ModelMessage(
        "assistant",
        "了解。" if not with_tool_call else "",
    )
    messages = [
        {
            "role": "user",
            "content": goal,
            "tool_calls": [],
            "tool_call_id": None,
            "tool_name": None,
        },
        {
            "role": "assistant",
            "content": assistant.content,
            "tool_calls": [{"call_id": "c1", "name": "demo", "arguments": {}}]
            if with_tool_call
            else [],
            "tool_call_id": None,
            "tool_name": None,
        },
    ]

    def finalize(c) -> datetime:
        import json

        c.execute(
            "UPDATE run_journal SET messages_json=?,runtime_profile=?,status=? WHERE run_id=?",
            (
                json.dumps(messages, ensure_ascii=False),
                profile,
                "terminal" if complete else "active",
                run.run_id,
            ),
        )
        if complete:
            c.execute(
                "UPDATE agent_runs SET state=? WHERE run_id=?",
                (AgentRunState.COMPLETED.value, run.run_id),
            )
        row = c.execute(
            "SELECT created_at FROM agent_runs WHERE run_id=?", (run.run_id,)
        ).fetchone()
        return datetime.fromisoformat(row["created_at"])

    created_at = await store.run_transaction(finalize)
    return run.run_id, created_at


@pytest.mark.asyncio
async def test_followup_source_respects_latest_local_candidate_dialogue_and_revisions(
    tmp_path: Path,
) -> None:
    store = SQLiteStore(tmp_path / "siro.db")
    await store.initialize()
    repo = SQLiteAgentRunRepository(store)

    run_id, created_at = await _record_plain_run(
        repo, store, session_id="browser", goal="我在組裝望遠鏡，等下想試著對焦。"
    )
    source = await repo.followup_source("browser")
    assert source is not None
    assert source[0] == run_id
    assert source[2] == "我在組裝望遠鏡，等下想試著對焦。"

    # A memory correction or deletion at/after the run invalidates it as a source.
    await store.run_transaction(
        lambda c: c.execute(
            "UPDATE agent_runs SET created_at=? WHERE run_id=?",
            ((created_at - timedelta(seconds=10)).isoformat(), run_id),
        )
    )
    changed_at = (created_at - timedelta(seconds=5)).isoformat()

    def add_revision(c) -> None:
        c.execute(
            "INSERT OR IGNORE INTO identities(identity_id,core_json,core_version,created_at) "
            "VALUES ('siro','{}',1,?)",
            (changed_at,),
        )
        c.execute(
            "INSERT INTO memories(memory_id,identity_id,kind,text,status,confidence,revision) "
            "VALUES ('mem-1','siro','fact','initial','active',0.9,2)"
        )
        c.execute(
            "INSERT INTO memory_revisions(memory_id,revision,kind,person_id,text,status,"
            "confidence,source_ids_json,reason,changed_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                "mem-1",
                2,
                "fact",
                "owner",
                "updated",
                "active",
                0.9,
                "[]",
                "owner_correction",
                changed_at,
            ),
        )

    await store.run_transaction(add_revision)
    assert await repo.followup_source("browser") is None

    # A newer valid run works again, until a newer run of any other kind supersedes it.
    run_id2, _ = await _record_plain_run(
        repo, store, session_id="browser", goal="我在揉酸種麵包麵團。"
    )
    assert (await repo.followup_source("browser"))[0] == run_id2

    await _record_plain_run(
        repo, store, session_id="browser", goal="查天氣", with_tool_call=True
    )
    assert await repo.followup_source("browser") is None

    await _record_plain_run(
        repo, store, session_id="browser", goal="剛聊的雲端話題", privacy="cloud_allowed"
    )
    assert await repo.followup_source("browser") is None

    await _record_plain_run(repo, store, session_id="browser", goal="剛聊的新話題")
    await _record_plain_run(repo, store, session_id="owner", goal="換到另一個會話")
    assert await repo.followup_source("browser") is None


@pytest.mark.asyncio
async def test_integrated_companion_followup_injects_only_into_matching_local_browser_turn(
    tmp_path: Path,
) -> None:
    hub = GatewayHub()
    transport = WebSocketBodyTransport()
    model = RecordingModel()
    controller = IntegratedCompanion(
        tmp_path,
        model,
        hub,
        MinimalWebBodyAdapter(transport),
        privacy=Privacy.LOCAL_ONLY,
        runtime_profile="candidate",
        session_restore_enabled=True,
    )
    app = create_app(
        allowed_origins={"http://testserver"},
        hub=hub,
        body_transport=transport,
        on_turn=controller.respond,
        on_cancel=controller.cancel,
    )
    with TestClient(app) as client:
        token = client.post("/v1/session", headers={"origin": "http://testserver"}).json()["token"]
        headers = {"authorization": f"Bearer {token}"}

        assert (
            client.post(
                "/v1/conversations/browser/turns",
                headers=headers,
                json={"text": "我在組裝望遠鏡，等下試著對焦。"},
            ).status_code
            == 200
        )
        source = await controller.followup_source()
        assert source is not None
        # Still blocked while the previous reply audio window is playing.
        assert await controller.say_followup(source.run_id, "望遠鏡對焦順利嗎？") is None
        controller._speaking_until = datetime.min.replace(tzinfo=UTC)
        said = await controller.say_followup(source.run_id, "望遠鏡對焦順利嗎？")
        assert said == "望遠鏡對焦順利嗎？"

        assert (
            client.post(
                "/v1/conversations/browser/turns",
                headers=headers,
                json={"text": "對焦成功了！"},
            ).status_code
            == 200
        )
        assert "望遠鏡對焦順利嗎？" in model.requests[-1].messages[0].content
        assert "[source:self-note-share]" in model.requests[-1].messages[0].content

        # Consumed after one reply; never repeated on subsequent turns.
        assert (
            client.post(
                "/v1/conversations/browser/turns",
                headers=headers,
                json={"text": "謝謝。"},
            ).status_code
            == 200
        )
        assert "望遠鏡對焦順利嗎？" not in model.requests[-1].messages[0].content

        # Never leaks into a different session.
        source2 = await controller.followup_source()
        assert source2 is not None
        controller._speaking_until = datetime.min.replace(tzinfo=UTC)
        assert await controller.say_followup(source2.run_id, "剛才還順利嗎？") == "剛才還順利嗎？"
        assert (
            client.post(
                "/v1/conversations/owner/turns",
                headers=headers,
                json={"text": "在嗎"},
            ).status_code
            == 200
        )
        assert "剛才還順利嗎？" not in model.requests[-1].messages[0].content


@pytest.mark.parametrize("priority", ["1", "0"])
def test_gateway_local_followup_requires_pups_candidate_settings(
    priority: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from siro.services.presentation.gateway import main

    for key in tuple(os.environ):
        if key.startswith("SIRO_") or key == "GROQ_API_KEY":
            monkeypatch.delenv(key)
    monkeypatch.setenv("SIRO_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SIRO_RUNTIME_PROFILE", "candidate")
    monkeypatch.setenv("SIRO_SESSION_RESTORE_ENABLED", "1")
    monkeypatch.setenv("SIRO_CLAUDE_ENABLED", "0")
    monkeypatch.setenv("SIRO_PUPS_ENABLED", "1")
    monkeypatch.setenv("SIRO_PUPS_FOREGROUND_PRIORITY", priority)
    monkeypatch.setenv("SIRO_AGENDA", "1")
    monkeypatch.setenv("SIRO_INITIATIVE", "1")
    monkeypatch.setenv("SIRO_INITIATIVE_MODEL", "pups")
    for key in ("SIRO_PUPS_MODEL", "SIRO_PUPS_TOKENIZER", "SIRO_PUPS_CPU_LIBRARY"):
        monkeypatch.setenv(key, str(tmp_path / "unused"))

    def infer(
        self: PupsModel,
        request: ModelRequest,
        stop: threading.Event,
        send: Callable[[ModelChunk], None],
    ) -> None:
        send(ModelChunk("text", "synthetic"))

    def run(app: object, **kwargs: object) -> None:
        with TestClient(cast(FastAPI, app)) as client:
            token = client.post(
                "/v1/session", headers={"origin": "http://127.0.0.1:8000"}
            ).json()["token"]
            headers = {"authorization": f"Bearer {token}"}
            resp = client.post(
                "/v1/conversations/browser/turns",
                headers=headers,
                json={"text": "我在組裝望遠鏡。"},
            )
            assert resp.status_code == 200
            assert client.get("/v1/agenda", headers=headers).status_code == 200

    monkeypatch.setattr(PupsModel, "count", lambda self, request: 1200)
    monkeypatch.setattr(PupsModel, "_infer", infer)
    monkeypatch.setattr(uvicorn, "run", run)

    with caplog.at_level(logging.WARNING):
        main()

    warning_text = "Local Pups initiative unavailable; staying silent"
    if priority == "1":
        assert warning_text not in caplog.text
    else:
        assert warning_text in caplog.text
