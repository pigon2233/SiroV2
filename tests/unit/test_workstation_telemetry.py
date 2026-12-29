# ruff: noqa: RUF001, E501
"""The kiosk workstation dashboard only watches: telemetry, background dispatch, the HUD page."""

from __future__ import annotations

import asyncio
import json
import stat
import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from siro.adapters.models import claude_resident
from siro.brain import service as brain_service
from siro.brain import telemetry, workspace
from siro.brain.runner import BrainRunner
from siro.brain.telemetry import Telemetry, describe_tool, redact
from tests.unit.test_claude_resident import (
    FakeProcess,
    Spawner,
    _collect,
    _init,
    _joined,
    _model,
    _request,
    _result,
)


def _tool_use(ref: str, name: str, arguments: dict[str, object]) -> dict[str, object]:
    block = {"type": "tool_use", "id": ref, "name": name, "input": arguments}
    return {"type": "assistant", "message": {"content": [block]}}


def _tool_result(ref: str, *, error: bool = False) -> dict[str, object]:
    block = {"type": "tool_result", "tool_use_id": ref, "is_error": error, "content": "ok"}
    return {"type": "user", "message": {"content": [block]}}


def test_tool_calls_start_and_finish_with_secrets_masked() -> None:
    ticks = iter(range(1, 1000))
    hub = Telemetry(clock=lambda: float(next(ticks)))
    hub.observe(
        "main", _tool_use("t1", "Bash", {"command": "curl -H 'Authorization: Bearer abc.def' x"})
    )
    snap = hub.snapshot()
    assert snap["active"][0]["tool"] == "Bash"  # type: ignore[index]
    assert "abc.def" not in json.dumps(snap)
    hub.observe("main", _tool_result("t1", error=True))
    snap = hub.snapshot()
    assert snap["active"] == []
    assert [e["kind"] for e in snap["events"]] == ["tool", "error"]  # type: ignore[union-attr]
    assert hub.snapshot(after=int(snap["seq"]))["events"] == []  # type: ignore[call-overload]


def test_observer_never_raises_on_garbage() -> None:
    hub = Telemetry()
    for event in (
        {},
        {"type": "assistant", "message": None},
        {"type": "user", "message": {"content": [1, None]}},
    ):
        hub.observe("main", event)  # type: ignore[arg-type]
    hub.tool_finished("main", "missing")
    hub.state("main", "working", "x" * 500)
    assert len(str(hub.snapshot()["brains"]["main"]["label"])) <= 120  # type: ignore[index]


def test_tool_description_picks_the_useful_field() -> None:
    assert describe_tool("Read", {"file_path": "/a/b.py"}) == "/a/b.py"
    assert describe_tool("WebSearch", {"query": "天氣"}) == "天氣"
    assert redact("password=hunter2 ok") == "password=••• ok"
    assert len(redact("y" * 999)) == telemetry.MAX_TEXT


def test_sampler_reports_system_gauges() -> None:
    sample = telemetry.ProcessSampler().sample()
    assert {"cpu", "memory", "load"} <= set(sample["system"])  # type: ignore[arg-type]
    assert isinstance(sample["processes"], list)


STREAM_FAKE = r"""#!{python}
import json, sys, time
prompt = sys.stdin.read()
def emit(event):
    print(json.dumps(event, ensure_ascii=False), flush=True)
emit({{"type": "system", "subtype": "init", "session_id": "w1"}})
emit({{"type": "assistant", "message": {{"content": [{{"type": "tool_use", "id": "b1", "name": "Bash", "input": {{"command": "pytest -q"}}}}]}}}})
time.sleep({pause})
emit({{"type": "user", "message": {{"content": [{{"type": "tool_result", "tool_use_id": "b1", "content": "ok"}}]}}}})
emit({{"type": "result", "subtype": "success", "is_error": False, "result": "測試都過了：" + prompt[-6:],
       "session_id": "w1", "num_turns": 2, "total_cost_usd": 0.02, "usage": {{}}}})
"""


def _stream_runner(tmp_path: Path, pause: float = 0.0, slot: int = 0) -> BrainRunner:
    binary = tmp_path / "claude"
    binary.write_text(STREAM_FAKE.format(python=sys.executable, pause=pause), encoding="utf-8")
    binary.chmod(binary.stat().st_mode | stat.S_IEXEC)
    root = workspace.seed(tmp_path / "brain")
    return BrainRunner(root, tmp_path / "data", {}, binary=binary, slot=slot)


