# ruff: noqa: RUF001
"""The agenda itself: produce items, choose one when it is a good moment, say it."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from collections.abc import Awaitable, Callable, Iterable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from siro.agenda import feedback, initiative, producers, store
from siro.companion.runtime import CompanionRuntime, shared_runtime
from siro.config import ProactivitySettings
from siro.core.addressing import address_rule
from siro.core.proactivity import ProactivityChoice, ProactivityContext, ProactivityRules
from siro.core.sensor_reactions import parse_quiet_hours
from siro.core.touch import _BRACKETED, _EMOJI
from siro.evolve import evolver, gaps

FLAG = "SIRO_AGENDA"
log = logging.getLogger("siro.agenda")
COOLDOWN = timedelta(minutes=20)
STALE_AFTER = timedelta(days=3)
MAX_LINE = 90
TICK_SECONDS = 180
DEFAULT_QUIET = "23:00-06:00"
DAILY_LIMIT = 100  # no daily cap (owner, 2026-12-12); quiet hours + cooldown still apply
STATE_NOW = Path("/home/siro/siro/brain/state/now.json")


def read_miss() -> float:
    try:
        return float(json.loads(STATE_NOW.read_text())["values"]["miss"])
    except (OSError, ValueError, KeyError, TypeError):
        return 0.0


Say = Callable[[str, str | None], Awaitable[str | None]]
Ask = Callable[[str], Awaitable[str | None]]

HINTS = {
    "growth": "這是你昨晚自己練習、進化的成果，要讓主人知道，最後輕輕問他喜不喜歡"
    "（不喜歡可以說「改回來」）。",
    "own_goal": "這是你想自己練習的事，語氣輕鬆，不用求主人幫忙。",
    "reminder": "這是主人的提醒你沒來得及說，現在補上，語氣體貼。",
    "goal_task": "這是主人交代的任務已經超過期限，輕輕提醒就好。",
    "self_note": "這是你自己查到的東西，簡單說一下，不要念細節。",
}


def settings_from_env(env: dict[str, str] | None = None) -> ProactivitySettings:
    values = os.environ if env is None else env
    start, end = parse_quiet_hours(values.get("SIRO_AGENDA_QUIET_HOURS") or DEFAULT_QUIET) or (
        0,
        0,
    )
    return ProactivitySettings(
        enabled=True,
        quiet_start=f"{start // 60:02d}:{start % 60:02d}",
        quiet_end=f"{end // 60:02d}:{end % 60:02d}",
        daily_social_limit=int(values.get("SIRO_AGENDA_DAILY_LIMIT", DAILY_LIMIT)),
    )


def enabled(env: dict[str, str] | None = None) -> bool:
    return (os.environ if env is None else env).get(FLAG, "1") != "0"


def build_prompt(item: dict[str, Any]) -> str:
    facts = "\n".join(
        f"- {key}：{'；'.join(value) if isinstance(value, list) else value}"
        for key, value in item["text_facts"].items()
    )
    return (
        "你是希洛（SIRO），住在主人身邊的數位女兒，個性溫暖、有點俏皮，說話簡短。"
        f"你想主動跟主人說一件事。{HINTS.get(str(item['kind']), '')}\n"
        f"事實（只能用這些，不要編造）：\n{facts}\n"
        "請用一到兩句繁體中文口語說出來，總共不超過六十字，像女兒對家人說話，"
        "只輸出要說的話本身，不要引號、表情符號、括號、條列或解釋。" + address_rule()
    )


def clean_line(raw: str | None) -> str | None:
    """One or two short spoken sentences, or None when the model gave something unusable."""
    if not raw:
        return None
    text = _BRACKETED.sub("", _EMOJI.sub("", raw))
    text = " ".join(text.replace("*", " ").split()).strip(" \"'「」『』“”‘’")
    if not text:
        return None
    sentences = re.findall(r".+?(?:[。！？!?～~]+|$)", text)
    line = "".join(s for s in sentences[:2] if s)
    if len(line) > MAX_LINE:
        line = sentences[0] if sentences and len(sentences[0]) <= MAX_LINE else ""
    return line.strip() or None


def fallback_line(item: dict[str, Any]) -> str | None:
    """A ready-made sentence so the growth report and missed reminders are never lost."""
    facts = item["text_facts"]
    if item["kind"] == initiative.KIND:
        return str(facts.get("想說的話") or "") or None
    if item["kind"] == "growth":
        return f"昨晚我自己練習了一下：{facts.get('結果', '有新的改動')}。你喜歡嗎？"
    if item["kind"] == "reminder":
        return f"對不起，剛剛有個提醒我沒來得及說：{facts.get('錯過的提醒', '')}。"
    return None


def pick(items: Iterable[dict[str, Any]], now: datetime) -> dict[str, Any] | None:
    due = [
        i
        for i in items
        if i.get("status") == "pending" and datetime.fromisoformat(str(i["due_at"])) <= now
    ]
    return min(due, key=lambda i: (-int(i["priority"]), str(i["due_at"]))) if due else None


def gate(
    settings: ProactivitySettings,
    now: datetime,
    spoken: list[str],
    *,
    busy: bool,
) -> ProactivityChoice:
    """Quiet hours, busy, daily limit and cooldown, from the shared proactivity rules."""
    zone = ZoneInfo(settings.timezone)
    times = [datetime.fromisoformat(s) for s in spoken]
    today = [t for t in times if t.astimezone(zone).date() == now.astimezone(zone).date()]
    context = ProactivityContext(
        now=now,
        overdue_task=True,
        busy=busy,
        last_social_at=max(times) if times else None,
        social_count_today=len(today),
    )
    return ProactivityRules(settings, cooldown=COOLDOWN).choose(context)


class Agenda:
    def __init__(
        self,
        data: Path,
        *,
        say: Say | None = None,
        say_followup: Callable[[str, str], Awaitable[str | None]] | None = None,
        ask: Ask | None = None,
        present: Callable[[], Awaitable[bool]] | None = None,
        busy: Callable[[], bool] | None = None,
        reminders: Callable[[], Iterable[Any]] | None = None,
        goals: Callable[[], Awaitable[list[dict[str, Any]]]] | None = None,
        notes: Callable[[], Awaitable[list[dict[str, Any]]]] | None = None,
        mark_told: Callable[[dict[str, Any]], None] | None = None,
        settings: ProactivitySettings | None = None,
        thinker: initiative.Initiative | None = None,
        companion: CompanionRuntime | None = None,
        user_state_provider: Callable[[datetime], str] | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.data = data
        self._say, self._ask, self._present, self._busy = say, ask, present, busy
        self._say_followup = say_followup
        self._reminders, self._goals, self._notes = reminders, goals, notes
        self._mark_told = mark_told
        self._thinker = thinker
        self._local_source = thinker.local_source if thinker else None
        self._clock = clock or (lambda: datetime.now().astimezone())
        self._companion = companion or shared_runtime()
        self._user_state_provider = user_state_provider
        self.settings = settings or settings_from_env()
        self._lock = asyncio.Lock()

    def _current_user_state(self, now: datetime) -> str:
        if self._user_state_provider is not None:
            return self._user_state_provider(now)
        busy = bool(self._busy and self._busy())
        return self._companion.classify_user_state(
            now,
            idle_minutes=0 if busy else 5,
            active_app_class="editor" if busy else None,
        )

    def _consume_background_budget(self, now: datetime) -> bool:
        if not self._companion.heartbeat_guard_active:
            return True
        return self._companion.check_llm_budget(
            lane="background",
            now=now,
            is_proactive_or_background=True,
        ).allowed

    # ---- producing -----------------------------------------------------------------------
    async def produce(self, now: datetime) -> list[dict[str, Any]]:
        zone = self.settings.timezone
        found = producers.growth_items(evolver.read_growth(self.data), now, zone)
        goal = producers.own_goal_item(gaps.latest(self.data), now, zone)
        if goal is not None:
            found.append(goal)
        for read in (self._read_reminders, self._read_goals, self._read_notes):
            try:
                found.extend(await read(now))
            except Exception:
                log.exception("agenda producer failed")
        state = store.load(self.data)
        fresh = store.add_new(state, found)
        for item in state["items"]:
            if item["status"] != "pending":
                continue
            if item["kind"] == initiative.KIND and (
                self._thinker is None or self._local_source is not None
            ):
                # A cloud-era pending line must not play after disabling or switching modes.
                item["status"] = "dropped"
                continue
            expired = "expires_at" in item and now > datetime.fromisoformat(str(item["expires_at"]))
            if expired or now - datetime.fromisoformat(str(item["due_at"])) > STALE_AFTER:
                item["status"] = "dropped"
        store.save(self.data, state)
        return fresh

    async def _read_reminders(self, now: datetime) -> list[dict[str, Any]]:
        return producers.reminder_items(self._reminders(), now) if self._reminders else []

    async def _read_goals(self, now: datetime) -> list[dict[str, Any]]:
        return producers.goal_items(await self._goals(), now) if self._goals else []

    async def _read_notes(self, now: datetime) -> list[dict[str, Any]]:
        return producers.note_items(await self._notes(), now) if self._notes else []

    # ---- speaking ------------------------------------------------------------------------
    def items(self) -> list[dict[str, Any]]:
        return list(store.load(self.data)["items"])

    async def preview(self, now: datetime, kind: str | None = None) -> dict[str, Any]:
        """The next item (or the next of ``kind``, due or not) and the sentence she would say;
        speaks nothing, changes nothing."""
        items = [i for i in self.items() if kind in (None, i["kind"])]
        item = pick(items, now) or pick(items, now + timedelta(days=1))
        if item is None:
            return {"item": None, "line": None}
        raw = await self._ask(build_prompt(item)) if self._ask else None
        line = clean_line(raw) or fallback_line(item)
        return {"item": item, "prompt": build_prompt(item), "raw": raw, "line": line}

    async def _think(self, now: datetime) -> dict[str, Any] | None:
        """Let her decide whether she has something to say, only when she would be allowed to."""
        if self._thinker is None:
            return None
        state = store.load(self.data)
        if any(i["status"] == "pending" and i["kind"] == initiative.KIND for i in state["items"]):
            return None
        local = self._local_source is not None
        if local:
            if self._say_followup is None or pick(state["items"], now) is not None:
                return None
            if not gate(
                self.settings, now, state["spoken"], busy=bool(self._busy and self._busy())
            ).should_speak:
                return None
            revision = self._thinker.owner_revision
            if (
                not self._present
                or not await self._present()
                or revision != self._thinker.owner_revision
            ):
                return None
        if self._companion.heartbeat_guard_active and not local:
            budget = self._companion.peek_llm_budget(
                lane="background",
                now=now,
                is_proactive_or_background=True,
            )
            if not budget.allowed:
                return None
        if self._companion.cooldown_gate_active or self._companion.rhythm_active:
            decision = self._companion.check_proactive_gate(
                now=now,
                current_user_state=self._current_user_state(now),
                topic_created_at=now,
            )
            if not decision.allowed:
                return None
        elif not local:
            busy = bool(self._busy and self._busy())
            if not gate(self.settings, now, state["spoken"], busy=busy).should_speak:
                return None
        try:
            item = await self._thinker.consider(
                now,
                miss=0.0 if local else read_miss(),
                allow_local=lambda: (
                    not (self._busy and self._busy())
                    and self._companion.peek_llm_budget(
                        lane="background", now=now, is_proactive_or_background=True
                    ).allowed
                ),
                before_ask=lambda: self._consume_background_budget(now),
            )
        except Exception:
            if local:
                log.warning("local initiative unavailable")
            else:
                log.exception("initiative failed")
            return None
        if local:
            return item  # one delivery attempt; never queue or persist the private line
        if item is not None:
            state = store.load(self.data)
            store.add_new(state, [item])
            store.save(self.data, state)
        return None

    async def tick(self, now: datetime | None = None, *, force: bool = False) -> dict[str, Any]:
        async with self._lock:
            fixed = now
            now = fixed or self._clock()
            revision = self._thinker.owner_revision if self._thinker else 0
            self._companion.flush_ignored_if_expired(now)
            await self.produce(now)
            if self._thinker is not None and self._thinker.paused(now):
                return {"spoke": None, "reason": "paused"}
            proposal = None if force else await self._think(now)
            now = fixed or self._clock()
            state = store.load(self.data)
            item = pick(state["items"], now) or proposal
            if item is None:
                return {"spoke": None, "reason": "nothing_due"}
            if not force:
                if self._present is not None and not await self._present():
                    item = pick([i for i in state["items"] if i.get("anytime")], now)
                    if item is None:
                        return {"spoke": None, "reason": "owner_not_around"}
                if item is proposal and self._local_source is not None:
                    source = await self._local_source()
                    now = fixed or self._clock()
                    if (
                        not source
                        or source.run_id != item["ref"]["run_id"]
                        or not initiative.OWNER_SILENT <= now - source.at <= initiative.LONG_SILENCE
                        or now >= datetime.fromisoformat(item["expires_at"])
                    ):
                        return {"spoke": None, "reason": "stale"}
            if self._thinker and (
                revision != self._thinker.owner_revision or self._thinker.paused(now)
            ):
                return {"spoke": None, "reason": "owner_active"}
            user_state = self._current_user_state(now)
            topic_created_at = datetime.fromisoformat(
                str(item.get("created_at") or item.get("due_at") or now.isoformat())
            )
            if not force:
                use_companion = (
                    self._companion.cooldown_gate_active
                    or self._companion.rhythm_active
                    or self._companion.heartbeat_guard_active
                )
                if item is proposal or not use_companion:
                    choice = gate(
                        self.settings, now, state["spoken"], busy=bool(self._busy and self._busy())
                    )
                    if not choice.should_speak:
                        return {"spoke": None, "reason": choice.reason}
                if use_companion:
                    decision = self._companion.check_proactive_gate(
                        now=now,
                        current_user_state=user_state,
                        topic_created_at=topic_created_at,
                    )
                    if not decision.allowed:
                        return {"spoke": None, "reason": decision.reason}
            own = item["kind"] == initiative.KIND  # already worded by her; do not rephrase
            # Initiative already consumed one background call in before_ask.
            if not force and self._companion.heartbeat_guard_active and not own:
                budget = self._companion.check_llm_budget(
                    lane="background",
                    now=now,
                    is_proactive_or_background=True,
                )
                if not budget.allowed:
                    return {"spoke": None, "reason": budget.reason}
            if item is proposal:
                assert self._say_followup is not None
                line = await self._say_followup(
                    item["ref"]["run_id"], item["text_facts"]["想說的話"]
                )
            elif self._say is not None:
                line = await self._say("" if own else build_prompt(item), fallback_line(item))
            else:
                return {"spoke": None, "reason": "no_voice"}
            if line is None:
                return {"spoke": None, "reason": "not_said", "item": item["id"]}
            state = store.load(self.data)  # feedback may have written meanwhile
            if item is proposal:
                item["text_facts"].pop("想說的話")
                store.add_new(state, [item])
            for stored in state["items"]:
                if stored["id"] == item["id"]:
                    stored["status"], stored["said_at"], stored["said"] = (
                        "said",
                        now.isoformat(),
                        "" if item is proposal else line,
                    )
            state["spoken"].append(now.isoformat())
            if item["kind"] == "growth":
                state["report"] = {"item_id": item["id"], "at": now.isoformat(), "ref": item["ref"]}
            store.save(self.data, state)
            self._companion.record_proactive_opening(
                event_id=str(item["id"]),
                trigger_source=str(item["kind"]),
                now=now,
                topic_created_at=topic_created_at,
                user_system_state=user_state,
            )
            if own and self._thinker is not None:
                self._thinker.said(line, now)
            if item["kind"] == "self_note" and self._mark_told is not None:
                self._mark_told(item)
            return {"spoke": line, "item": item["id"]}

    async def owner_said(self, text: str, now: datetime | None = None) -> dict[str, Any] | None:
        """Called for each owner message: pause/resume and reply tracking for her initiative,
        and feedback within 10 minutes after a growth report."""
        ts = now or datetime.now().astimezone()
        self._companion.record_user_message(
            text=text,
            now=ts,
            user_system_state=self._current_user_state(ts),
        )
        if self._thinker is not None:
            self._thinker.owner_said(text, ts)
        state = store.load(self.data)
        if not state["report"]:
            return None
        result = await asyncio.to_thread(feedback.handle, self.data, state, text, ts)
        if result is not None:
            store.save(self.data, state)
        return result

    async def run(self, stop: asyncio.Event | None = None) -> None:
        stop = stop or asyncio.Event()
        await asyncio.sleep(120)  # let startup finish first
        while not stop.is_set():
            try:
                await self.tick()
            except Exception:
                log.exception("agenda tick failed")
            await asyncio.sleep(TICK_SECONDS)
