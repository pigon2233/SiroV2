# ruff: noqa: RUF001
"""SIRO Phase 1 self-promotion pipeline (`scripts/siro-promote`).

Workflow for promoting a branch `<branch>` (e.g. `siro/fix-xyz`) into `main`:
1. Clone a clean copy of `main` from `/srv/siro.git`, merge `<branch>`, and run `siro-gate`.
   - If the gate fails or hits protected paths (without `--owner-approved`), stop, record
     the failure reason in SIRO's memory (`promote-log.md`), and notify the owner if needed.
2. Merge `<branch>` into `main`, compute the next `vX.Y.Z-laptop` tag, and push both `main`
   and the tag atomically to `/srv/siro.git`.
3. Run `siro-deploy deploy <tag>` (no sudo required for the `siro` user).
4. Within 60 seconds, run 3 live checks:
   - `/health/ready` returns `{"state": "healthy"}`
   - `/v1/brain/status` returns `enabled == true` and `available == true`
   - Sending a test chat message over `/v1/conversations/<id>/turns` + `/ws/control` returns
     a non-empty reply
5. If any post-deploy check fails, automatically run `siro-deploy rollback`, record the
   incident in SIRO's memory, and notify the owner via Telegram.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import json
import os
import re
import secrets
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from siro.self_upgrade.gate import (
    EXIT_NEEDS_OWNER_APPROVAL,
    GateReport,
    collect_changed_files,
    run_gate,
)

TAG_PATTERN = re.compile(r"^v(\d+)\.(\d+)\.(\d+)-laptop$")
BRANCH_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,127}$")


@dataclass
class LiveCheckResult:
    ok: bool
    health_ok: bool = False
    brain_ok: bool = False
    chat_ok: bool = False
    chat_reply_preview: str = ""
    errors: list[str] = field(default_factory=list)


@dataclass
class PromoteResult:
    ok: bool
    branch: str
    tag: str | None = None
    rolled_back: bool = False
    requires_owner_approval: bool = False
    snapshot_taken: bool = False
    reason: str = ""
    gate_report_path: str | None = None
    live_check: LiveCheckResult | None = None
    notified_owner: bool = False

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False, indent=2)


def validate_branch_name(branch: str) -> str:
    cleaned = branch.strip()
    if not cleaned or cleaned != branch:
        raise ValueError("branch name must be non-empty without surrounding whitespace")
    if cleaned.lower() in {"main", "master", "head"}:
        raise ValueError(f"refusing to promote '{cleaned}'; specify a feature/task branch")
    if ".." in cleaned or cleaned.startswith("-") or cleaned.endswith("/"):
        raise ValueError(f"invalid branch name '{cleaned}'")
    if not BRANCH_PATTERN.match(cleaned):
        raise ValueError(f"unsupported characters in branch name '{cleaned}'")
    return cleaned


def next_laptop_tag(existing_tags: Sequence[str]) -> str:
    """Compute the next `v<major>.<minor>.<patch>-laptop` tag from existing tags."""
    best: tuple[int, int, int] | None = None
    for raw in existing_tags:
        name = raw.strip().removeprefix("refs/tags/")
        match = TAG_PATTERN.match(name)
        if not match:
            continue
        ver = (int(match.group(1)), int(match.group(2)), int(match.group(3)))
        if best is None or ver > best:
            best = ver
    if best is None:
        return "v0.1.0-laptop"
    return f"v{best[0]}.{best[1]}.{best[2] + 1}-laptop"


def _run_git(cwd: Path | None, args: Sequence[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd) if cwd is not None else None,
        capture_output=True,
        text=True,
        check=False,
    )


def list_remote_tags(origin_repo: str) -> list[str]:
    proc = _run_git(None, ["ls-remote", "--tags", "--refs", origin_repo])
    if proc.returncode != 0:
        raise RuntimeError(f"git ls-remote failed for {origin_repo}: {proc.stderr.strip()}")
    tags: list[str] = []
    for line in proc.stdout.splitlines():
        parts = line.split("\t", 1)
        if len(parts) == 2:
            tags.append(parts[1].strip())
    return tags


def append_memory_log(
    memory_log: Path,
    *,
    branch: str,
    status: str,
    reason: str,
    tag: str | None = None,
    report_path: Path | None = None,
) -> None:
    """Append a concise Markdown entry to SIRO's memory log so she learns from outcomes."""
    memory_log.parent.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S UTC")
    lines = [
        f"## {ts} — `{branch}` ({status})",
    ]
    if tag:
        lines.append(f"- Tag: `{tag}`")
    lines.append(f"- Detail: {reason}")
    if report_path is not None:
        lines.append(f"- Report: `{report_path}`")
    lines.append("")
    with memory_log.open("a", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")


def _load_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        values[k.strip()] = v.strip().strip('"').strip("'")
    return values


def notify_owner_telegram(
    message: str,
    *,
    env_file: Path | None = None,
    timeout_sec: float = 10.0,
) -> bool:
    """Send a best-effort Telegram notification to allowed owner chat IDs (never logs secrets)."""
    file_env = _load_env_file(env_file) if env_file is not None else {}
    token = os.environ.get("SIRO_TELEGRAM_BOT_TOKEN") or file_env.get("SIRO_TELEGRAM_BOT_TOKEN", "")
    chat_ids_raw = os.environ.get("SIRO_TELEGRAM_ALLOWED_CHAT_IDS") or file_env.get(
        "SIRO_TELEGRAM_ALLOWED_CHAT_IDS", ""
    )
    if not token or not chat_ids_raw:
        return False

    sent_any = False
    for raw_id in chat_ids_raw.split(","):
        cid = raw_id.strip()
        if not cid:
            continue
        payload = json.dumps(
            {"chat_id": int(cid) if cid.lstrip("-").isdigit() else cid, "text": message}
        ).encode("utf-8")
        req = urllib.request.Request(
            f"https://api.telegram.org/bot{token}/sendMessage",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
                if 200 <= resp.status < 300:
                    sent_any = True
        except Exception:
            continue
    return sent_any


def _http_json(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: dict[str, object] | None = None,
    timeout: float = 10.0,
) -> tuple[int, dict[str, Any]]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req_headers = dict(headers or {})
    if data is not None:
        req_headers.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            parsed = json.loads(raw) if raw.strip() else {}
            return resp.status, parsed if isinstance(parsed, dict) else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw) if raw.strip() else {}
        except ValueError:
            parsed = {"raw": raw[:300]}
        return exc.code, parsed if isinstance(parsed, dict) else {}


class _MinimalWsClient:
    """Tiny RFC 6455 text-frame WebSocket client over stdlib TCP (loopback only)."""

    def __init__(self, sock: socket.socket, leftover: bytes = b"") -> None:
        self._sock = sock
        self._buf = bytearray(leftover)

    @classmethod
    def connect(cls, base_url: str, path: str, timeout: float) -> _MinimalWsClient:
        parsed = urlsplit(base_url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        sock = socket.create_connection((host, port), timeout=timeout)
        sock.settimeout(timeout)
        key = base64.b64encode(secrets.token_bytes(16)).decode("ascii")
        origin = f"{parsed.scheme}://{parsed.netloc}"
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {parsed.netloc}\r\n"
            f"Origin: {origin}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        )
        sock.sendall(req.encode("ascii"))
        header_buf = bytearray()
        while b"\r\n\r\n" not in header_buf:
            chunk = sock.recv(4096)
            if not chunk:
                sock.close()
                raise RuntimeError("WebSocket handshake closed unexpectedly")
            header_buf.extend(chunk)
        split_idx = header_buf.index(b"\r\n\r\n")
        head = bytes(header_buf[:split_idx]).decode("latin-1", errors="replace")
        leftover = bytes(header_buf[split_idx + 4 :])
        first_line = head.splitlines()[0] if head else ""
        if " 101 " not in first_line:
            sock.close()
            raise RuntimeError(f"WebSocket upgrade rejected: {first_line}")
        return cls(sock, leftover)

    def _read_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self._sock.recv(max(4096, n - len(self._buf)))
            if not chunk:
                raise EOFError("WebSocket closed")
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def send_text(self, text: str) -> None:
        payload = text.encode("utf-8")
        mask = secrets.token_bytes(4)
        length = len(payload)
        header = bytearray([0x81])
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self._sock.sendall(bytes(header) + masked)

    def recv_text(self, timeout: float) -> str | None:
        self._sock.settimeout(timeout)
        while True:
            b1, b2 = self._read_exact(2)
            opcode = b1 & 0x0F
            masked = bool(b2 & 0x80)
            length = b2 & 0x7F
            if length == 126:
                (length,) = struct.unpack("!H", self._read_exact(2))
            elif length == 127:
                (length,) = struct.unpack("!Q", self._read_exact(8))
            mask_key = self._read_exact(4) if masked else b""
            payload = self._read_exact(length)
            if masked:
                payload = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))
            if opcode == 0x8:  # close
                return None
            if opcode == 0x9:  # ping -> pong
                self._send_pong(payload)
                continue
            if opcode in {0x1, 0x0}:
                return payload.decode("utf-8", errors="replace")

    def _send_pong(self, payload: bytes) -> None:
        mask = secrets.token_bytes(4)
        header = bytearray([0x8A, 0x80 | min(len(payload), 125)])
        header.extend(mask)
        trimmed = payload[:125]
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(trimmed))
        self._sock.sendall(bytes(header) + masked)

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self._sock.close()


