"""Centralized host profile and platform capability detection.

All Windows/WSL vs. native Linux (laptop) capability checks live here so callers
ask one place whether claude CLI, brain workspace, siro-hands, or PowerShell
context is available instead of scattering /mnt/c or platform probes.
"""

from __future__ import annotations

import os
import re
import shutil
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

WSL_POWERSHELL = "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe"
_WINDOWS_MOUNT_USER = re.compile(r"^(/mnt/[a-z]/Users/[^/]+)/")

CapabilityState = Literal["available", "unavailable"]


@dataclass(frozen=True, slots=True)
class CapabilityStatus:
    status: CapabilityState
    reason: str | None = None

    @property
    def available(self) -> bool:
        return self.status == "available"

    def as_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {"status": self.status}
        if self.reason is not None:
            payload["reason"] = self.reason
        return payload


@dataclass(frozen=True, slots=True)
class HostCapabilities:
    host: str
    claude: CapabilityStatus
    brain_workspace: CapabilityStatus
    hands: CapabilityStatus
    powershell_context: CapabilityStatus

    def as_dict(self) -> dict[str, object]:
        return {
            "host": self.host,
            "claude": self.claude.as_dict(),
            "brain_workspace": self.brain_workspace.as_dict(),
            "hands": self.hands.as_dict(),
            "powershell_context": self.powershell_context.as_dict(),
        }


def is_wsl(env: Mapping[str, str] | None = None) -> bool:
    values = os.environ if env is None else env
    return bool(values.get("WSL_DISTRO_NAME"))


def is_windows_host(env: Mapping[str, str] | None = None) -> bool:
    return os.name == "nt" or is_wsl(env)


def host_profile(env: Mapping[str, str] | None = None) -> str:
    values = os.environ if env is None else env
    configured = values.get("SIRO_HOST", "").strip().lower()
    if configured:
        return configured
    return "windows" if is_windows_host(values) else "linux"


def resolve_claude_binary(env: Mapping[str, str] | None = None) -> Path | None:
    values = os.environ if env is None else env
    configured = values.get("SIRO_CLAUDE_BIN")
    found = configured or shutil.which("claude")
    if not found and host_profile(values) != "laptop":
        # The Windows launcher PATH has no Windows side; WSL can still run the npm-installed CLI.
        shims = sorted(Path("/mnt/c/Users").glob("*/AppData/Roaming/npm/claude"))
        found = str(shims[0]) if shims else None
    return Path(found) if found else None


def resolve_brain_dir(
    env: Mapping[str, str] | None = None,
    claude: Path | None = None,
) -> Path:
    """SIRO_BRAIN_DIR, else Windows profile when using Windows npm claude, else next to data dir."""
    values = os.environ if env is None else env
    if configured := values.get("SIRO_BRAIN_DIR"):
        return Path(configured)
    if claude is not None and (match := _WINDOWS_MOUNT_USER.match(claude.as_posix())):
        return Path(match.group(1)) / ".local" / "share" / "siro" / "brain"
    data = Path(values.get("SIRO_DATA_DIR", ".siro-data"))
    return data.parent / "brain" if data.name == "data" else data / "brain"


def hands_enabled(env: Mapping[str, str] | None = None) -> bool:
    values = os.environ if env is None else env
    flag = values.get("SIRO_HANDS")
    if flag == "0":
        return False
    if flag == "1":
        return True
    return host_profile(values) != "laptop"


def default_hands_binary(repo_root: Path | None = None) -> Path:
    root = Path(__file__).resolve().parents[2] if repo_root is None else repo_root
    return root / "tools" / "siro-hands" / "target" / "release" / "siro-hands.exe"


def hands_binary_path(
    env: Mapping[str, str] | None = None,
    *,
    repo_root: Path | None = None,
) -> Path:
    values = os.environ if env is None else env
    configured = values.get("SIRO_HANDS_BIN")
    return Path(configured) if configured else default_hands_binary(repo_root)


def resolve_hands_binary(
    env: Mapping[str, str] | None = None,
    *,
    repo_root: Path | None = None,
) -> Path | None:
    if not hands_enabled(env):
        return None
    candidate = hands_binary_path(env, repo_root=repo_root)
    return candidate if candidate.is_file() else None


def windows_context_enabled(env: Mapping[str, str] | None = None) -> bool:
    values = os.environ if env is None else env
    flag = values.get("SIRO_WINDOWS_CONTEXT")
    if flag == "0":
        return False
    if flag == "1":
        return True
    return host_profile(values) != "laptop"


def resolve_powershell_path(env: Mapping[str, str] | None = None) -> str | None:
    values = os.environ if env is None else env
    if not windows_context_enabled(values):
        return None
    if not is_windows_host(values):
        return None
    if is_wsl(values) and os.path.exists(WSL_POWERSHELL):
        return WSL_POWERSHELL
    return shutil.which("powershell.exe") or shutil.which("powershell")


def detect_host_capabilities(
    env: Mapping[str, str] | None = None,
    *,
    repo_root: Path | None = None,
) -> HostCapabilities:
    values = os.environ if env is None else env
    profile = host_profile(values)

    claude_bin = resolve_claude_binary(values)
    if values.get("SIRO_CLAUDE_ENABLED", "1") == "0":
        claude = CapabilityStatus("unavailable", "disabled")
    elif claude_bin is not None and claude_bin.is_file():
        claude = CapabilityStatus("available")
    else:
        claude = CapabilityStatus("unavailable", "binary_missing")

    brain_workspace = CapabilityStatus("available")

    if not hands_enabled(values):
        hands = CapabilityStatus("unavailable", "disabled")
    elif resolve_hands_binary(values, repo_root=repo_root) is not None:
        hands = CapabilityStatus("available")
    else:
        hands = CapabilityStatus("unavailable", "binary_missing")

    if not windows_context_enabled(values):
        powershell_context = CapabilityStatus("unavailable", "disabled")
    elif not is_windows_host(values):
        powershell_context = CapabilityStatus("unavailable", "not_windows_host")
    elif resolve_powershell_path(values) is not None:
        powershell_context = CapabilityStatus("available")
    else:
        powershell_context = CapabilityStatus("unavailable", "binary_missing")

    return HostCapabilities(
        host=profile,
        claude=claude,
        brain_workspace=brain_workspace,
        hands=hands,
        powershell_context=powershell_context,
    )
