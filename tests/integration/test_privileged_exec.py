"""D84: computer.execute runs `sudo -n` only when SIRO_PRIVILEGED_EXEC=1. sudo is never run here."""

from __future__ import annotations

import json
import os
from collections.abc import AsyncIterator
from pathlib import Path

import pytest


def _turn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, argv: list[str], flag: str | None):
    import uvicorn
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from siro.adapters.models import ollama
    from siro.ports.models import CancellationToken, ModelChunk, ModelRequest, ToolCall
    from siro.services.presentation.gateway import main
    from siro.services.tools import execution

    class Model:
        name = "synthetic-main-provider"

        def __init__(self) -> None:
            self.requests: list[ModelRequest] = []

        async def stream(
            self, request: ModelRequest, cancellation: CancellationToken
        ) -> AsyncIterator[ModelChunk]:
            self.requests.append(request)
            if len(self.requests) == 1:
                yield ModelChunk(
                    "tool_request",
                    tool_call=ToolCall("c1", "computer.execute", {"argv": argv}),
                )
            else:
                yield ModelChunk("text", "done")
            yield ModelChunk("finished")

    seen: list[tuple[str, ...]] = []

    async def fake_bounded(argv: tuple[str, ...], **_kwargs: object) -> dict[str, object]:
        seen.append(tuple(argv))
        return {"argv": list(argv), "returncode": 0, "stdout": "root\n", "stderr": ""}

    monkeypatch.setattr(execution, "execute_bounded_argv", fake_bounded)
    model = Model()
    for name in tuple(os.environ):
        if name.startswith("SIRO_") or name == "GROQ_API_KEY":
            monkeypatch.delenv(name)
    monkeypatch.setenv("SIRO_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SIRO_CONTEXT_TOKEN_BUDGET_ENABLED", "0")
    monkeypatch.setenv("SIRO_OLLAMA_MODEL", "synthetic")
    monkeypatch.setenv("SIRO_RUNTIME_PROFILE", "candidate")
    if flag is not None:
        monkeypatch.setenv("SIRO_PRIVILEGED_EXEC", flag)
    monkeypatch.setattr(ollama, "OllamaAdapter", lambda **kwargs: model)

    def run(app: FastAPI, **kwargs: object) -> None:
        with TestClient(app) as client:
            token = client.post("/v1/session", headers={"origin": "http://127.0.0.1:8000"}).json()[
                "token"
            ]
            response = client.post(
                "/v1/conversations/main/turns",
                headers={"Authorization": f"Bearer {token}"},
                json={"text": "run privileged check"},
            )
            assert response.status_code == 200

    monkeypatch.setattr(uvicorn, "run", run)
    main()
    assert len(model.requests) == 2
    return seen, model.requests[1].messages[-1].content


@pytest.mark.parametrize("flag", [None, "0"])
def test_sudo_is_refused_by_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flag) -> None:
    seen, observation = _turn(tmp_path, monkeypatch, ["sudo", "whoami"], flag)
    assert seen == []
    assert "PermissionError" in observation


def test_sudo_runs_non_interactive_when_opted_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen, observation = _turn(tmp_path, monkeypatch, ["sudo", "whoami"], "1")
    assert seen == [("sudo", "-n", "whoami")]
    assert json.loads(observation)["stdout"] == "root\n"


def test_opt_in_keeps_explicit_n_and_still_refuses_other_elevators(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen, _ = _turn(tmp_path, monkeypatch, ["sudo", "-n", "id"], "1")
    assert seen == [("sudo", "-n", "id")]
    seen, observation = _turn(tmp_path / "b", monkeypatch, ["pkexec", "id"], "1")
    assert seen == [] and "PermissionError" in observation