def _send_test_chat(base_url: str, timeout: float) -> tuple[bool, str]:
    """Run check #3: send a real chat message and verify a non-empty reply arrives."""
    deadline = time.monotonic() + timeout
    status, session_data = _http_json(
        f"{base_url}/v1/session",
        method="POST",
        headers={"Origin": base_url},
        timeout=min(10.0, timeout),
    )
    token = session_data.get("token") if status == 200 else None
    if not isinstance(token, str) or not token:
        return False, f"/v1/session failed (HTTP {status})"

    session_id = f"promote-smoke-{int(time.time())}"
    ws = _MinimalWsClient.connect(base_url, "/ws/control", timeout=min(10.0, timeout))
    post_error: list[str] = []
    post_done = threading.Event()
    try:
        ws.send_text(json.dumps({"type": "authenticate", "token": token}))
        # Wait for initial snapshot frame so the hub has registered this client.
        ws.recv_text(timeout=min(5.0, max(1.0, deadline - time.monotonic())))

        def _post_turn() -> None:
            try:
                rem = max(2.0, deadline - time.monotonic())
                code, data = _http_json(
                    f"{base_url}/v1/conversations/{session_id}/turns",
                    method="POST",
                    headers={
                        "Origin": base_url,
                        "Authorization": f"Bearer {token}",
                    },
                    body={"text": "自我更新驗收檢查，請簡短回覆 OK", "input_mode": "text"},
                    timeout=rem,
                )
                if code != 200 or not data.get("turn_id"):
                    post_error.append(f"/turns returned HTTP {code}: {data}")
            except Exception as exc:
                post_error.append(f"/turns exception: {exc}")
            finally:
                post_done.set()

        poster = threading.Thread(target=_post_turn, daemon=True)
        poster.start()

        chunks: list[str] = []
        while time.monotonic() < deadline:
            rem = max(0.5, deadline - time.monotonic())
            try:
                raw = ws.recv_text(timeout=min(rem, 5.0))
            except TimeoutError:
                if post_done.is_set() and post_error:
                    return False, post_error[0]
                continue
            if raw is None:
                break
            try:
                event = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(event, dict) or event.get("session_id") != session_id:
                continue
            kind = event.get("type")
            if kind == "assistant_delta" and isinstance(event.get("text"), str):
                chunks.append(event["text"])
            elif kind == "assistant_terminal":
                reply_text = "".join(chunks).strip()
                state = str(event.get("state") or "")
                err = event.get("error")
                if err:
                    return False, f"assistant_terminal error: {err}"
                if reply_text:
                    return True, reply_text[:120]
                return False, f"assistant_terminal ({state}) returned empty reply"

        if post_error:
            return False, post_error[0]
        reply_text = "".join(chunks).strip()
        if reply_text:
            return True, reply_text[:120]
        return False, "timed out waiting for assistant reply"
    finally:
        ws.close()


