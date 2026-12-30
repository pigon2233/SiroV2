# ruff: noqa: RUF001
"""Resident claude CLI session: one task at a time, resumable, usage-limit cooldown."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import signal
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from siro.adapters.models.router import ClaudeBudget, shared_claude_budget_from_env
from siro.brain import workspace
from siro.brain.tasks_db import record_global_usage
from siro.brain.telemetry import TELEMETRY
from siro.services.tools.claude import claude_binary
from siro.services.tools.execution import restricted_environment

log = logging.getLogger(__name__)

ALLOWED_TOOLS = "Bash,Read,Write,Edit,Glob,Grep,WebSearch,WebFetch"
DENIED_TOOLS = (
    "Bash(git push:*)",
    "Bash(rm -rf:*)",
    "Bash(rm -r:*)",
    "Bash(rm -fr:*)",
    "Bash(rmdir /s:*)",
    "Bash(del /s:*)",
    "Bash(Remove-Item:*)",
    "Bash(git reset --hard:*)",
    "Bash(git clean:*)",
    "Bash(format:*)",
    "Bash(shutdown:*)",
    "Bash(mkfs:*)",
)
RUN_LOG = "brain-runs.jsonl"
NEEDS_OWNER = re.compile(r"^\s*NEEDS_OWNER\s*[:：]\s*(.+)", re.S)
LIMIT = re.compile(
    r"usage limit|rate.?limit|too many requests|\b429\b|overloaded|\b529\b|quota|limit reached",
    re.I,
)
_RESET_EPOCH = re.compile(r"\|\s*(\d{10})\b")
_RESET_CLOCK = re.compile(
    r"resets?\s+(?:at\s+)?(?:([A-Z][a-z]{2})[a-z]*\s+(\d{1,2}),?\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)?",
    re.I,
)
_TASK_PREFIX = re.compile(r"^\[[^\]]*\]\s*(?:主人透過 SIRO 交辦[:：]\s*)?")
_STREAM_LIMIT = 16 * 1024 * 1024
BACKOFF = (15 * 60, 30 * 60, 60 * 60, 2 * 3600, 4 * 3600)


@dataclass(slots=True)
class BrainResult:
    kind: str  # done | needs_owner | unavailable | limit | error
    text: str = ""
    question: str = ""
    duration: float = 0.0
    cost_usd: float | None = None
    turns: int | None = None
    session_id: str = ""
    detail: str = ""
    usage: dict[str, object] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.kind in {"done", "needs_owner"}


def parse_reset(text: str, now: datetime) -> float | None:
    """Seconds until the limit resets, when the CLI message says when."""
    if match := _RESET_EPOCH.search(text):
        return max(0.0, int(match.group(1)) - now.timestamp())
    if match := _RESET_CLOCK.search(text):
        month, day, hour_text, minute_text, meridiem = match.groups()
        hour, minute = int(hour_text), int(minute_text or 0)
        if meridiem:
            hour = hour % 12 + (12 if meridiem.lower() == "pm" else 0)
        if hour > 23 or minute > 59:
            return None
        target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if month:  # "resets Dec 15, 5am": a weekly limit names the day
            try:
                target = target.replace(month=datetime.strptime(month, "%b").month, day=int(day))
            except ValueError:
                return None
            if target < now - timedelta(days=1):
                target = target.replace(year=now.year + 1)
            return max(0.0, (target - now).total_seconds())
        if target <= now:
            target += timedelta(days=1)
        return (target - now).total_seconds()
    return None


class BrainRunner:
    def __init__(
        self,
        root: Path,
        data_dir: Path,
        env: Mapping[str, str] | None = None,
        *,
        binary: Path | None = None,
        clock: Callable[[], float] = time.time,
        slot: int = 0,
    ) -> None:
        values = os.environ if env is None else env
        self.root = root
        # Each parallel worker keeps its own resumable session and its own dashboard row.
        self._session_file = ".session" if slot == 0 else f".session-{slot + 1}"
        self.source = "worker" if slot == 0 else f"worker{slot + 1}"
        TELEMETRY.register(self.source)
        self._data_dir = data_dir
        self._log_path = data_dir / RUN_LOG
        self._binary = binary
        self._clock = clock
        self._budget_env = dict(values)
        self._model = values.get("SIRO_BRAIN_MODEL") or "sonnet"
        self._max_turns = int(values.get("SIRO_BRAIN_MAX_TURNS", "30"))
        self._timeout = float(values.get("SIRO_BRAIN_TIMEOUT", "600"))
        self._session_max = int(values.get("SIRO_BRAIN_SESSION_MAX_TURNS", "40"))
        self._skip_permissions = values.get("SIRO_BRAIN_SKIP_PERMISSIONS", "0") == "1"
        self._environment = restricted_environment(("SIRO_CLAUDE_BIN", "CLAUDE_CONFIG_DIR"))
        self._lock = asyncio.Lock()
        self.cooldown_until: float = 0.0
        self._strikes = 0
        self.last_run: dict[str, object] | None = None

    # ---- state ----

    @property
    def binary(self) -> Path | None:
        return self._binary or claude_binary()

    @property
    def environment(self) -> dict[str, str]:
        return self._environment

    @property
    def busy(self) -> bool:
        return self._lock.locked()

    def _budget(self) -> ClaudeBudget:
        return shared_claude_budget_from_env(self._budget_env, data_dir=self._data_dir)

    def available(self) -> bool:
        binary = self.binary
        if binary is None or not binary.is_file() or self._clock() < self.cooldown_until:
            return False
        return self._budget().peek().allowed

    def status(self) -> dict[str, object]:
        return {
            "available": self.available(),
            "cooldown_until": datetime.fromtimestamp(self.cooldown_until).astimezone().isoformat()
            if self.cooldown_until > self._clock()
            else None,
            "busy": self.busy,
            "last_run": self.last_run,
            "model": self._model,
        }

    def _state_path(self, name: str) -> Path:
        return self.root / name

    def _session(self) -> tuple[str, int]:
        try:
            data = json.loads(self._state_path(self._session_file).read_text(encoding="utf-8"))
            return str(data["session_id"]), int(data.get("turns", 0))
        except (OSError, ValueError, KeyError, TypeError):
            return "", 0

    def _save_session(self, session_id: str, turns: int) -> None:
        try:
            self._state_path(self._session_file).write_text(
                json.dumps({"session_id": session_id, "turns": turns}), encoding="utf-8"
            )
        except OSError:
            log.warning("brain session state not saved")

    def _drop_session(self) -> None:
        self._state_path(self._session_file).unlink(missing_ok=True)

    # ---- running ----

    async def run(
        self,
        task: str,
        *,
        timeout: float | None = None,
        resume_session_id: str | None = None,
        model: str | None = None,
        on_session_id: Callable[[str], None] | None = None,
    ) -> BrainResult:
        """Run one task (one at a time). Never raises; failures come back as a result kind."""
        async with self._lock:
            TELEMETRY.state(self.source, "working", _TASK_PREFIX.sub("", task, count=1))
            try:
                return await self._run(
                    task,
                    timeout or self._timeout,
                    resume_session_id=resume_session_id,
                    model=model,
                    on_session_id=on_session_id,
                )
            finally:
                TELEMETRY.state(self.source, "idle")

    async def _run(
        self,
        task: str,
        timeout: float,
        *,
        resume_session_id: str | None = None,
        model: str | None = None,
        on_session_id: Callable[[str], None] | None = None,
    ) -> BrainResult:
        started = self._clock()
        binary = self.binary
        if binary is None or not binary.is_file():
            return self._finish(task, started, BrainResult("unavailable", detail="claude missing"))
        if self._clock() < self.cooldown_until:
            return self._finish(task, started, BrainResult("limit", detail="cooldown"))
        reserved = await self._budget().try_reserve()
        if not reserved.allowed:
            return self._finish(task, started, BrainResult("limit", detail=reserved.reason))

        explicit_resume = bool(resume_session_id)
        if explicit_resume and resume_session_id is not None:
            session_id, turns = resume_session_id, 0
        else:
            session_id, turns = self._session()
            if session_id and turns >= self._session_max:
                await self._summarize(binary, session_id, timeout)
                self._drop_session()
                session_id, turns = "", 0

        result = await self._call(
            binary,
            task,
            session_id,
            timeout,
            model=model,
            on_session_id=on_session_id,
        )
        if result.kind == "error" and session_id and "No conversation found" in result.detail:
            if not explicit_resume:
                self._drop_session()  # the saved session is gone: start fresh once
            session_id, turns = "", 0
            result = await self._call(
                binary,
                task,
                "",
                timeout,
                model=model,
                on_session_id=on_session_id,
            )
        if not explicit_resume and result.session_id and result.ok:
            self._save_session(result.session_id, turns + 1)
        if result.kind == "limit":
            self.enter_cooldown(result.detail)
            until = datetime.fromtimestamp(self.cooldown_until).astimezone()
            await self._budget().note_rate_limit(until)
        elif result.ok:
            self._strikes = 0
        return self._finish(task, started, result, model=model or self._model)

    async def _summarize(self, binary: Path, session_id: str, timeout: float) -> None:
        stamp = datetime.fromtimestamp(self._clock()).astimezone()
        target = f"memory/{stamp:%Y-%m-%d}.md"
        prompt = (
            "（系統）這個對話即將結束換新的。請把目前為止重要的事實、進度、未完成事項"
            f"精簡追加到 {target}（沒有就建立），並把值得長期記住的更新進 MEMORY.md。"
            "完成後只回覆 OK。"
        )
        await self._call(binary, prompt, session_id, min(timeout, 180.0))

    def enter_cooldown(self, message: str) -> None:
        now = datetime.fromtimestamp(self._clock()).astimezone()
        wait = parse_reset(message, now)
        if wait is None:
            wait = BACKOFF[min(self._strikes, len(BACKOFF) - 1)]
        self._strikes += 1
        self.cooldown_until = self._clock() + wait + 30

    def _argv(self, binary: Path, session_id: str, *, model: str | None = None) -> list[str]:
        argv = [
            str(binary),
            "-p",
            "--model",
            model or self._model,
            "--output-format",
            "stream-json",
            "--verbose",
        ]
        if self._skip_permissions:
            argv.append("--dangerously-skip-permissions")
        else:
            argv += [
                "--permission-mode",
                "acceptEdits",
                "--allowedTools",
                ALLOWED_TOOLS,
                "--disallowedTools",
                ",".join(DENIED_TOOLS),
            ]
        argv += ["--max-turns", str(self._max_turns)]
        if session_id:
            argv += ["--resume", session_id]
        return argv

    async def _call(
        self,
        binary: Path,
        prompt: str,
        session_id: str,
        timeout: float,
        *,
        model: str | None = None,
        on_session_id: Callable[[str], None] | None = None,
    ) -> BrainResult:
        argv = self._argv(binary, session_id, model=model)
        try:
            process = await asyncio.create_subprocess_exec(
                *argv,
                cwd=str(self.root),
                env=self._environment,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=_STREAM_LIMIT,  # one stream-json line can carry a whole file
                start_new_session=os.name != "nt",
            )
        except OSError as error:
            return BrainResult("unavailable", detail=f"cannot start: {error}")
        try:
            out, err = await asyncio.wait_for(
                self._stream(process, prompt, self.source, on_session_id=on_session_id),
                timeout=timeout,
            )
        except TimeoutError:
            await self._kill_process(process)
            return BrainResult("error", detail="timeout")
        except asyncio.CancelledError:
            await self._kill_process(process)
            raise
        finally:
            TELEMETRY.clear(self.source)
        stdout = out.decode("utf-8", "replace")
        stderr = err.decode("utf-8", "replace")
        return self.parse(_result_line(stdout), stderr, process.returncode)

    @staticmethod
    async def _kill_process(process: asyncio.subprocess.Process) -> None:
        if process.returncode is not None:
            return
        if os.name != "nt":
            with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                os.killpg(process.pid, signal.SIGKILL)
        with contextlib.suppress(ProcessLookupError):
            process.kill()
        with contextlib.suppress(Exception):
            await process.wait()

    @staticmethod
    async def _stream(
        process: asyncio.subprocess.Process,
        prompt: str,
        source: str,
        *,
        on_session_id: Callable[[str], None] | None = None,
    ) -> tuple[bytes, bytes]:
        """Feed the prompt, read stdout line by line for the dashboard, keep everything."""
        assert process.stdin is not None and process.stdout is not None
        assert process.stderr is not None
        errors = asyncio.ensure_future(process.stderr.read())
        reported_session = ""
        try:
            with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                process.stdin.write(prompt.encode("utf-8"))
                await process.stdin.drain()
                process.stdin.close()
            lines: list[bytes] = []
            while line := await process.stdout.readline():
                lines.append(line)
                with contextlib.suppress(ValueError):
                    event = json.loads(line)
                    if isinstance(event, dict):
                        TELEMETRY.observe(source, event)
                        if on_session_id is not None:
                            sid = event.get("session_id")
                            if isinstance(sid, str) and sid and sid != reported_session:
                                reported_session = sid
                                with contextlib.suppress(Exception):
                                    on_session_id(sid)
            await process.wait()
            return b"".join(lines), await errors
        finally:
            errors.cancel()

    @staticmethod
    def parse(stdout: str, stderr: str, returncode: int | None) -> BrainResult:
        payload: dict[str, object] = {}
        try:
            parsed = json.loads(stdout)
            if isinstance(parsed, dict):
                payload = parsed
        except ValueError:
            pass
        text = str(payload.get("result") or "").strip()
        combined = "\n".join(filter(None, (text, stderr, stdout if not payload else "")))
        usage = payload.get("usage")
        cost = payload.get("total_cost_usd")
        session_id = str(payload.get("session_id") or "")
        cost_usd = float(cost) if isinstance(cost, int | float) else None
        raw_turns = payload.get("num_turns")
        turns = raw_turns if isinstance(raw_turns, int) else None
        usage_dict: dict[str, object] = usage if isinstance(usage, dict) else {}

        def _make(
            kind: str, *, text: str = "", detail: str = "", question: str = ""
        ) -> BrainResult:
            return BrainResult(
                kind,
                text=text,
                detail=detail,
                question=question,
                session_id=session_id,
                cost_usd=cost_usd,
                turns=turns,
                usage=usage_dict,
            )

        failed = returncode != 0 or payload.get("is_error") is True or not payload
        if failed:
            if LIMIT.search(combined) or payload.get("api_error_status") in {429, 529}:
                return _make("limit", detail=combined[:500])
            return _make("error", detail=combined[:500] or f"exit {returncode}")
        if payload.get("subtype") == "error_max_turns" or not text:
            return _make("error", detail="no final answer (max turns?)")
        if match := NEEDS_OWNER.match(text):
            return _make("needs_owner", text=text, question=match.group(1).strip())
        return _make("done", text=text)

    def _finish(
        self, task: str, started: float, result: BrainResult, *, model: str | None = None
    ) -> BrainResult:
        used_model = model or self._model
        result.duration = round(self._clock() - started, 2)
        if result.usage or result.cost_usd is not None:
            record_global_usage(
                self.source,
                used_model,
                dict(result.usage),
                result.cost_usd,
            )
        record = {
            "at": datetime.fromtimestamp(started).astimezone().isoformat(timespec="seconds"),
            "task": task[:200],
            "kind": result.kind,
            "ok": result.ok,
            "duration_s": result.duration,
            "cost_usd": result.cost_usd,
            "turns": result.turns,
            "session_id": result.session_id,
            "detail": result.detail[:200],
            "usage": {k: v for k, v in result.usage.items() if isinstance(v, int | float)},
        }
        self.last_run = {k: record[k] for k in ("at", "kind", "ok", "duration_s")}
        try:
            self._log_path.parent.mkdir(parents=True, exist_ok=True)
            with self._log_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        except OSError:
            log.warning("brain run log unavailable")
        return result


def _result_line(stdout: str) -> str:
    """The final `result` event of a stream-json run; the whole output if there is none."""
    for line in reversed(stdout.splitlines()):
        with contextlib.suppress(ValueError):
            event = json.loads(line)
            if isinstance(event, dict) and event.get("type") == "result":
                return line
    return stdout


def seed_workspace(root: Path, env: Mapping[str, str] | None = None) -> Path:
    from siro.host import hands_binary_path, hands_enabled

    hands_binary = hands_binary_path(env) if hands_enabled(env) else None
    return workspace.seed(root, hands_binary)
