"""A read-only, one-shot brain call for her own initiative: no saved session, no writes."""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path

from siro.brain.runner import BrainRunner

READ_TOOLS = "Read,Glob,Grep"
BLOCKED_TOOLS = "Bash,Write,Edit,NotebookEdit,WebSearch,WebFetch,Agent"
MAX_TURNS = 8
TIMEOUT = 120.0


class ThinkRunner(BrainRunner):
    """Shares the brain workspace but never resumes or overwrites the main brain's session."""

    def __init__(
        self,
        root: Path,
        data_dir: Path,
        env: Mapping[str, str] | None = None,
        *,
        model: str = "haiku",
        binary: Path | None = None,
    ) -> None:
        values = dict(os.environ if env is None else env)
        values["SIRO_BRAIN_MODEL"] = model
        super().__init__(root, data_dir, values, binary=binary)

    def _session(self) -> tuple[str, int]:
        return "", 0

    def _save_session(self, session_id: str, turns: int) -> None:
        return None

    def _drop_session(self) -> None:
        return None

    def _argv(self, binary: Path, session_id: str, *, model: str | None = None) -> list[str]:
        return [
            str(binary),
            "-p",
            "--model",
            model or self._model,
            "--output-format",
            "json",
            "--allowedTools",
            READ_TOOLS,
            "--disallowedTools",
            BLOCKED_TOOLS,
            "--strict-mcp-config",
            "--no-session-persistence",
            "--max-turns",
            str(MAX_TURNS),
        ]

    async def ask(self, prompt: str) -> str | None:
        result = await self.run(prompt, timeout=TIMEOUT)
        return result.text if result.ok else None