@pytest.mark.asyncio
async def test_worker_streams_tool_calls_to_the_dashboard(tmp_path: Path) -> None:
    runner = _stream_runner(tmp_path, pause=0.6)
    before = int(telemetry.TELEMETRY.snapshot()["seq"])  # type: ignore[call-overload]
    job = asyncio.create_task(runner.run("跑測試"))
    seen: list[object] = []
    for _ in range(50):
        await asyncio.sleep(0.05)
        seen = telemetry.TELEMETRY.snapshot()["active"]  # type: ignore[assignment]
        if seen:
            break
    assert seen and seen[0]["detail"] == "pytest -q"  # type: ignore[index]
    assert telemetry.TELEMETRY.snapshot()["brains"]["worker"]["state"] == "working"  # type: ignore[index]
    result = await job
    assert (
        result.kind == "done" and result.text.startswith("測試都過了") and result.session_id == "w1"
    )
    after = telemetry.TELEMETRY.snapshot(before)
    assert after["active"] == [] and after["brains"]["worker"]["state"] == "idle"  # type: ignore[index]
    assert any(e["kind"] == "done" for e in after["events"])  # type: ignore[union-attr]
    assert "stream-json" in runner._argv(runner.binary, "")  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_workers_run_in_parallel_queue_the_rest_and_tell_the_resident_brain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(brain_service, "MAX_QUEUE", 3)
    first_worker = _stream_runner(tmp_path, pause=0.8)
    second_worker = _stream_runner(tmp_path, pause=0.8, slot=1)
    service = brain_service.BrainService(first_worker, [second_worker])
    delivered: list[str] = []
    done = asyncio.Event()

    async def deliver(text: str, spoken: str, remembered: str) -> None:
        delivered.append(text)
        if len(delivered) == 3:
            done.set()

    service.deliver = deliver
    claude_resident._take_background_notes()
    replies = [await service.task_tool({"task": f"第{n}件事"}) for n in "一二三"]
    full = await service.task_tool({"task": "第四件事"})
    assert [r["status"] for r in replies] == ["started", "started", "queued"]
    assert full["status"] == "busy"
    for _ in range(40):  # both workers pick up a task at the same time
        await asyncio.sleep(0.05)
        brains = telemetry.TELEMETRY.snapshot()["brains"]
        if brains["worker"]["state"] == brains["worker2"]["state"] == "working":  # type: ignore[index]
            break
    else:
        raise AssertionError("the two workers never ran together")
    tasks = service.status()["tasks"]
    assert sorted(t["state"] for t in tasks) == ["queued", "running", "running"]  # type: ignore[union-attr,index]
    assert first_worker._session_file != second_worker._session_file
    await asyncio.wait_for(done.wait(), 20)
    notes = claude_resident._take_background_notes()
    assert "第一件事" in notes and "第三件事" in notes and "測試都過了" in notes


@pytest.mark.asyncio
async def test_resident_turn_reports_tools_and_receives_background_results(tmp_path: Path) -> None:
    process = FakeProcess(
        [
            [
                _init("s"),
                _tool_use("r1", "Bash", {"command": "ls /tmp"}),
                _tool_result("r1"),
                _result(result="好了"),
            ]
        ]
    )
    model = _model(tmp_path, Spawner(process))
    claude_resident._take_background_notes()
    claude_resident.post_background_note("交辦的事：整理照片\n結果（done）：整理好了")
    before = int(telemetry.TELEMETRY.snapshot()["seq"])  # type: ignore[call-overload]
    assert _joined(await _collect(model, _request("怎麼樣了"))) == "好了"
    message = process.sent[0]["message"]["content"]
    assert "<background_results>\n交辦的事：整理照片" in message
    assert message.endswith("怎麼樣了")
    events = telemetry.TELEMETRY.snapshot(before)["events"]
    assert any(e["detail"].endswith("ls /tmp") for e in events)  # type: ignore[union-attr,index]
    assert telemetry.TELEMETRY.snapshot()["brains"]["main"]["state"] == "idle"  # type: ignore[index]
    assert claude_resident._take_background_notes() == ""  # delivered once
    prompt = claude_resident.resident_prompt({"SIRO_GATEWAY_PORT": "8123"})
    assert "http://127.0.0.1:8123/v1/brain/task" in prompt


def test_workstation_route_is_loopback_only_and_read_only(tmp_path: Path) -> None:
    service = brain_service.BrainService(_stream_runner(tmp_path))
    app = FastAPI()
    app.include_router(brain_service.build_router(service))
    body = TestClient(app).get("/v1/brain/workstation").json()
    assert {"events", "active", "brains", "processes", "system", "queue"} <= set(body)
    remote = TestClient(app, client=("10.0.0.5", 5000))
    assert remote.get("/v1/brain/workstation").status_code == 403


def test_companion_view_is_loopback_only_and_reads_telemetry_tail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs/telemetry.jsonl").write_text(
        json.dumps(
            {"spoken_at": "2026-12-15T10:00:00", "trigger_source": "x", "outcome": "replied"}
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    app = FastAPI()
    app.include_router(brain_service.build_router(None))
    body = TestClient(app).get("/v1/brain/companion").json()
    assert set(body["flags"]) >= {"heartbeat_guard", "rhythm", "telemetry"}
    assert body["telemetry"][0]["outcome"] == "replied"
    assert TestClient(app, client=("10.0.0.5", 5000)).get("/v1/brain/companion").status_code == 403
