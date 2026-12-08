from __future__ import annotations

import os
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from siro.ports.models import CancellationToken, ModelChunk, ModelRequest

REPO_ROOT = Path(__file__).resolve().parents[2]


class _StubModel:
    name = "synthetic-laptop"

    async def stream(
        self, request: ModelRequest, cancellation: CancellationToken
    ) -> AsyncIterator[ModelChunk]:
        yield ModelChunk("text", "ok")


def _load_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.lstrip().startswith("#") or "=" not in line:
            continue
        key, value = line.removeprefix("export ").split("=", 1)
        values[key.strip()] = value.strip().strip("\"'")
    return values


def test_laptop_profile_starts_gateway_ready_without_windows_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import uvicorn

    from siro.services.presentation import gateway

    for key in tuple(os.environ):
        if key.startswith("SIRO_") or key in {"GROQ_API_KEY", "WSL_DISTRO_NAME"}:
            monkeypatch.delenv(key)

    laptop_env = _load_env_file(REPO_ROOT / "config" / "hosts" / "laptop.env")
    for key, value in laptop_env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("SIRO_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("SIRO_RUNTIME_PROFILE", "candidate")
    monkeypatch.setenv("SIRO_OLLAMA_MODEL", "synthetic")
    monkeypatch.setenv("SIRO_WORKSPACE_ENABLED", "0")
    monkeypatch.setenv("SIRO_CONTEXT_SUMMARY_ENABLED", "0")
    monkeypatch.setenv("SIRO_MEMORY_ORGANIZATION_ENABLED", "0")

    monkeypatch.setattr("siro.adapters.models.ollama.OllamaAdapter", lambda *a, **k: _StubModel())
    captured: dict[str, Any] = {}

    def _capture(app: Any, **kwargs: Any) -> None:
        captured["app"] = app

    monkeypatch.setattr(uvicorn, "run", _capture)
    gateway.main()

    with TestClient(captured["app"]) as client:
        ready = client.get("/health/ready")
        assert ready.status_code == 200
        assert ready.json() == {"state": "healthy"}

        session = client.post("/v1/session", headers={"origin": "http://127.0.0.1:8000"})
        headers = {"authorization": "Bearer " + session.json()["token"]}

        runtime = client.get("/v1/runtime", headers=headers)
        assert runtime.status_code == 200
        payload = runtime.json()
        caps = payload["host_capabilities"]
        assert caps["host"] == "laptop"
        assert caps["hands"]["status"] == "unavailable"
        assert caps["powershell_context"]["status"] == "unavailable"
        tool_names = {item["name"] for item in payload["tools"]}
        assert "computer.use" not in tool_names

        work_ctx = client.get("/v1/work-context", headers=headers)
        assert work_ctx.status_code == 200
        assert work_ctx.json()["providers"] is False
