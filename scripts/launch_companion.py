"""Start the configured companion, never silently substitute a deterministic demo."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from siro.core.releases import ReleaseLaunchError, ReleaseManager, VerifiedRelease
from siro.persistence.sqlite import load_migrations

_SIGNED_BOOTSTRAP = """import sys
from pathlib import Path
directory, version, digest, schema = sys.argv[1:5]
sys.path.insert(0, str(Path(directory) / 'src'))
from siro.core.releases import VerifiedRelease
from siro.services.presentation.gateway import main
main(verified_release=VerifiedRelease(version, digest, Path(directory), int(schema)))
"""


def _selected_release(root: Path) -> VerifiedRelease | None:
    selected = os.environ.get("SIRO_RELEASE_ROOT")
    if selected is None:
        return None
    key = os.environ.get("SIRO_RELEASE_SIGNING_KEY")
    if not selected or not key:
        raise SystemExit("SIRO release launch refused: missing_release_configuration")
    data = Path(os.environ.get("SIRO_DATA_DIR", ".siro-data"))
    if not data.is_absolute():
        data = root / data
    manager = ReleaseManager(
        Path(selected),
        key.encode(),
        current_schema=len(load_migrations()),
        database=data / "siro.db",
    )
    try:
        return manager.resolve_launch_target()
    except ReleaseLaunchError as error:
        raise SystemExit(str(error)) from None


def _apply_candidate_vrm(root: Path, selected: VerifiedRelease | None) -> None:
    """Point a candidate launch at the registered preview model, never the daily one."""

    variant = os.environ.get("SIRO_VRM_VARIANT", "")
    if variant == "":
        return
    if variant != "candidate":
        raise SystemExit("SIRO_VRM_VARIANT 只接受 candidate。")
    if selected is not None or os.environ.get("SIRO_VRM_MODEL_MANIFEST"):
        return
    data = Path(os.environ.get("SIRO_DATA_DIR", ".siro-data"))
    if not data.is_absolute():
        data = root / data
    manifest = data / "vroid" / "candidate-registered" / "asset-manifest.json"
    renderer = root / "models" / "vrm-renderer"
    if not manifest.is_file() or not (renderer / "index.html").is_file():
        raise SystemExit(
            "找不到候選 VRM。請確認 .siro-data/vroid/candidate-registered/asset-manifest.json"
            " 與 models/vrm-renderer/index.html 已準備。或使用本機的候選啟動器。"
        )
    os.environ["SIRO_VRM_DIST"] = str(renderer)
    os.environ["SIRO_VRM_MODEL_MANIFEST"] = str(manifest)


_ALLOWED_ENV_KEYS = frozenset(
    {
        "SIRO_HOST",
        "SIRO_HOST_CONFIG",
        "SIRO_OPENAI_BASE_URL",
        "SIRO_OPENAI_MODEL",
        "SIRO_OPENAI_API_KEY",
        "SIRO_GEMINI_BASE_URL",
        "SIRO_GEMINI_MODEL",
        "SIRO_GEMINI_API_KEY",
        "SIRO_OLLAMA_MODEL",
        "SIRO_OLLAMA_GPU_LAYERS",
        "SIRO_OLLAMA_KEEP_ALIVE",
        "SIRO_OLLAMA_CONTEXT_LENGTH",
        "SIRO_OLLAMA_EMBED_KEEP_ALIVE",
        "SIRO_OLLAMA_EMBED_GPU_LAYERS",
        "SIRO_CONTEXT_TOKEN_BUDGET_ENABLED",
        "SIRO_PROMPT_LAYOUT",
        "SIRO_WEB_SEARCH",
        "SIRO_BRAVE_API_KEY",
        "SIRO_SEARXNG_URL",
        "SIRO_MODEL_ROUTER",
        "SIRO_CHAT_ROUTE",
        "SIRO_PRIVILEGED_EXEC",
        "SIRO_CLAUDE_RESIDENT",
        "SIRO_CLAUDE_RESIDENT_MODEL",
        "SIRO_CLAUDE_RESIDENT_MAX_TURNS",
        "SIRO_TURN_TIMEOUT_SECONDS",
        "SIRO_OWNER_NAME",
        "SIRO_CLAUDE_BUDGET_CALLS",
        "SIRO_CLAUDE_DAILY_BUDGET_CALLS",
        "SIRO_CLAUDE_RATE_LIMIT_COOLDOWN_SECONDS",
        "SIRO_CLAUDE_TIMEOUT_SECONDS",
        "SIRO_CLAUDE_MODEL",
        "SIRO_CLAUDE_BIN",
        "SIRO_CLAUDE_ENABLED",
        "SIRO_BRAIN",
        "SIRO_BRAIN_DIR",
        "SIRO_BRAIN_HEARTBEAT",
        "SIRO_BRAIN_HEARTBEAT_HOUR",
        "SIRO_INITIATIVE",
        "SIRO_INITIATIVE_MODEL",
        "SIRO_BRAIN_MODEL",
        "SIRO_BRAIN_SKIP_PERMISSIONS",
        "SIRO_HANDS",
        "SIRO_WINDOWS_CONTEXT",
        "SIRO_TTS_ENGINE",
        "SIRO_MELO_SPEAKER_MIX",
        "SIRO_MELO_DEVICE",
        "SIRO_MELO_CHECKPOINT",
        "SIRO_GSV_PYTHON",
        "SIRO_GSV_ROOT",
        "SIRO_GSV_GPT_WEIGHTS",
        "SIRO_GSV_SOVITS_WEIGHTS",
        "SIRO_GSV_REF_AUDIO",
        "SIRO_GSV_REF_TEXT",
        "SIRO_GSV_VERSION",
        "SIRO_GSV_DEVICE",
        "SIRO_REMOTE_PASSWORD",
        "SIRO_REMOTE_ORIGINS",
        "SIRO_TELEGRAM_BOT_TOKEN",
        "SIRO_TELEGRAM_ALLOWED_CHAT_IDS",
        "SIRO_GATEWAY_URL",
        "SIRO_GATEWAY_PORT",
        "SIRO_EVENTLOG",
        "SIRO_EVENTD_AUTOSTART",
        "SIRO_EVENTD_CAMERA",
        "SIRO_EVENTD_CAMERA_FPS",
        "SIRO_EVENTD_CAMERA_WIDTH",
        "SIRO_EVENTD_CAMERA_SOURCE",
        "SIRO_EVENTD_DIR",
        "SIRO_EVENTD_MAX_BYTES",
        "SIRO_EVENTD_MAX_FILE_BYTES",
        "SIRO_CAMERA_DEVICE",
        "SIRO_CAMERA_PRESENCE",
    }
)


def _apply_env_file(path: Path, env: dict[str, str] | os._Environ[str]) -> None:
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.lstrip().startswith("#") or "=" not in line:
            continue
        key, value = line.removeprefix("export ").split("=", 1)
        cleaned = key.strip()
        if cleaned in _ALLOWED_ENV_KEYS:
            env.setdefault(cleaned, value.strip().strip("\"'"))


def load_host_env(root: Path, env: dict[str, str] | os._Environ[str] | None = None) -> Path | None:
    """Load .env.local first, then optional config/hosts/<SIRO_HOST>.env for remaining defaults.

    Precedence: process env > .env.local > host profile env.
    When neither SIRO_HOST nor SIRO_HOST_CONFIG is set, only .env.local is read.
    """
    target = os.environ if env is None else env
    _apply_env_file(root / ".env.local", target)
    explicit = target.get("SIRO_HOST_CONFIG", "").strip()
    host = target.get("SIRO_HOST", "").strip()
    host_path: Path | None = None
    if explicit:
        candidate = Path(explicit)
        host_path = candidate if candidate.is_absolute() else root / candidate
        if not host_path.is_file():
            raise SystemExit(f"SIRO_HOST_CONFIG not found: {host_path}")
    elif host:
        if "/" in host or "\\" in host or host in {".", ".."}:
            raise SystemExit(f"Invalid SIRO_HOST: {host}")
        host_path = root / "config" / "hosts" / f"{host}.env"
        if not host_path.is_file():
            raise SystemExit(f"SIRO_HOST profile not found: {host_path}")
    if host_path is not None:
        _apply_env_file(host_path, target)
    return host_path


def main() -> None:
    root = Path(__file__).resolve().parents[1]
    os.chdir(root)
    selected = _selected_release(root)
    load_host_env(root)
    from siro.eventlog import ensure_runtime

    ensure_runtime()
    if not (
        os.environ.get("SIRO_OLLAMA_MODEL")
        or os.environ.get("SIRO_GEMINI_API_KEY")
        or (os.environ.get("SIRO_OPENAI_MODEL") and os.environ.get("SIRO_OPENAI_API_KEY"))
    ):
        raise SystemExit(
            "尚未設定對話模型。請設定 .env.local 的模型連線。正式入口不使用固定回覆示範。"
        )
    if os.environ.get("SIRO_CONTEXT_TOKEN_BUDGET_ENABLED", "1") == "1" and not (
        os.environ.get("SIRO_OLLAMA_MODEL")
        or (
            os.environ.get("SIRO_OPENAI_MODEL") == "openai/gpt-oss-20b"
            and "api.groq.com"
            in os.environ.get("SIRO_OPENAI_BASE_URL", "https://api.groq.com/openai")
        )
    ):
        raise SystemExit(
            "此模型尚無已驗證的 token 預算設定。請使用已支援的 Groq GPT-OSS20b。"
            "或明確設定 SIRO_CONTEXT_TOKEN_BUDGET_ENABLED=0 使用既有 byte 預算。"
        )
    _apply_candidate_vrm(root, selected)
    os.environ["SIRO_RUNTIME_PROFILE"] = "candidate"
    for key in (
        "SIRO_WORKSPACE_ENABLED",
        "SIRO_MEMORY_ORGANIZATION_ENABLED",
        "SIRO_CONTEXT_SUMMARY_ENABLED",
        "SIRO_RATE_LIMIT_RECOVERY_ENABLED",
    ):
        os.environ.setdefault(key, "1")
    binary = root / "target/debug/siro-runtime"
    os.environ.setdefault("SIRO_RUNTIME_BINARY", str(binary))
    if not Path(os.environ["SIRO_RUNTIME_BINARY"]).is_file():
        if selected is not None:
            raise SystemExit("SIRO release launch refused: runtime_asset_missing")
        subprocess.run(["cargo", "build", "--locked", "-p", "siro-runtime"], check=True)
    vrm_dist = root / "models/vrm-renderer"
    vrm_manifest = root / "config/body-assets/siro-vrm/asset-manifest.json"
    if (
        selected is None
        and not os.environ.get("SIRO_VRM_DIST")
        and not os.environ.get("SIRO_VRM_MODEL_MANIFEST")
        and (vrm_dist / "index.html").is_file()
        and vrm_manifest.is_file()
    ):
        # A prepared owner VRM takes precedence; the gateway re-verifies the manifest hashes.
        os.environ["SIRO_VRM_DIST"] = str(vrm_dist)
        os.environ["SIRO_VRM_MODEL_MANIFEST"] = str(vrm_manifest)
    vrm_configured = bool(os.environ.get("SIRO_VRM_DIST"))
    demo = root / "models/live2d-sdk-5-r.5/CubismSdkForWeb-5-r.5/Samples/TypeScript/Demo"
    if (
        not vrm_configured
        and not os.environ.get("SIRO_LIVE2D_DIST")
        and (demo / "src/main.ts").is_file()
    ):
        if selected is not None:
            raise SystemExit("SIRO release launch refused: renderer_asset_missing")
        subprocess.run(
            [sys.executable, str(root / "scripts/repair_companion_renderer.py"), str(demo)],
            check=True,
        )
        os.environ["SIRO_LIVE2D_DIST"] = str(demo / "dist")
    renderer = os.environ.get("SIRO_VRM_DIST") or os.environ.get("SIRO_LIVE2D_DIST")
    if not renderer or not (Path(renderer) / "index.html").is_file():
        raise SystemExit("找不到已準備的 Live2D 角色。請先準備本機角色或指定 SIRO_LIVE2D_DIST。")
    if (
        os.environ.get("SIRO_OPENAI_MODEL") == "openai/gpt-oss-20b"
        and os.environ.get("SIRO_CONTEXT_TOKEN_BUDGET_ENABLED", "1") == "1"
        and selected is None
    ):
        directory = os.environ.get(
            "SIRO_CONTEXT_TOKENIZER_DIR", str(root / ".siro-data/tokenizers/gpt-oss-20b")
        )
        subprocess.run(
            [
                sys.executable,
                str(root / "scripts/setup_context_tokenizer.py"),
                "--directory",
                directory,
            ],
            check=True,
        )
    if selected is not None:
        environment = dict(os.environ)
        environment.pop("SIRO_RELEASE_SIGNING_KEY", None)
        environment["SIRO_DATA_DIR"] = str(
            Path(os.environ.get("SIRO_DATA_DIR", ".siro-data")).resolve()
        )
        os.execve(
            sys.executable,
            [
                sys.executable,
                "-I",
                "-B",
                "-c",
                _SIGNED_BOOTSTRAP,
                str(selected.directory),
                selected.version,
                selected.source_sha256,
                str(selected.schema_version),
            ],
            environment,
        )
        return
    os.execv(
        sys.executable,
        [sys.executable, "-c", "from siro.services.presentation.gateway import main; main()"],
    )


if __name__ == "__main__":
    main()
