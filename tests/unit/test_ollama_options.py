"""Unified Ollama keep_alive, num_gpu, and num_ctx helpers and caller forwarding."""

from __future__ import annotations

import json

import httpx
import pytest

from siro.adapters.models import ollama_options
from siro.adapters.models.ollama_embeddings import OllamaEmbedder
from siro.ports.embeddings import EmbeddingProfile


def test_keep_alive_precedence_and_validation() -> None:
    assert ollama_options.keep_alive({}) == "30m"
    assert ollama_options.keep_alive({"SIRO_OLLAMA_KEEP_ALIVE": "45m"}) == "45m"
    assert (
        ollama_options.keep_alive(
            {"SIRO_OLLAMA_KEEP_ALIVE": "45m", "SIRO_OLLAMA_EMBED_KEEP_ALIVE": "0"},
            override="SIRO_OLLAMA_EMBED_KEEP_ALIVE",
        )
        == "0"
    )
    assert (
        ollama_options.keep_alive(
            {"SIRO_OLLAMA_KEEP_ALIVE": "45m"},
            default="5m",
            override="SIRO_OLLAMA_EMBED_KEEP_ALIVE",
        )
        == "45m"
    )
    with pytest.raises(ValueError, match="keep_alive"):
        ollama_options.keep_alive({"SIRO_OLLAMA_KEEP_ALIVE": "forever"})


def test_gpu_layers_precedence_and_validation() -> None:
    env = {"SIRO_OLLAMA_MODEL": "gemma4:e4b", "SIRO_OLLAMA_GPU_LAYERS": "42"}
    assert ollama_options.gpu_layers(env, "gemma4:e4b") == 42
    assert ollama_options.gpu_layers(env, "other:model") is None
    cpu = {"SIRO_OLLAMA_MODEL": "gemma4:e4b", "SIRO_OLLAMA_GPU_LAYERS": "0"}
    assert ollama_options.gpu_layers(cpu, "gemma4:e4b") == 0
    assert ollama_options.gpu_layers(cpu, "qwen3-embedding:0.6b") == 0
    assert ollama_options.gpu_layers(cpu, "qwen3:4b-instruct") == 0
    assert ollama_options.gpu_layers(cpu, "tool-decision:latest") == 0
    assert (
        ollama_options.gpu_layers(
            {**cpu, "SIRO_OLLAMA_EMBED_GPU_LAYERS": "8"},
            "qwen3-embedding:0.6b",
            override="SIRO_OLLAMA_EMBED_GPU_LAYERS",
        )
        == 8
    )
    assert (
        ollama_options.gpu_layers(
            {**env, "SIRO_OLLAMA_EMBED_GPU_LAYERS": "0"},
            "qwen3-embedding:0.6b",
            override="SIRO_OLLAMA_EMBED_GPU_LAYERS",
        )
        == 0
    )
    with pytest.raises(ValueError, match="GPU layers"):
        ollama_options.gpu_layers(
            {"SIRO_OLLAMA_MODEL": "gemma4:e4b", "SIRO_OLLAMA_GPU_LAYERS": "999"},
            "gemma4:e4b",
        )


def test_context_length_reuses_chat_context_when_sufficient() -> None:
    env = {"SIRO_OLLAMA_MODEL": "gemma4:e4b", "SIRO_OLLAMA_CONTEXT_LENGTH": "8192"}
    assert ollama_options.context_length(env, "gemma4:e4b", 4096) == 8192
    assert ollama_options.context_length(env, "gemma4:e4b", 16384) == 16384
    assert ollama_options.context_length(env, "other:model", 4096) == 4096


@pytest.mark.asyncio
async def test_embedder_forwards_keep_alive_and_gpu_layers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile = EmbeddingProfile("qwen3-embedding:0.6b", "a" * 64, 32)
    monkeypatch.setenv("SIRO_OLLAMA_KEEP_ALIVE", "30m")
    monkeypatch.setenv("SIRO_OLLAMA_EMBED_KEEP_ALIVE", "0")
    monkeypatch.setenv("SIRO_OLLAMA_EMBED_GPU_LAYERS", "0")
    captured: list[dict[str, object]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/tags":
            return httpx.Response(
                200, json={"models": [{"name": profile.model, "digest": profile.digest}]}
            )
        captured.append(json.loads(request.content))
        return httpx.Response(200, json={"model": profile.model, "embeddings": [[1.0] * 32]})

    embedder = OllamaEmbedder(profile, transport=httpx.MockTransport(handle))
    await embedder.embed(("合成記憶",), query=False)
    assert len(captured) == 1
    assert captured[0]["keep_alive"] == "0"
    assert captured[0]["options"] == {"num_gpu": 0}


@pytest.mark.asyncio
async def test_embedder_honors_host_cpu_gpu_layers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile = EmbeddingProfile("qwen3-embedding:0.6b", "a" * 64, 32)
    monkeypatch.setenv("SIRO_OLLAMA_MODEL", "gemma4:e4b")
    monkeypatch.setenv("SIRO_OLLAMA_GPU_LAYERS", "0")
    monkeypatch.delenv("SIRO_OLLAMA_EMBED_GPU_LAYERS", raising=False)
    captured: list[dict[str, object]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/tags":
            return httpx.Response(
                200, json={"models": [{"name": profile.model, "digest": profile.digest}]}
            )
        captured.append(json.loads(request.content))
        return httpx.Response(200, json={"model": profile.model, "embeddings": [[1.0] * 32]})

    embedder = OllamaEmbedder(profile, transport=httpx.MockTransport(handle))
    await embedder.embed(("合成記憶",), query=False)
    assert captured[0]["options"] == {"num_gpu": 0}
