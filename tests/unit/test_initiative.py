# ruff: noqa: RUF001
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from siro.agenda import initiative, store
from siro.agenda.core import Agenda
from siro.brain.think import ThinkRunner
from siro.config import ProactivitySettings

NOW = datetime(2026, 11, 20, 6, 0, tzinfo=UTC)  # 14:00 in Taipei
YES = json.dumps({"speak": True, "line": "下午了，起來喝口水吧。", "why": "很久沒聊"})


class Brain:
    def __init__(self, answer: str | None = YES) -> None:
        self.answer, self.prompts = answer, []

    async def ask(self, prompt: str) -> str | None:
        self.prompts.append(prompt)
        return self.answer


def make(tmp_path: Path, brain: Brain, *, silent_for: timedelta = timedelta(hours=2), **extra):
    said: list[tuple[str, str | None]] = []

    async def last_chat() -> datetime:
        return NOW - silent_for

    async def say(prompt: str, fallback: str | None) -> str | None:
        said.append((prompt, fallback))
        return fallback

    thinker = initiative.Initiative(tmp_path, ask=brain.ask, last_chat=last_chat)
    settings = ProactivitySettings(enabled=True, quiet_start="23:00", quiet_end="06:00")
    agenda = Agenda(tmp_path, say=say, thinker=thinker, settings=settings, **extra)
    return agenda, thinker, said


def test_off_by_default() -> None:
    assert not initiative.enabled({})
    assert initiative.enabled({"SIRO_INITIATIVE": "1"})


@pytest.mark.asyncio
async def test_speaks_her_own_line_even_without_presence(tmp_path: Path) -> None:
    async def absent() -> bool:
        return False

    agenda, thinker, said = make(tmp_path, Brain(), present=absent)
    result = await agenda.tick(NOW)
    assert result["spoke"] == "下午了，起來喝口水吧。"
    assert said == [("", "下午了，起來喝口水吧。")]
    assert thinker.state()["history"][-1]["replied"] is False


@pytest.mark.asyncio
async def test_silence_is_a_valid_choice_and_not_asked_again_soon(tmp_path: Path) -> None:
    brain = Brain('{"speak": false}')
    agenda, _, said = make(tmp_path, brain)
    await agenda.tick(NOW)
    await agenda.tick(NOW + timedelta(minutes=10))
    assert said == [] and len(brain.prompts) == 1


@pytest.mark.asyncio
async def test_does_not_think_right_after_a_chat_or_when_busy_or_at_night(tmp_path: Path) -> None:
    brain = Brain()
    agenda, _, _ = make(tmp_path, brain, silent_for=timedelta(minutes=5))
    await agenda.tick(NOW)
    busy, _, _ = make(tmp_path, brain, busy=lambda: True)
    await busy.tick(NOW)
    night, _, _ = make(tmp_path, brain)
    await night.tick(datetime(2026, 11, 20, 18, 0, tzinfo=UTC))  # 02:00 in Taipei
    assert brain.prompts == []


@pytest.mark.asyncio
async def test_pause_until_next_morning_and_resume(tmp_path: Path) -> None:
    brain = Brain()
    agenda, thinker, said = make(tmp_path, brain)
    await agenda.owner_said("你先安靜一下", NOW)
    assert (await agenda.tick(NOW))["reason"] == "paused"
    assert thinker.paused(NOW + timedelta(hours=16))
    assert not thinker.paused(NOW + timedelta(hours=18))
    await agenda.owner_said("可以主動了", NOW)
    await agenda.tick(NOW)
    assert len(said) == 1


@pytest.mark.asyncio
async def test_reply_is_recorded_and_repeats_are_dropped(tmp_path: Path) -> None:
    brain = Brain()
    agenda, thinker, said = make(tmp_path, brain)
    await agenda.tick(NOW)
    await agenda.owner_said("好喔", NOW + timedelta(minutes=2))
    assert thinker.state()["history"][-1]["replied"] is True
    await agenda.tick(NOW + timedelta(hours=2))
    assert len(brain.prompts) == 2 and len(said) == 1
    assert "他有回" in brain.prompts[-1]


@pytest.mark.asyncio
async def test_an_unsaid_thought_expires(tmp_path: Path) -> None:
    agenda, thinker, _ = make(tmp_path, Brain())
    item = await thinker.consider(NOW)
    assert item is not None
    state = store.load(tmp_path)
    store.add_new(state, [item])
    store.save(tmp_path, state)
    await agenda.produce(NOW + timedelta(minutes=31))
    assert store.load(tmp_path)["items"][0]["status"] == "dropped"


