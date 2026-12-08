from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

import pytest

from siro import host
from siro.brain import workspace
from siro.brain.runner import BrainRunner, seed_workspace
from siro.services.context import windows_providers
from siro.services.hands import tool as hands_tool

REPO_ROOT = Path(__file__).resolve().parents[2]


def _load_launcher_module() -> Any:
    spec = importlib.util.spec_from_file_location(
        "launch_companion_under_test", REPO_ROOT / "scripts" / "launch_companion.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_host_env_files_exist_and_load_with_precedence(tmp_path: Path) -> None:
    launcher = _load_launcher_module()
    hosts_dir = tmp_path / "config" / "hosts"
    hosts_dir.mkdir(parents=True)
    for name in ("windows.env", "laptop.env"):
        src = REPO_ROOT / "config" / "hosts" / name
        assert src.is_file(), f"missing {src}"
        (hosts_dir / name).write_text(src.read_text(encoding="utf-8"), encoding="utf-8")

    # Unset SIRO_HOST reads only .env.local, preserving existing Windows behaviour.
    (tmp_path / ".env.local").write_text("SIRO_OLLAMA_MODEL=qwen3:4b\n", encoding="utf-8")
    env_default: dict[str, str] = {}
    assert launcher.load_host_env(tmp_path, env_default) is None
    assert env_default == {"SIRO_OLLAMA_MODEL": "qwen3:4b"}

    # SIRO_HOST=laptop loads laptop.env defaults; process env and .env.local win over host defaults.
    (tmp_path / ".env.local").write_text(
        "SIRO_HOST=laptop\nSIRO_CHAT_ROUTE=groq\n", encoding="utf-8"
    )
    env_laptop: dict[str, str] = {"SIRO_MODEL_ROUTER": "0"}
    loaded = launcher.load_host_env(tmp_path, env_laptop)
    assert loaded == hosts_dir / "laptop.env"
    assert env_laptop["SIRO_HOST"] == "laptop"
    assert env_laptop["SIRO_HANDS"] == "0"
    assert env_laptop["SIRO_WINDOWS_CONTEXT"] == "0"
    assert env_laptop["SIRO_BRAIN_SKIP_PERMISSIONS"] == "1"
    assert env_laptop["SIRO_CHAT_ROUTE"] == "groq"  # .env.local overrides host file
    assert env_laptop["SIRO_MODEL_ROUTER"] == "0"  # process env overrides both


def test_laptop_capabilities_report_windows_features_unavailable(tmp_path: Path) -> None:
    fake_claude = tmp_path / "claude"
    fake_claude.write_text("#!/bin/sh\n", encoding="utf-8")
    env = {
        "SIRO_HOST": "laptop",
        "SIRO_HANDS": "0",
        "SIRO_WINDOWS_CONTEXT": "0",
        "SIRO_CLAUDE_BIN": str(fake_claude),
        "SIRO_DATA_DIR": str(tmp_path / "data"),
    }
    caps = host.detect_host_capabilities(env, repo_root=tmp_path)
    assert caps.host == "laptop"
    assert caps.claude.available is True
    assert caps.brain_workspace.available is True
    assert caps.hands.status == "unavailable"
    assert caps.powershell_context.status == "unavailable"
    assert host.resolve_hands_binary(env, repo_root=tmp_path) is None
    assert host.resolve_powershell_path(env) is None
    assert workspace.brain_dir(env, fake_claude) == tmp_path / "brain"


def test_windows_capabilities_preserve_existing_behaviour(tmp_path: Path) -> None:
    fake_hands = tmp_path / "siro-hands.exe"
    fake_hands.write_bytes(b"")
    win_claude = Path("/mnt/c/Users/tester/AppData/Roaming/npm/claude")
    env = {
        "SIRO_HOST": "windows",
        "SIRO_HANDS": "1",
        "SIRO_HANDS_BIN": str(fake_hands),
        "SIRO_WINDOWS_CONTEXT": "1",
        "WSL_DISTRO_NAME": "Ubuntu",
    }
    assert host.hands_enabled(env) is True
    assert host.resolve_hands_binary(env, repo_root=tmp_path) == fake_hands
    assert workspace.brain_dir(env, win_claude) == Path(
        "/mnt/c/Users/tester/.local/share/siro/brain"
    )


def test_hands_and_powershell_gracefully_return_none_on_laptop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_hands = tmp_path / "siro-hands.exe"
    fake_hands.write_bytes(b"")
    laptop_env = {
        "SIRO_HOST": "laptop",
        "SIRO_HANDS_BIN": str(fake_hands),
        "SIRO_OLLAMA_MODEL": "qwen3:4b",
    }
    assert hands_tool.from_env(tmp_path, env=laptop_env) is None

    monkeypatch.setenv("SIRO_HOST", "laptop")
    monkeypatch.setenv("SIRO_WINDOWS_CONTEXT", "0")
    monkeypatch.delenv("WSL_DISTRO_NAME", raising=False)
    assert windows_providers.powershell_path() is None
    assert windows_providers.powershell_runner() is None


def test_seed_workspace_skips_hands_wrapper_on_laptop_and_brain_permission_flag(
    tmp_path: Path,
) -> None:
    laptop_root = seed_workspace(tmp_path / "laptop-brain", {"SIRO_HOST": "laptop"})
    assert not (laptop_root / "bin" / "hands").exists()

    win_root = seed_workspace(tmp_path / "win-brain", {"SIRO_HOST": "windows", "SIRO_HANDS": "1"})
    assert (win_root / "bin" / "hands").is_file()

    fake_claude = tmp_path / "claude"
    fake_claude.write_text("#!/bin/sh\n", encoding="utf-8")
    default_runner = BrainRunner(win_root, tmp_path / "data", {}, binary=fake_claude)
    default_argv = default_runner._argv(fake_claude, "")
    assert "--permission-mode" in default_argv and "acceptEdits" in default_argv
    assert "--dangerously-skip-permissions" not in default_argv

    laptop_runner = BrainRunner(
        laptop_root,
        tmp_path / "data",
        {"SIRO_BRAIN_SKIP_PERMISSIONS": "1"},
        binary=fake_claude,
    )
    laptop_argv = laptop_runner._argv(fake_claude, "")
    assert "--dangerously-skip-permissions" in laptop_argv
    assert "--permission-mode" not in laptop_argv