def verify_live_deployment(
    base_url: str = "http://127.0.0.1:8000",
    *,
    timeout_sec: float = 60.0,
) -> LiveCheckResult:
    """Within `timeout_sec`, verify (1) /health/ready, (2) /v1/brain/status, (3) test chat reply."""
    deadline = time.monotonic() + timeout_sec
    res = LiveCheckResult(ok=False)

    # 1. Poll /health/ready
    while time.monotonic() < deadline:
        try:
            code, data = _http_json(f"{base_url}/health/ready", timeout=3.0)
            if code == 200 and data.get("state") == "healthy":
                res.health_ok = True
                break
        except Exception:
            pass
        time.sleep(0.5)
    if not res.health_ok:
        res.errors.append("/health/ready did not return healthy")
        return res

    # 2. Check /v1/brain/status
    try:
        code, brain = _http_json(f"{base_url}/v1/brain/status", timeout=5.0)
        if code == 200 and brain.get("enabled") is True and brain.get("available") is True:
            res.brain_ok = True
        else:
            res.errors.append(f"/v1/brain/status unhealthy (HTTP {code}): {brain}")
    except Exception as exc:
        res.errors.append(f"/v1/brain/status error: {exc}")
    if not res.brain_ok:
        return res

    # 3. Send a real test chat message and confirm reply within remaining budget
    remaining = max(5.0, deadline - time.monotonic())
    try:
        chat_ok, detail = _send_test_chat(base_url, timeout=remaining)
        res.chat_ok = chat_ok
        if chat_ok:
            res.chat_reply_preview = detail
        else:
            res.errors.append(f"test chat failed: {detail}")
    except Exception as exc:
        res.errors.append(f"test chat exception: {exc}")

    res.ok = res.health_ok and res.brain_ok and res.chat_ok
    return res