def test_unreadable_answers_mean_silence() -> None:
    for raw in (None, "", "好啊", "{壞掉", '{"speak": "yes", "line": "嗨"}', '{"speak": true}'):
        assert initiative.parse_thought(raw) is None
    assert initiative.parse_thought('想好了：\n```json\n{"speak": true, "line": "嗨"}\n```') == (
        "嗨",
        "",
    )


def test_think_runner_is_read_only_and_keeps_no_session(tmp_path: Path) -> None:
    (tmp_path / ".session").write_text('{"session_id": "main", "turns": 1}', encoding="utf-8")
    runner = ThinkRunner(tmp_path, tmp_path / "data", {})
    argv = runner._argv(Path("claude"), "main")
    assert "--resume" not in argv and "--dangerously-skip-permissions" not in argv
    assert argv[argv.index("--allowedTools") + 1] == "Read,Glob,Grep"
    runner._save_session("other", 1)
    runner._drop_session()
    assert "main" in (tmp_path / ".session").read_text(encoding="utf-8")



def test_unanswered_streak_counts_trailing_unreplied(tmp_path):
    from siro.agenda import initiative

    class Thinker(initiative.Initiative):
        def __init__(self, history):
            self._h = history

        def state(self):
            return {"history": self._h}

    thinker = Thinker([{"replied": True}, {"replied": False}, {"replied": False}])
    assert thinker.unanswered_streak() == 2


@pytest.mark.asyncio
async def test_unanswered_lines_no_longer_block_speaking(tmp_path: Path) -> None:
    lines = iter(
        [
            "我把儀表板整理好了。",
            "你昨天提的那個輸入法問題有進展嗎？",
            "外面好像在下雨，記得帶傘。",
            "剛才發現一首你可能會喜歡的歌。",
            "今晚想早點休息還是再忙一下？",
        ]
    )

    class Varied(Brain):
        async def ask(self, prompt: str) -> str | None:
            self.prompts.append(prompt)
            return json.dumps({"speak": True, "line": next(lines), "why": "有新東西"})

    brain = Varied()
    agenda, thinker, said = make(tmp_path, brain)
    when = NOW
    for _ in range(5):  # five lines in a row, he never answers
        await agenda.tick(when)
        when += timedelta(minutes=60)
    assert len(said) == 5
    assert thinker.unanswered_streak() == 5
    assert not hasattr(initiative, "MAX_UNANSWERED")


@pytest.mark.asyncio
async def test_gap_between_lines_is_fixed_and_ignores_replies(tmp_path: Path) -> None:
    lines = iter(["剛把備份整理完了。", "窗外的雨停了，空氣應該很清爽。"])

    class Varied(Brain):
        async def ask(self, prompt: str) -> str | None:
            self.prompts.append(prompt)
            return json.dumps({"speak": True, "line": next(lines), "why": "x"})

    agenda, thinker, said = make(tmp_path, Varied())
    await agenda.tick(NOW)
    assert len(said) == 1
    too_soon = initiative.MIN_GAP_BETWEEN_LINES - timedelta(minutes=1)
    assert thinker.since_last_line(NOW + too_soon) < initiative.MIN_GAP_BETWEEN_LINES
    assert await thinker.consider(NOW + too_soon) is None
    later = NOW + initiative.MIN_GAP_BETWEEN_LINES + initiative.BETWEEN_THOUGHTS
    assert await thinker.consider(later) is not None


@pytest.mark.asyncio
async def test_quiet_hours_stay_silent_even_with_old_unanswered_lines(tmp_path: Path) -> None:
    brain = Brain()
    night, _, said = make(tmp_path, brain)
    await night.tick(datetime(2026, 11, 20, 18, 30, tzinfo=UTC))  # 02:30 in Taipei
    assert said == [] and brain.prompts == []


def test_repeats_and_near_repeats_are_dropped() -> None:
    history = [{"line": "下午了，起來喝口水吧。"}]
    assert initiative.Initiative.is_repeat("下午了，起來喝口水吧！", history)
    assert initiative.Initiative.is_repeat("下午了 起來喝口水吧", history)
    assert not initiative.Initiative.is_repeat("剛才我把儀表板整理好了。", history)
    assert not initiative.Initiative.is_repeat("嗨", [])


@pytest.mark.asyncio
async def test_owner_not_interrupted_while_he_just_spoke(tmp_path: Path) -> None:
    brain = Brain()
    agenda, _, said = make(tmp_path, brain, silent_for=timedelta(minutes=3))
    await agenda.tick(NOW)
    assert said == [] and brain.prompts == []
