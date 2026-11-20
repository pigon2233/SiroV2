import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from siro.services.hands import safety
from siro.services.hands.agent import HandsAgent
from siro.services.hands.client import HandsError
from siro.services.hands.tool import HandsTool


class FakeDesktop:
    """A tiny Notepad: one edit field and a File menu with a Delete item."""

    def __init__(self) -> None:
        self.text = ""
        self.launched: list[str] = []
        self.invoked: list[str] = []

    async def request(self, op: str, **fields: Any) -> dict[str, Any]:
        if op == "windows":
            return {
                "ok": True,
                "windows": [
                    {"hwnd": 7, "title": "メモ帳", "process": "notepad.exe", "foreground": True}
                ],
            }
        if op == "tree":
            return {
                "ok": True,
                "hwnd": 7,
                "title": "メモ帳",
                "process": "notepad.exe",
                "elements": [
                    {"id": 0, "depth": 0, "role": "window", "name": "メモ帳", "actions": []},
                    {
                        "id": 1,
                        "depth": 1,
                        "role": "document",
                        "name": "テキスト エディター",
                        "value": self.text,
                        "actions": ["set_text"],
                    },
                    {
                        "id": 2,
                        "depth": 1,
                        "role": "menuitem",
                        "name": "削除",
                        "actions": ["invoke"],
                    },
                ],
            }
        if op == "set_text":
            self.text = fields["text"]
            return {"ok": True}
        if op == "invoke":
            self.invoked.append(fields["id"])
            return {"ok": True, "done": "invoke"}
        if op == "launch":
            self.launched.append(fields["target"])
            return {"ok": True}
        if op == "key":
            return {"ok": True}
        raise HandsError(op)


def scripted(*answers: Mapping[str, Any]):
    queue = [json.dumps(a, ensure_ascii=False) for a in answers]
    seen: list[str] = []

    async def decide(system: str, user: str, schema: Mapping[str, Any], n: int) -> str:
        seen.append(user)
        return queue.pop(0)

    decide.seen = seen  # type: ignore[attr-defined]
    return decide


def agent(desktop: FakeDesktop, decide, tmp_path: Path) -> HandsAgent:
    return HandsAgent(desktop, decide, log_path=tmp_path / "runs.jsonl", settle=0)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_types_text_and_finishes(tmp_path: Path) -> None:
    desktop = FakeDesktop()
    decide = scripted(
        {"thought": "輸入", "action": "set_text", "id": 1, "text": "hello"},
        {"thought": "看到了", "action": "done", "say": "寫好了"},
    )
    result = await agent(desktop, decide, tmp_path).run("在記事本寫 hello")
    assert result.status == "done" and result.say == "寫好了"
    assert desktop.text == "hello"
    assert result.steps[0].changed is True
    assert "テキスト エディター" in decide.seen[0]
    assert (tmp_path / "runs.jsonl").read_text(encoding="utf-8").count("\n") == 1


@pytest.mark.asyncio
async def test_risky_button_waits_for_owner_then_resumes(tmp_path: Path) -> None:
    desktop = FakeDesktop()
    hands = agent(
        desktop,
        scripted(
            {"thought": "刪掉", "action": "invoke", "id": 2},
            {"thought": "好了", "action": "done", "say": "刪好了"},
        ),
        tmp_path,
    )
    tool = HandsTool(hands)
    first = await tool.use({"goal": "把內容刪掉"})
    assert first["status"] == "needs_owner" and "削除" in first["reply_with"]
    assert desktop.invoked == []
    second = await tool.use({"goal": "好"})
    assert desktop.invoked == [2]
    assert second["status"] == "done"


@pytest.mark.asyncio
async def test_owner_says_no_cancels(tmp_path: Path) -> None:
    desktop = FakeDesktop()
    tool = HandsTool(
        agent(desktop, scripted({"thought": "", "action": "invoke", "id": 2}), tmp_path)
    )
    await tool.use({"goal": "刪掉"})
    reply = await tool.use({"goal": "不要"})
    assert reply["status"] == "cancelled" and desktop.invoked == []


@pytest.mark.asyncio
async def test_refuses_script_launch_and_gets_stuck(tmp_path: Path) -> None:
    desktop = FakeDesktop()
    bad = {"thought": "", "action": "launch", "target": "powershell.exe"}
    result = await agent(desktop, scripted(bad, bad, bad), tmp_path).run("跑腳本")
    assert result.status == "stuck" and desktop.launched == []
    assert result.steps[0].note == "launch_script_refused"


@pytest.mark.asyncio
async def test_invalid_model_output_counts_as_stuck(tmp_path: Path) -> None:
    async def broken(*_: Any) -> str:
        return "not json"

    result = await agent(FakeDesktop(), broken, tmp_path).run("x")
    assert result.status == "stuck"


def test_safety_rules() -> None:
    assert safety.risky_label("ごみ箱を空にする")
    assert safety.risky_label("Send") and safety.risky_label("刪除檔案")
    assert not safety.risky_label("ファイル")
    assert safety.window_blocked("keepass.exe", "") is not None
    assert safety.window_blocked("chrome.exe", "我的銀行 - Chrome") == "blocked_title"
    assert safety.launch_refused("notepad") is None
    assert safety.launch_refused("C:\\x\\run.bat") == "launch_script_refused"
    assert safety.launch_refused("https://example.com") is None
