from __future__ import annotations

import subprocess
from pathlib import Path

from siro.operations import install_user_service

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_install_user_service_preserves_current_symlink_and_laptop_env(tmp_path: Path) -> None:
    base = tmp_path / "siro"
    release = base / "releases" / "v0.1.0"
    (release / ".venv" / "bin").mkdir(parents=True)
    (release / "scripts").mkdir(parents=True)
    (release / ".venv" / "bin" / "python").write_text("", encoding="utf-8")
    (release / ".venv" / "bin" / "siro").write_text("", encoding="utf-8")
    (release / "scripts" / "launch_companion.py").write_text("", encoding="utf-8")

    current = base / "current"
    current.symlink_to(release)

    result = install_user_service(
        current,
        unit_dir=tmp_path / "units",
        config_dir=base / "config",
        data_dir=base / "data",
        log_dir=base / "logs",
        port=8000,
        resolve_root=False,
        host_profile="laptop",
        claude_bin=Path("/home/siro/.local/bin/claude"),
        env_file=base / "config" / ".env.local",
    )

    unit_text = result.unit.read_text(encoding="utf-8")
    assert f"WorkingDirectory={current}" in unit_text
    assert str(release) not in unit_text
    assert 'Environment="SIRO_HOST=laptop"' in unit_text
    assert 'Environment="SIRO_CLAUDE_BIN=/home/siro/.local/bin/claude"' in unit_text
    assert f"EnvironmentFile=-{base / 'config' / '.env.local'}" in unit_text
    assert f'Environment="SIRO_DATA_DIR={base / "data"}"' in unit_text
    assert result.timer.is_file()


def test_siro_deploy_cli_tag_deploy_and_rollback_preserve_data(tmp_path: Path) -> None:
    binary = REPO_ROOT / "target" / "debug" / "siro-deploy"
    if not binary.is_file():
        subprocess.run(
            ["cargo", "build", "-p", "siro-deploy"],
            cwd=REPO_ROOT,
            check=True,
        )

    # Create a tiny local git repo with two release tags.
    origin = tmp_path / "origin-repo"
    origin.mkdir()

    def git(*args: str) -> None:
        subprocess.run(
            ["git", *args],
            cwd=origin,
            check=True,
            capture_output=True,
            text=True,
            env={
                "GIT_AUTHOR_NAME": "Test",
                "GIT_AUTHOR_EMAIL": "test@example.com",
                "GIT_COMMITTER_NAME": "Test",
                "GIT_COMMITTER_EMAIL": "test@example.com",
                "PATH": "/usr/bin:/bin",
            },
        )

    git("init")
    (origin / "version.txt").write_text("v0.1.0\n", encoding="utf-8")
    git("add", "version.txt")
    git("commit", "-m", "v0.1.0")
    git("tag", "v0.1.0")

    (origin / "version.txt").write_text("v0.2.0\n", encoding="utf-8")
    git("add", "version.txt")
    git("commit", "-m", "v0.2.0")
    git("tag", "v0.2.0")

    base = tmp_path / "laptop-home"
    (base / "data").mkdir(parents=True)
    sentinel = base / "data" / "memory.txt"
    sentinel.write_text("do-not-touch", encoding="utf-8")

    # Deploying `main` must be refused.
    rejected = subprocess.run(
        [str(binary), "deploy", "main", "--base", str(base), "--repo", str(origin)],
        capture_output=True,
        text=True,
    )
    assert rejected.returncode != 0
    assert "explicit release tag" in rejected.stderr

    # Deploy v0.1.0 then v0.2.0 (skipping heavy uv/smoke in this unit test).
    for tag in ("v0.1.0", "v0.2.0"):
        subprocess.run(
            [
                str(binary),
                "deploy",
                tag,
                "--base",
                str(base),
                "--repo",
                str(origin),
                "--no-systemd",
                "--skip-build",
                "--skip-smoke",
            ],
            check=True,
        )
    assert (base / "current").resolve() == (base / "releases" / "v0.2.0").resolve()
    assert sentinel.read_text(encoding="utf-8") == "do-not-touch"

    # Roll back to v0.1.0.
    subprocess.run(
        [str(binary), "rollback", "--base", str(base), "--no-systemd"],
        check=True,
    )
    assert (base / "current").resolve() == (base / "releases" / "v0.1.0").resolve()
    assert sentinel.read_text(encoding="utf-8") == "do-not-touch"
