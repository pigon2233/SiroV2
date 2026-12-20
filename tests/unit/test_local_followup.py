# ruff: noqa: RUF001
import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from siro.agenda import core, followup, initiative
from siro.ports.models import ModelChunk, Privacy

NOW = datetime(2026, 12, 1, 6, tzinfo=UTC)
TEXT = "我在組裝望遠鏡，等下想試著對焦。"
LINE = "望遠鏡對焦順利嗎？"
ANSWER = '{"topic":"望遠鏡","line":"望遠鏡對焦順利嗎？"}'


@pytest.mark.parametrize(
    "raw",
    [
        None,
        '{"speak":false}',
        '{"topic":"陌生人","line":"陌生人還好嗎？"}',
        '{"topic":"望遠鏡","line":"你過得好嗎？"}',
        '{"topic":"望遠鏡","line":"望遠鏡已經修好了。"}',
        '{"topic":"望遠鏡","line":"望遠鏡好嗎？","tool":"run"}',
        "說話：" + ANSWER,
        ANSWER + ANSWER,
        '{"topic":"望遠鏡","line":"望遠鏡？\\n還好嗎？"}',
    ],
)
def test_rejects_ungrounded_or_unfinished_questions(raw):
    assert followup.question(raw, TEXT) is None
    assert followup.question(ANSWER, TEXT) == LINE


class FakeModel:
    name = "synthetic"

    def __init__(self, answer=ANSWER):
        self.answer = answer
        self.requests = []

    async def stream(self, request, cancellation):
        self.requests.append(request)
        assert request.privacy is Privacy.LOCAL_ONLY
        assert not request.messages and not request.tools and not request.conversation_id
        yield ModelChunk("text", self.answer)
        yield ModelChunk("finished")


class Room:
    def __init__(self, data: Path):
        self.data = data
        self.now = NOW
        self.source = followup.Source("run-1", NOW - timedelta(minutes=12), TEXT)
        self.busy = False
        self.present = True
        self.model = FakeModel()
        self.spoken = []
        self.restart()

    def restart(self):
        async def source():
            return self.source

        async def present():
            return self.present

        async def say(run_id, line):
            assert run_id == self.source.run_id
            self.spoken.append(line)
            return line

        self.thinker = initiative.Initiative(
            self.data, ask=followup.local_ask(self.model), local_source=source
        )
        self.agenda = core.Agenda(
            self.data,
            thinker=self.thinker,
            busy=lambda: self.busy,
            present=present,
            say_followup=say,
            clock=lambda: self.now,
        )


@pytest.mark.asyncio
async def test_restart_never_repeats_decision_or_persists_raw_prompt(tmp_path):
    room = Room(tmp_path)
    assert (await room.agenda.tick())["spoke"] == LINE
    assert TEXT in room.model.requests[0].prompt
    assert "USER.md" not in room.model.requests[0].prompt
    room.now += timedelta(hours=1)
    room.restart()
    assert (await room.agenda.tick())["spoke"] is None
    assert len(room.model.requests) == 1
    assert room.spoken == [LINE]
    for path in tmp_path.glob("*.json"):
        assert TEXT not in path.read_text() and LINE not in path.read_text()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["pause", "owner", "busy", "away", "revision", "night"])
async def test_late_completion_is_not_a_new_invitation(tmp_path, change):
    room = Room(tmp_path)
    started, release = asyncio.Event(), asyncio.Event()

    async def delayed(request, cancellation):
        started.set()
        await release.wait()
        yield ModelChunk("text", ANSWER)
        yield ModelChunk("finished")

    room.model.stream = delayed
    tick = asyncio.create_task(room.agenda.tick())
    await asyncio.wait_for(started.wait(), 2)
    if change in ("pause", "owner"):
        await room.agenda.owner_said("不可以主動" if change == "pause" else "我回來了", NOW)
    elif change == "busy":
        room.busy = True
    elif change == "away":
        room.present = False
    elif change == "revision":
        room.source = None
    else:
        room.now = NOW.replace(hour=16)
    release.set()
    assert (await tick)["spoke"] is None
    assert not room.spoken and not room.agenda.items()
    if change == "pause":
        assert room.thinker.paused(NOW)
        await room.agenda.owner_said("他說「可以主動了」嗎？", NOW)
        assert room.thinker.paused(NOW)
        await room.agenda.owner_said("妳可以主動了！", NOW)
        assert not room.thinker.paused(NOW)