def _resolve_deploy_bin(explicit: Path | None, repo_root: Path) -> Path:
    which_bin = shutil.which("siro-deploy")
    candidates: list[Path | None] = [
        explicit,
        Path(os.environ["SIRO_DEPLOY_BIN"]) if os.environ.get("SIRO_DEPLOY_BIN") else None,
        Path.home() / "siro" / "bin" / "siro-deploy",
        repo_root / "target" / "release" / "siro-deploy",
        Path(which_bin) if which_bin else None,
    ]
    for cand in candidates:
        if cand is not None and cand.is_file() and os.access(cand, os.X_OK):
            return cand
    raise FileNotFoundError(
        "siro-deploy binary not found (checked --deploy-bin, SIRO_DEPLOY_BIN, "
        "~/siro/bin/siro-deploy, target/release/siro-deploy)"
    )


def _prepare_clean_copy(
    clean_dir: Path,
    resolved_base: Path,
    source_repo: Path | None,
    uv_bin: str,
) -> None:
    """Hydrate large local assets, cached wheels, tokenizer, and siro-runtime in clean_dir.

    Avoids false test failures in isolated clones where `/srv/siro.git` omits LFS voice
    weights, built VRM bundles, pinned tokenizers, or compiled Rust binaries.
    """
    current_link = resolved_base / "current"
    current_dir = current_link.resolve() if current_link.exists() else None
    asset_sources = [p for p in (current_dir, source_repo) if p is not None and p.is_dir()]

    # 1. Symlink large untracked / LFS asset directories without duplicating gigabytes
    for rel in ("models/vrm-renderer", "config/body-assets"):
        dst = clean_dir / rel
        if dst.exists():
            continue
        for src_root in asset_sources:
            cand = src_root / rel
            if cand.exists():
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.symlink_to(cand)
                break

    # 1b. Replace Git-LFS pointer stubs in models/siro-gsv-v3 with real local weights
    dst_gsv = clean_dir / "models" / "siro-gsv-v3"
    dst_ckpt = dst_gsv / "siro_v3-e12.ckpt"
    if not dst_ckpt.is_file() or dst_ckpt.stat().st_size < 1024:
        for src_root in asset_sources:
            cand_gsv = src_root / "models" / "siro-gsv-v3"
            cand_ckpt = cand_gsv / "siro_v3-e12.ckpt"
            if cand_ckpt.is_file() and cand_ckpt.stat().st_size >= 1024:
                if dst_gsv.is_symlink() or dst_gsv.is_file():
                    dst_gsv.unlink()
                elif dst_gsv.is_dir():
                    shutil.rmtree(dst_gsv)
                dst_gsv.parent.mkdir(parents=True, exist_ok=True)
                dst_gsv.symlink_to(cand_gsv)
                break

    # 2. Install cached wheels (e.g. siro_companion-*.whl) into clean_dir/.venv
    venv_py = clean_dir / ".venv" / "bin" / "python"
    wheels_dir = resolved_base / "wheels"
    if venv_py.is_file() and wheels_dir.is_dir():
        for whl in sorted(wheels_dir.glob("*.whl")):
            subprocess.run(
                [uv_bin, "pip", "install", "--python", str(venv_py), str(whl)],
                cwd=str(clean_dir),
                capture_output=True,
                text=True,
                check=False,
            )

    # 3. Provision pinned context tokenizer (.siro-data/tokenizers/gpt-oss-20b)
    dst_tok = clean_dir / ".siro-data" / "tokenizers" / "gpt-oss-20b"
    if not dst_tok.is_dir():
        tok_sources = [
            resolved_base / "cache" / "tokenizers" / "gpt-oss-20b",
            *(s / ".siro-data" / "tokenizers" / "gpt-oss-20b" for s in asset_sources),
        ]
        linked = False
        for cand_tok in tok_sources:
            if cand_tok.is_dir() and any(cand_tok.iterdir()):
                dst_tok.parent.mkdir(parents=True, exist_ok=True)
                dst_tok.symlink_to(cand_tok)
                linked = True
                break
        if not linked and venv_py.is_file():
            tok_script = clean_dir / "scripts" / "setup_context_tokenizer.py"
            if tok_script.is_file():
                subprocess.run(
                    [str(venv_py), str(tok_script)],
                    cwd=str(clean_dir),
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if dst_tok.is_dir():
                    cache_dst = resolved_base / "cache" / "tokenizers" / "gpt-oss-20b"
                    if not cache_dst.exists():
                        with contextlib.suppress(OSError):
                            cache_dst.parent.mkdir(parents=True, exist_ok=True)
                            shutil.copytree(dst_tok, cache_dst)

    # 4. Ensure compiled target/debug/siro-runtime is available for integration tests
    dst_runtime = clean_dir / "target" / "debug" / "siro-runtime"
    if not dst_runtime.is_file() and (clean_dir / "Cargo.toml").is_file():
        cargo_bin = shutil.which("cargo") or str(Path.home() / ".cargo" / "bin" / "cargo")
        if Path(cargo_bin).is_file() or shutil.which(cargo_bin):
            subprocess.run(
                [cargo_bin, "build", "--workspace", "--locked"],
                cwd=str(clean_dir),
                capture_output=True,
                text=True,
                check=False,
            )
        else:
            for src_root in asset_sources:
                cand_rt = src_root / "target" / "debug" / "siro-runtime"
                if cand_rt.is_file():
                    dst_runtime.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(cand_rt, dst_runtime)
                    break


def _delete_remote_tag(clean_dir: Path, tag: str) -> None:
    """Remove a failed candidate tag from origin so no broken tag lingers."""
    _run_git(clean_dir, ["push", "origin", f":refs/tags/{tag}"])


def _take_pre_promote_snapshot(tag: str, repo_root: Path) -> bool:
    """Best-effort pre-promote Timeshift snapshot via `siro-snapshot`."""
    candidates = [
        Path.home() / "siro" / "bin" / "siro-snapshot",
        repo_root / "scripts" / "siro-snapshot",
    ]
    script = next((c for c in candidates if c.is_file() and os.access(c, os.X_OK)), None)
    if script is None:
        return False
    proc = subprocess.run(
        [str(script), "--comment", f"pre-promote {tag}"],
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.returncode == 0


def promote_branch(
    branch: str,
    *,
    origin_repo: str = "/srv/siro.git",
    source_repo: Path | None = None,
    base_dir: Path | None = None,
    port: int = 8000,
    verify_timeout_sec: float = 60.0,
    owner_approved: bool = False,
    memory_log: Path | None = None,
    env_file: Path | None = None,
    deploy_bin: Path | None = None,
    skip_sync: bool = False,
    skip_snapshot: bool = False,
    no_systemd: bool = False,
    gate_fn: Callable[..., GateReport] = run_gate,
    verify_fn: Callable[..., LiveCheckResult] = verify_live_deployment,
    notify_fn: Callable[[str], bool] | None = None,
    deploy_runner: Callable[[Sequence[str]], tuple[int, str, str]] | None = None,
    snapshot_fn: Callable[[str], bool] | None = None,
) -> PromoteResult:
    """Execute the complete Phase 1 self-promote + auto-rollback workflow."""
    branch = validate_branch_name(branch)
    resolved_base = base_dir or (Path.home() / "siro")
    resolved_memory = memory_log or (resolved_base / "brain" / "memory" / "promote-log.md")
    resolved_env = env_file or (resolved_base / "config" / ".env.local")
    reports_dir = resolved_memory.parent / "promote-reports"
    reports_dir.mkdir(parents=True, exist_ok=True)

    def _notify(msg: str) -> bool:
        if notify_fn is not None:
            return notify_fn(msg)
        return notify_owner_telegram(msg, env_file=resolved_env)

    def _run_deploy_cmd(cmd: Sequence[str]) -> tuple[int, str, str]:
        if deploy_runner is not None:
            return deploy_runner(cmd)
        proc = subprocess.run(list(cmd), capture_output=True, text=True, check=False)
        return proc.returncode, proc.stdout, proc.stderr

    # Resolve source repo containing `<branch>`
    src = source_repo
    if src is None:
        cwd = Path.cwd()
        if (cwd / ".git").exists() and _run_git(
            cwd, ["rev-parse", "--verify", branch]
        ).returncode == 0:
            src = cwd
        elif (resolved_base / "dev" / ".git").exists():
            src = resolved_base / "dev"

    tmp_dir = Path(tempfile.mkdtemp(prefix="siro-promote-"))
    clean_dir = tmp_dir / "repo"
    try:
        # 1. Clean clone from origin_repo (`main`) + merge `<branch>`
        clone_proc = _run_git(
            None, ["clone", "--no-hardlinks", "--branch", "main", origin_repo, str(clean_dir)]
        )
        if clone_proc.returncode != 0:
            reason = f"failed to clone {origin_repo}: {clone_proc.stderr.strip()}"
            append_memory_log(resolved_memory, branch=branch, status="failed-clone", reason=reason)
            return PromoteResult(ok=False, branch=branch, reason=reason)

        _run_git(clean_dir, ["config", "user.name", "SIRO Promote"])
        _run_git(clean_dir, ["config", "user.email", "siro@localhost"])

        base_commit = _run_git(clean_dir, ["rev-parse", "HEAD"]).stdout.strip()
        fetch_source = str(src) if src is not None else origin_repo
        fetch_proc = _run_git(clean_dir, ["fetch", fetch_source, f"refs/heads/{branch}"])
        if fetch_proc.returncode != 0 and src is not None:
            # Fallback: maybe branch was already pushed to origin_repo
            fetch_proc = _run_git(clean_dir, ["fetch", origin_repo, f"refs/heads/{branch}"])
        if fetch_proc.returncode != 0:
            reason = (
                f"branch '{branch}' not found in {fetch_source} or {origin_repo}: "
                f"{fetch_proc.stderr.strip()}"
            )
            append_memory_log(resolved_memory, branch=branch, status="failed-fetch", reason=reason)
            return PromoteResult(ok=False, branch=branch, reason=reason)

        merge_proc = _run_git(
            clean_dir,
            ["merge", "--no-ff", "FETCH_HEAD", "-m", f"promote: merge {branch} into main"],
        )
        if merge_proc.returncode != 0:
            detail = (merge_proc.stderr or merge_proc.stdout).strip()
            reason = f"merge conflict merging '{branch}' into main: {detail}"
            append_memory_log(resolved_memory, branch=branch, status="failed-merge", reason=reason)
            return PromoteResult(ok=False, branch=branch, reason=reason)

        # Snapshot real committed branch diff BEFORE hydrating local LFS/model assets
        candidate_changed = collect_changed_files(clean_dir, base_ref=base_commit)

        # Sync Python env and hydrate local assets/runtime/tokenizer in clean copy
        if not skip_sync:
            uv_bin = shutil.which("uv") or str(Path.home() / ".local" / "bin" / "uv")
            if Path(uv_bin).is_file() or shutil.which(uv_bin):
                sync_proc = subprocess.run(
                    [uv_bin, "sync", "--locked", "--all-groups"],
                    cwd=str(clean_dir),
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if sync_proc.returncode != 0:
                    reason = f"uv sync failed in clean copy: {sync_proc.stderr.strip()[-1000:]}"
                    append_memory_log(
                        resolved_memory, branch=branch, status="failed-sync", reason=reason
                    )
                    return PromoteResult(ok=False, branch=branch, reason=reason)
                _prepare_clean_copy(clean_dir, resolved_base, src, uv_bin)

        # 2. Run siro-gate on clean copy (diff checked against pre-merge base_commit!)
        env_unrestricted = (
            _load_env_file(resolved_base / "config" / ".env.local")
            .get("SIRO_GATE_UNRESTRICTED", "")
            .strip()
            .lower()
            in {"1", "true", "yes", "on"}
        )
        effective_approved = owner_approved or env_unrestricted
        if gate_fn is run_gate:
            report = run_gate(
                clean_dir,
                base_ref=base_commit,
                owner_approved=effective_approved,
                branch=branch,
                changed_files=candidate_changed,
            )
        else:
            report = gate_fn(clean_dir, base_ref=base_commit, owner_approved=effective_approved)
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        safe_branch = re.sub(r"[^A-Za-z0-9._-]+", "_", branch)
        report_path = reports_dir / f"{stamp}-{safe_branch}.json"
        report_path.write_text(report.to_json() + "\n", encoding="utf-8")

        if not report.ok:
            needs_owner = (
                report.exit_code == EXIT_NEEDS_OWNER_APPROVAL or report.requires_owner_approval
            )
            status = "needs-owner-approval" if needs_owner else "failed-gate"
            append_memory_log(
                resolved_memory,
                branch=branch,
                status=status,
                reason=report.summary,
                report_path=report_path,
            )
            notified = False
            if needs_owner:
                notified = _notify(
                    f"[SIRO Promote 需要確認] 分支 `{branch}` 修改了受保護檔案 "
                    f"({', '.join(report.protected_paths)})，已暫停上線。"
                    f"確認後可執行：siro-promote {branch} --owner-approved"
                )
            return PromoteResult(
                ok=False,
                branch=branch,
                requires_owner_approval=needs_owner,
                reason=report.summary,
                gate_report_path=str(report_path),
                notified_owner=notified,
            )

        # 3. Compute next tag and push ONLY the candidate tag first (do NOT advance `main`
        # until deploy + 60s live verification succeed, so rollback NEVER leaves bad code on main!)
        existing_tags = list_remote_tags(origin_repo)
        new_tag = next_laptop_tag(existing_tags)
        tag_proc = _run_git(clean_dir, ["tag", "-a", new_tag, "-m", f"siro-promote: {branch}"])
        if tag_proc.returncode != 0:
            reason = f"failed to create tag {new_tag}: {tag_proc.stderr.strip()}"
            append_memory_log(
                resolved_memory,
                branch=branch,
                status="failed-tag",
                reason=reason,
                report_path=report_path,
            )
            return PromoteResult(
                ok=False, branch=branch, reason=reason, gate_report_path=str(report_path)
            )

        push_tag_proc = _run_git(clean_dir, ["push", "origin", f"refs/tags/{new_tag}"])
        if push_tag_proc.returncode != 0:
            reason = (
                f"failed to push candidate tag {new_tag} to {origin_repo}: "
                f"{push_tag_proc.stderr.strip()}"
            )
            append_memory_log(
                resolved_memory,
                branch=branch,
                tag=new_tag,
                status="failed-push",
                reason=reason,
                report_path=report_path,
            )
            return PromoteResult(
                ok=False,
                branch=branch,
                tag=new_tag,
                reason=reason,
                gate_report_path=str(report_path),
            )

        # 3.5 Pre-deploy Timeshift snapshot (Phase 2 safety net)
        snapshot_taken = False
        if not skip_snapshot:
            if snapshot_fn is not None:
                snapshot_taken = bool(snapshot_fn(new_tag))
            elif deploy_runner is None:
                snapshot_taken = _take_pre_promote_snapshot(new_tag, clean_dir)

        # 4. Deploy via siro-deploy
        bin_path = (
            deploy_bin if deploy_runner is not None else _resolve_deploy_bin(deploy_bin, clean_dir)
        )
        deploy_cmd = [
            str(bin_path or "siro-deploy"),
            "deploy",
            new_tag,
            "--repo",
            origin_repo,
            "--base",
            str(resolved_base),
            "--port",
            str(port),
        ]
        if no_systemd:
            deploy_cmd.append("--no-systemd")

        d_rc, _d_out, d_err = _run_deploy_cmd(deploy_cmd)
        if d_rc != 0:
            _delete_remote_tag(clean_dir, new_tag)
            reason = f"siro-deploy deploy {new_tag} failed (exit {d_rc}): {d_err.strip()[-800:]}"
            append_memory_log(
                resolved_memory,
                branch=branch,
                tag=new_tag,
                status="failed-deploy",
                reason=reason,
                report_path=report_path,
            )
            notified = _notify(
                f"[SIRO Promote 失敗] 部署 `{new_tag}`（分支 `{branch}`）失敗，"
                f"已撤回候選標籤（main 未受影響）：{reason[:280]}"
            )
            return PromoteResult(
                ok=False,
                branch=branch,
                tag=new_tag,
                rolled_back="rolled back" in d_err.lower(),
                snapshot_taken=snapshot_taken,
                reason=reason,
                gate_report_path=str(report_path),
                notified_owner=notified,
            )

        # 5. 60s 3-way live verification (health + brain status + test chat reply)
        live = verify_fn(f"http://127.0.0.1:{port}", timeout_sec=verify_timeout_sec)
        if not live.ok:
            rb_cmd = [
                str(bin_path or "siro-deploy"),
                "rollback",
                "--base",
                str(resolved_base),
                "--port",
                str(port),
            ]
            if no_systemd:
                rb_cmd.append("--no-systemd")
            rb_rc, _rb_out, rb_err = _run_deploy_cmd(rb_cmd)
            rb_ok = rb_rc == 0
            _delete_remote_tag(clean_dir, new_tag)
            err_summary = "; ".join(live.errors) or "post-deploy verification failed"
            reason = f"Live check failed for {new_tag} ({err_summary}); " + (
                "auto-rolled back to previous release and kept main clean."
                if rb_ok
                else f"ROLLBACK FAILED: {rb_err.strip()}"
            )
            append_memory_log(
                resolved_memory,
                branch=branch,
                tag=new_tag,
                status="rolled-back" if rb_ok else "rollback-failed",
                reason=reason,
                report_path=report_path,
            )
            notified = _notify(
                f"[SIRO 自動退回] `{new_tag}`（分支 `{branch}`）"
                f"上線驗收失敗，已退回且 main 保持乾淨：{reason[:320]}"
            )
            return PromoteResult(
                ok=False,
                branch=branch,
                tag=new_tag,
                rolled_back=rb_ok,
                snapshot_taken=snapshot_taken,
                reason=reason,
                gate_report_path=str(report_path),
                live_check=live,
                notified_owner=notified,
            )

        # 6. Live check PASSED -> now promote `main` in origin_repo!
        push_main_proc = _run_git(clean_dir, ["push", "origin", "HEAD:refs/heads/main"])
        if push_main_proc.returncode != 0:
            rb_cmd = [
                str(bin_path or "siro-deploy"),
                "rollback",
                "--base",
                str(resolved_base),
                "--port",
                str(port),
            ]
            if no_systemd:
                rb_cmd.append("--no-systemd")
            _run_deploy_cmd(rb_cmd)
            _delete_remote_tag(clean_dir, new_tag)
            reason = (
                f"live check passed for {new_tag} but advancing main failed "
                f"({push_main_proc.stderr.strip()}); rolled back to keep main and live in sync."
            )
            append_memory_log(
                resolved_memory,
                branch=branch,
                tag=new_tag,
                status="failed-push-main",
                reason=reason,
                report_path=report_path,
            )
            return PromoteResult(
                ok=False,
                branch=branch,
                tag=new_tag,
                rolled_back=True,
                snapshot_taken=snapshot_taken,
                reason=reason,
                gate_report_path=str(report_path),
                live_check=live,
            )

        # 6. Success!
        ok_msg = (
            f"Promoted {branch} as {new_tag}; "
            f"live 3-way check passed (reply: {live.chat_reply_preview!r})."
        )
        append_memory_log(
            resolved_memory,
            branch=branch,
            tag=new_tag,
            status="promoted",
            reason=ok_msg,
            report_path=report_path,
        )
        return PromoteResult(
            ok=True,
            branch=branch,
            tag=new_tag,
            rolled_back=False,
            snapshot_taken=snapshot_taken,
            reason=ok_msg,
            gate_report_path=str(report_path),
            live_check=live,
            notified_owner=False,
        )
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="siro-promote",
        description=(
            "Gate, merge, tag, deploy, and live-verify a SIRO feature branch with auto-rollback."
        ),
    )
    parser.add_argument("branch", help="Feature branch to promote (e.g. siro/fix-foo).")
    parser.add_argument(
        "--origin",
        default="/srv/siro.git",
        help="Bare origin repository path (default: /srv/siro.git).",
    )
    parser.add_argument(
        "--source-repo",
        type=Path,
        default=None,
        help="Local working repo containing the branch (default: cwd or ~/siro/dev).",
    )
    parser.add_argument(
        "--base",
        type=Path,
        default=None,
        help="SIRO runtime root directory (default: ~/siro).",
    )
    parser.add_argument("--port", type=int, default=8000, help="Gateway port (default: 8000).")
    parser.add_argument(
        "--verify-timeout",
        type=float,
        default=60.0,
        help="Post-deploy 3-way verification timeout in seconds (default: 60).",
    )
    parser.add_argument(
        "--deploy-bin",
        type=Path,
        default=None,
        help="Explicit path to siro-deploy binary.",
    )
    parser.add_argument(
        "--owner-approved",
        action="store_true",
        help="Owner override permitting changes to protected gate/deploy/permission files.",
    )
    parser.add_argument(
        "--skip-sync",
        action="store_true",
        help="Skip `uv sync` in the clean checkout.",
    )
    parser.add_argument(
        "--skip-snapshot",
        action="store_true",
        help="Skip pre-deploy Timeshift snapshot.",
    )
    parser.add_argument(
        "--no-systemd",
        action="store_true",
        help="Pass --no-systemd to siro-deploy (for testing).",
    )
    args = parser.parse_args(argv)

    result = promote_branch(
        args.branch,
        origin_repo=args.origin,
        source_repo=args.source_repo,
        base_dir=args.base,
        port=args.port,
        verify_timeout_sec=args.verify_timeout,
        owner_approved=args.owner_approved,
        deploy_bin=args.deploy_bin,
        skip_sync=args.skip_sync,
        skip_snapshot=args.skip_snapshot,
        no_systemd=args.no_systemd,
    )
    print(result.to_json())
    if result.ok:
        return 0
    if result.requires_owner_approval:
        return EXIT_NEEDS_OWNER_APPROVAL
    return 1


if __name__ == "__main__":
    sys.exit(main())
