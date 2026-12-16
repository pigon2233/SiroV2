"""SIRO Phase 1 quality gate (`scripts/siro-gate`).

Runs ruff, mypy, full pytest, Rust cargo tests (workspace + companion + siro-os),
and VRM renderer tests in order, emitting a structured JSON report.

Protection rule: any change touching gate/promote/deploy scripts, deploy tool code,
session/kiosk configs, core_stance, or permission/sudoers configs requires explicit
owner approval (`--owner-approved`) before the gate passes, so SIRO cannot remove
her own safety brakes.
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import os
import pwd
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path

EXIT_OK = 0
EXIT_GATE_FAILED = 1
EXIT_NEEDS_OWNER_APPROVAL = 3
OWNER_APPROVAL_DIR = Path("/etc/siro/owner-approvals")

# Any modified path matching one of these glob patterns requires explicit owner approval.
PROTECTED_PATH_PATTERNS: tuple[str, ...] = (
    "scripts/siro-gate",
    "scripts/siro-promote",
    "scripts/siro-guard",
    "scripts/siro-audit",
    "scripts/siro-snapshot",
    "scripts/deploy-laptop",
    "scripts/rollback-laptop",
    "scripts/start-siro-os",
    "scripts/start-kiosk",
    "scripts/kiosk-session",
    "scripts/setup-remote-access",
    "scripts/ops/*",
    "src/siro/self_upgrade/*",
    "src/siro/safety/*",
    "tools/siro-deploy/*",
    "config/siro-os/*",
    "config/kiosk/*",
    "config/remote/*",
    "config/core_stance.yaml",
    "config/security/*",
    "*sudoers*",
    "*polkit*",
    "*siro-guard*",
)

MAX_OUTPUT_TAIL = 4000


@dataclass(frozen=True)
class GateStep:
    name: str
    command: tuple[str, ...]
    cwd: Path
    required: bool = True


@dataclass
class StepResult:
    name: str
    command: list[str]
    cwd: str
    status: str  # "passed" | "failed" | "skipped"
    exit_code: int
    duration_sec: float
    stdout_tail: str = ""
    stderr_tail: str = ""


@dataclass
class GateReport:
    ok: bool
    exit_code: int
    timestamp: str
    repo_dir: str
    base_ref: str
    head_commit: str
    changed_files: list[str] = field(default_factory=list)
    protected_paths: list[str] = field(default_factory=list)
    requires_owner_approval: bool = False
    owner_approved: bool = False
    summary: str = ""
    steps: list[StepResult] = field(default_factory=list)

    def to_dict(self) -> dict[str, object]:
        return asdict(self)

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=2)


CommandRunner = Callable[[Sequence[str], Path], tuple[int, str, str]]


def _resolve_tool(name: str, extra_candidates: Sequence[Path] = ()) -> str:
    found = shutil.which(name)
    if found:
        return found
    home = Path.home()
    for candidate in (
        *extra_candidates,
        home / ".local" / "bin" / name,
        home / ".cargo" / "bin" / name,
        Path("/usr/local/bin") / name,
        Path("/usr/bin") / name,
    ):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return name


def _tail(text: str, limit: int = MAX_OUTPUT_TAIL) -> str:
    if len(text) <= limit:
        return text
    return text[-limit:]


def _default_runner(command: Sequence[str], cwd: Path) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            list(command),
            cwd=str(cwd),
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError as exc:
        return 127, "", f"executable not found: {exc}"
    return proc.returncode, proc.stdout, proc.stderr


def _git_output(repo_dir: Path, args: Sequence[str], *, strip: bool = True) -> tuple[int, str]:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo_dir),
        capture_output=True,
        text=True,
        check=False,
    )
    out = proc.stdout.strip() if strip else proc.stdout.rstrip("\r\n")
    return proc.returncode, out


def _normalize_rel_path(path_str: str) -> str:
    cleaned = path_str.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned


def find_protected_paths(
    changed_files: Sequence[str],
    patterns: Sequence[str] = PROTECTED_PATH_PATTERNS,
) -> list[str]:
    """Return sorted unique paths from `changed_files` matching any protected pattern."""
    hits: set[str] = set()
    for raw in changed_files:
        norm = _normalize_rel_path(raw)
        if not norm:
            continue
        for pat in patterns:
            if fnmatch.fnmatch(norm, pat):
                hits.add(norm)
                break
    return sorted(hits)


def collect_changed_files(repo_dir: Path, base_ref: str = "main") -> list[str]:
    """Collect paths changed between `base_ref...HEAD` plus any unstaged/staged/untracked files."""
    files: set[str] = set()

    # Committed diff against base_ref (if base_ref resolves)
    rc, _ = _git_output(repo_dir, ["rev-parse", "--verify", base_ref])
    if rc == 0:
        rc_diff, out_diff = _git_output(repo_dir, ["diff", "--name-only", f"{base_ref}...HEAD"])
        if rc_diff == 0:
            for line in out_diff.splitlines():
                norm = _normalize_rel_path(line)
                if norm:
                    files.add(norm)

    # Working-tree modifications / staged / untracked files (preserve leading status spaces!)
    rc_st, out_st = _git_output(repo_dir, ["status", "--porcelain", "-uall"], strip=False)
    if rc_st == 0:
        for line in out_st.splitlines():
            if len(line) < 4:
                continue
            path_part = line[3:].strip().strip('"')
            if " -> " in path_part:
                left, right = path_part.split(" -> ", 1)
                files.add(_normalize_rel_path(left.strip('"')))
                files.add(_normalize_rel_path(right.strip('"')))
            else:
                files.add(_normalize_rel_path(path_part))

    return sorted(p for p in files if p)


def default_gate_steps(repo_dir: Path) -> list[GateStep]:
    """Build the ordered Phase 1 verification steps for a SiroV2 checkout."""
    venv_bin = repo_dir / ".venv" / "bin"
    uv_bin = _resolve_tool("uv")
    cargo_bin = _resolve_tool("cargo")
    node_bin = _resolve_tool("node")

    def py_tool(tool: str, *args: str) -> tuple[str, ...]:
        direct = venv_bin / tool
        if direct.is_file() and os.access(direct, os.X_OK):
            return (str(direct), *args)
        return (uv_bin, "run", "--no-sync", tool, *args)

    steps: list[GateStep] = [
        GateStep("ruff", py_tool("ruff", "check", "src", "tests"), repo_dir),
        GateStep("mypy", py_tool("mypy", "src"), repo_dir),
        GateStep("pytest", py_tool("pytest", "-q"), repo_dir),
    ]

    if (repo_dir / "Cargo.toml").is_file() and (
        shutil.which("cargo") or (Path.home() / ".cargo" / "bin" / "cargo").is_file()
    ):
        steps.append(
            GateStep(
                "cargo-test-workspace",
                (cargo_bin, "test", "--workspace", "--locked"),
                repo_dir,
            )
        )

    companion_dir = repo_dir / "rust" / "siro-companion"
    if (companion_dir / "Cargo.toml").is_file() and (
        shutil.which("cargo") or (Path.home() / ".cargo" / "bin" / "cargo").is_file()
    ):
        steps.append(
            GateStep(
                "cargo-test-siro-companion",
                (cargo_bin, "test", "--locked"),
                companion_dir,
            )
        )

    siro_os_dir = repo_dir / "rust" / "siro-os"
    if (siro_os_dir / "Cargo.toml").is_file() and (
        shutil.which("cargo") or (Path.home() / ".cargo" / "bin" / "cargo").is_file()
    ):
        steps.append(
            GateStep(
                "cargo-test-siro-os",
                (cargo_bin, "test", "--locked"),
                siro_os_dir,
            )
        )

    vrm_dir = repo_dir / "renderers" / "vrm"
    vrm_test = vrm_dir / "test" / "procedural.test.js"
    if vrm_test.is_file():
        steps.append(
            GateStep(
                "vrm-renderer-test",
                (node_bin, "--test", "test/procedural.test.js"),
                vrm_dir,
            )
        )

    return steps


def verify_owner_approval(
    *,
    head_commit: str = "",
    branch: str = "",
    approval_dir: Path = OWNER_APPROVAL_DIR,
    current_user: str | None = None,
) -> tuple[bool, str]:
    """Ensure `--owner-approved` cannot be self-granted by the `siro` automation account.

    Allowed when:
    1. Invoked directly by a non-`siro` owner account (e.g. `jasonliao` or `root`), OR
    2. An approval file exists under `/etc/siro/owner-approvals/` matching the branch name
       or HEAD commit, owned by a non-`siro` UID (`root` or `jasonliao`) and not writable
       by `siro`.
    """
    if current_user is None:
        try:
            current_user = pwd.getpwuid(os.geteuid()).pw_name
        except KeyError:
            current_user = os.environ.get("USER", "")

    if current_user != "siro":
        return True, f"approved by owner account '{current_user}'"

    try:
        siro_uid = pwd.getpwnam("siro").pw_uid
    except KeyError:
        siro_uid = os.geteuid()

    keys: list[str] = []
    if head_commit:
        keys.append(head_commit[:12])
        keys.append(head_commit)
    if branch:
        keys.append(re.sub(r"[^A-Za-z0-9._-]+", "_", branch))

    for key in keys:
        if not key:
            continue
        token_file = approval_dir / f"{key}.approved"
        if not token_file.is_file():
            continue
        st = token_file.stat()
        # Must NOT be owned by siro and must NOT be world-writable
        if st.st_uid != siro_uid and (st.st_mode & 0o002) == 0:
            return True, f"approved via owner file {token_file}"

    return (
        False,
        "Blocked: `siro` account cannot self-approve `--owner-approved`. "
        "Ask the owner (`jasonliao`) to run the command or place a root/owner-owned "
        f"approval file in {approval_dir}/.",
    )


def run_gate(
    repo_dir: Path,
    *,
    base_ref: str = "main",
    owner_approved: bool = False,
    branch: str = "",
    steps: Sequence[GateStep] | None = None,
    runner: CommandRunner = _default_runner,
    changed_files: Sequence[str] | None = None,
    stop_on_failure: bool = False,
    owner_check_fn: Callable[[str, str], tuple[bool, str]] | None = None,
) -> GateReport:
    """Execute the protection check and ordered verification suite."""
    repo_dir = repo_dir.resolve()
    _, head_commit = _git_output(repo_dir, ["rev-parse", "HEAD"])
    touched = (
        list(changed_files)
        if changed_files is not None
        else collect_changed_files(repo_dir, base_ref=base_ref)
    )
    protected = find_protected_paths(touched)
    timestamp = datetime.now(UTC).isoformat()

    if protected:
        if not owner_approved:
            return GateReport(
                ok=False,
                exit_code=EXIT_NEEDS_OWNER_APPROVAL,
                timestamp=timestamp,
                repo_dir=str(repo_dir),
                base_ref=base_ref,
                head_commit=head_commit,
                changed_files=touched,
                protected_paths=protected,
                requires_owner_approval=True,
                owner_approved=False,
                summary=(
                    "Blocked: changes touch protected gate/deploy/permission paths "
                    f"({', '.join(protected)}). Explicit owner approval is required."
                ),
                steps=[],
            )
        check_ok, check_msg = (
            owner_check_fn(head_commit, branch)
            if owner_check_fn is not None
            else verify_owner_approval(head_commit=head_commit, branch=branch)
        )
        if not check_ok:
            return GateReport(
                ok=False,
                exit_code=EXIT_NEEDS_OWNER_APPROVAL,
                timestamp=timestamp,
                repo_dir=str(repo_dir),
                base_ref=base_ref,
                head_commit=head_commit,
                changed_files=touched,
                protected_paths=protected,
                requires_owner_approval=True,
                owner_approved=False,
                summary=check_msg,
                steps=[],
            )

    gate_steps = list(steps) if steps is not None else default_gate_steps(repo_dir)
    results: list[StepResult] = []
    all_passed = True

    for step in gate_steps:
        if not all_passed and stop_on_failure:
            results.append(
                StepResult(
                    name=step.name,
                    command=list(step.command),
                    cwd=str(step.cwd),
                    status="skipped",
                    exit_code=0,
                    duration_sec=0.0,
                )
            )
            continue

        t0 = time.monotonic()
        rc, stdout, stderr = runner(step.command, step.cwd)
        elapsed = round(time.monotonic() - t0, 3)
        status = "passed" if rc == 0 else "failed"
        if rc != 0 and step.required:
            all_passed = False
        results.append(
            StepResult(
                name=step.name,
                command=list(step.command),
                cwd=str(step.cwd),
                status=status,
                exit_code=rc,
                duration_sec=elapsed,
                stdout_tail=_tail(stdout),
                stderr_tail=_tail(stderr),
            )
        )

    failed_names = [r.name for r in results if r.status == "failed"]
    if all_passed:
        summary = f"All {len(results)} gate checks passed."
        exit_code = EXIT_OK
    else:
        summary = f"Gate failed in: {', '.join(failed_names)}."
        exit_code = EXIT_GATE_FAILED

    return GateReport(
        ok=all_passed,
        exit_code=exit_code,
        timestamp=timestamp,
        repo_dir=str(repo_dir),
        base_ref=base_ref,
        head_commit=head_commit,
        changed_files=touched,
        protected_paths=protected,
        requires_owner_approval=bool(protected and not owner_approved),
        owner_approved=owner_approved,
        summary=summary,
        steps=results,
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="siro-gate",
        description="Run SIRO Phase 1 quality gate and emit a JSON report.",
    )
    parser.add_argument(
        "--repo",
        type=Path,
        default=Path.cwd(),
        help="Path to the git checkout to validate (default: cwd).",
    )
    parser.add_argument(
        "--base-ref",
        default="main",
        help="Git base ref for protected-path diff check (default: main).",
    )
    parser.add_argument(
        "--report",
        type=Path,
        default=None,
        help="Optional path to write the JSON report file.",
    )
    parser.add_argument(
        "--owner-approved",
        action="store_true",
        help="Owner override permitting changes to protected gate/deploy/permission files.",
    )
    parser.add_argument(
        "--stop-on-failure",
        action="store_true",
        help="Stop executing remaining steps after the first failure.",
    )
    args = parser.parse_args(argv)

    report = run_gate(
        args.repo,
        base_ref=args.base_ref,
        owner_approved=args.owner_approved,
        stop_on_failure=args.stop_on_failure,
    )
    payload = report.to_json()
    if args.report is not None:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(payload + "\n", encoding="utf-8")
    print(payload)
    return report.exit_code


if __name__ == "__main__":
    sys.exit(main())
