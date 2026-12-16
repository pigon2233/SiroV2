"""Tests for Phase 1 self-upgrade pipeline (siro-gate & siro-promote)."""

from __future__ import annotations

import base64
import hashlib
import json
import socket
import struct
import subprocess
import threading
from pathlib import Path

import pytest

from siro.self_upgrade.gate import (
    EXIT_GATE_FAILED,
    EXIT_NEEDS_OWNER_APPROVAL,
    EXIT_OK,
    GateReport,
    GateStep,
    collect_changed_files,
    find_protected_paths,
    run_gate,
    verify_owner_approval,
)
from siro.self_upgrade.promote import (
    LiveCheckResult,
    _prepare_clean_copy,
    list_remote_tags,
    next_laptop_tag,
    promote_branch,
    validate_branch_name,
    verify_live_deployment,
)


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_bare_and_dev(tmp_path: Path) -> tuple[Path, Path]:
    bare = tmp_path / "siro.git"
    bare.mkdir()
    _git(bare, "init", "--bare", "--initial-branch=main")

    seed = tmp_path / "seed"
    seed.mkdir()
    _git(seed, "init", "--initial-branch=main")
    _git(seed, "config", "user.name", "Test")
    _git(seed, "config", "user.email", "test@localhost")
    (seed / "README.md").write_text("hello siro\n", encoding="utf-8")
    (seed / "scripts").mkdir()
    (seed / "scripts" / "siro-gate").write_text("#!/usr/bin/env python3\n", encoding="utf-8")
    _git(seed, "add", ".")
    _git(seed, "commit", "-m", "initial")
    _git(seed, "tag", "v0.1.15-laptop")
    _git(seed, "remote", "add", "origin", str(bare))
    _git(seed, "push", "origin", "main", "refs/tags/v0.1.15-laptop")

    dev = tmp_path / "dev"
    subprocess.run(["git", "clone", str(bare), str(dev)], check=True, capture_output=True)
    _git(dev, "config", "user.name", "SIRO")
    _git(dev, "config", "user.email", "siro@localhost")
    return bare, dev


def test_find_protected_paths_catches_brakes_and_ignores_normal_code() -> None:
    changed = [
        "src/siro/brain/service.py",
        "scripts/siro-gate",
        "scripts/siro-promote",
        "scripts/ops/setup-phase1-git.sh",
        "tools/siro-deploy/src/lib.rs",
        "config/core_stance.yaml",
        "config/siro-os/sway-siro-os.conf",
        "etc/sudoers.d/siro",
        "tests/test_something.py",
    ]
    hits = find_protected_paths(changed)
    assert hits == [
        "config/core_stance.yaml",
        "config/siro-os/sway-siro-os.conf",
        "etc/sudoers.d/siro",
        "scripts/ops/setup-phase1-git.sh",
        "scripts/siro-gate",
        "scripts/siro-promote",
        "tools/siro-deploy/src/lib.rs",
    ]
    assert find_protected_paths(["src/siro/brain/service.py", "tests/test_brain.py"]) == []


def test_collect_changed_files_preserves_leading_chars_on_unstaged_edits(tmp_path: Path) -> None:
    _bare, dev = _init_bare_and_dev(tmp_path)
    (dev / "README.md").write_text("edited unstaged\n", encoding="utf-8")
    (dev / "scripts" / "new_helper.py").write_text("x = 1\n", encoding="utf-8")
    changed = collect_changed_files(dev, base_ref="main")
    assert "README.md" in changed
    assert "scripts/new_helper.py" in changed


def test_run_gate_blocks_protected_paths_unless_owner_approved(tmp_path: Path) -> None:
    calls: list[list[str]] = []

    def fake_runner(cmd: object, cwd: Path) -> tuple[int, str, str]:
        calls.append(list(cmd))  # type: ignore[arg-type]
        return 0, "ok", ""

    steps = [GateStep("ruff", ("ruff", "check"), tmp_path)]

    blocked = run_gate(
        tmp_path,
        steps=steps,
        runner=fake_runner,
        changed_files=["scripts/siro-gate"],
        owner_approved=False,
    )
    assert blocked.ok is False
    assert blocked.exit_code == EXIT_NEEDS_OWNER_APPROVAL
    assert blocked.requires_owner_approval is True
    assert blocked.protected_paths == ["scripts/siro-gate"]
    assert calls == []  # failed fast without running checks

    approved = run_gate(
        tmp_path,
        steps=steps,
        runner=fake_runner,
        changed_files=["scripts/siro-gate"],
        owner_approved=True,
    )
    assert approved.ok is True
    assert approved.exit_code == EXIT_OK
    assert approved.owner_approved is True
    assert len(calls) == 1


def test_run_gate_reports_pass_and_failure_json(tmp_path: Path) -> None:
    steps = [
        GateStep("ruff", ("ruff",), tmp_path),
        GateStep("mypy", ("mypy",), tmp_path),
        GateStep("pytest", ("pytest",), tmp_path),
    ]

    def failing_runner(cmd: object, cwd: Path) -> tuple[int, str, str]:
        name = next(iter(cmd))  # type: ignore[call-overload]
        if name == "mypy":
            return 1, "", "error: incompatible type"
        return 0, "passed", ""

    report = run_gate(
        tmp_path,
        steps=steps,
        runner=failing_runner,
        changed_files=["src/siro/brain/service.py"],
    )
    assert report.ok is False
    assert report.exit_code == EXIT_GATE_FAILED
    assert "mypy" in report.summary
    parsed = json.loads(report.to_json())
    assert [s["status"] for s in parsed["steps"]] == ["passed", "failed", "passed"]
    assert "incompatible type" in parsed["steps"][1]["stderr_tail"]


def test_next_laptop_tag_and_branch_validation() -> None:
    assert next_laptop_tag([]) == "v0.1.0-laptop"
    assert (
        next_laptop_tag(["refs/tags/v0.1.9-laptop", "refs/tags/v0.1.15-laptop", "v9.9.9"])
        == "v0.1.16-laptop"
    )
    assert validate_branch_name("siro/fix-bug") == "siro/fix-bug"
    for bad in ["main", "master", "HEAD", "", "../bad", "-flag"]:
        with pytest.raises(ValueError):
            validate_branch_name(bad)


def test_promote_branch_happy_path(tmp_path: Path) -> None:
    bare, dev = _init_bare_and_dev(tmp_path)
    _git(dev, "checkout", "-b", "siro/fix-readme")
    (dev / "README.md").write_text("hello siro v2\n", encoding="utf-8")
    _git(dev, "add", "README.md")
    _git(dev, "commit", "-m", "fix readme")

    deploy_calls: list[list[str]] = []
    notifications: list[str] = []

    def fake_gate(repo_dir: Path, *, base_ref: str, owner_approved: bool) -> GateReport:
        # Must run on a clean copy, not the live dev workspace
        assert repo_dir != dev
        assert (repo_dir / "README.md").read_text(encoding="utf-8") == "hello siro v2\n"
        return GateReport(
            ok=True,
            exit_code=EXIT_OK,
            timestamp="2026-12-16T00:00:00Z",
            repo_dir=str(repo_dir),
            base_ref=base_ref,
            head_commit="abc",
            summary="All checks passed.",
        )

    def fake_deploy(cmd: object) -> tuple[int, str, str]:
        deploy_calls.append(list(cmd))  # type: ignore[arg-type]
        return 0, "Deploy complete", ""

    def fake_verify(base_url: str, *, timeout_sec: float) -> LiveCheckResult:
        return LiveCheckResult(
            ok=True, health_ok=True, brain_ok=True, chat_ok=True, chat_reply_preview="OK"
        )

    memory_log = tmp_path / "memory" / "promote-log.md"
    res = promote_branch(
        "siro/fix-readme",
        origin_repo=str(bare),
        source_repo=dev,
        base_dir=tmp_path / "siro",
        memory_log=memory_log,
        skip_sync=True,
        no_systemd=True,
        gate_fn=fake_gate,
        verify_fn=fake_verify,
        notify_fn=lambda msg: (notifications.append(msg), True)[1],
        deploy_runner=fake_deploy,
    )

    assert res.ok is True
    assert res.tag == "v0.1.16-laptop"
    assert res.rolled_back is False
    assert "refs/tags/v0.1.16-laptop" in list_remote_tags(str(bare))
    assert len(deploy_calls) == 1
    assert deploy_calls[0][1:3] == ["deploy", "v0.1.16-laptop"]
    assert memory_log.is_file()
    assert "promoted" in memory_log.read_text(encoding="utf-8")
    assert notifications == []


def test_promote_branch_stops_on_gate_failure_and_logs_to_memory(tmp_path: Path) -> None:
    bare, dev = _init_bare_and_dev(tmp_path)
    _git(dev, "checkout", "-b", "siro/broken-test")
    (dev / "README.md").write_text("broken\n", encoding="utf-8")
    _git(dev, "add", "README.md")
    _git(dev, "commit", "-m", "break test")

    deploy_calls: list[list[str]] = []
    memory_log = tmp_path / "memory" / "promote-log.md"

    def failing_gate(repo_dir: Path, *, base_ref: str, owner_approved: bool) -> GateReport:
        return GateReport(
            ok=False,
            exit_code=EXIT_GATE_FAILED,
            timestamp="2026-12-16T00:00:00Z",
            repo_dir=str(repo_dir),
            base_ref=base_ref,
            head_commit="abc",
            summary="Gate failed in: pytest.",
        )

    res = promote_branch(
        "siro/broken-test",
        origin_repo=str(bare),
        source_repo=dev,
        base_dir=tmp_path / "siro",
        memory_log=memory_log,
        skip_sync=True,
        gate_fn=failing_gate,
        deploy_runner=lambda cmd: (deploy_calls.append(list(cmd)), (0, "", ""))[1],
    )

    assert res.ok is False
    assert res.tag is None
    assert deploy_calls == []
    assert "refs/tags/v0.1.16-laptop" not in list_remote_tags(str(bare))
    log_text = memory_log.read_text(encoding="utf-8")
    assert "failed-gate" in log_text
    assert "Gate failed in: pytest." in log_text


def test_promote_branch_blocks_protected_path_and_notifies_owner(tmp_path: Path) -> None:
    bare, dev = _init_bare_and_dev(tmp_path)
    _git(dev, "checkout", "-b", "siro/tamper-gate")
    (dev / "scripts" / "siro-gate").write_text(
        "#!/usr/bin/env python3\n# tampered\n", encoding="utf-8"
    )
    _git(dev, "add", "scripts/siro-gate")
    _git(dev, "commit", "-m", "tamper gate")

    notifications: list[str] = []
    deploy_calls: list[list[str]] = []
    memory_log = tmp_path / "memory" / "promote-log.md"

    # Use REAL run_gate to prove the protection rule triggers end-to-end on the merged diff!
    res = promote_branch(
        "siro/tamper-gate",
        origin_repo=str(bare),
        source_repo=dev,
        base_dir=tmp_path / "siro",
        memory_log=memory_log,
        skip_sync=True,
        gate_fn=run_gate,
        notify_fn=lambda msg: (notifications.append(msg), True)[1],
        deploy_runner=lambda cmd: (deploy_calls.append(list(cmd)), (0, "", ""))[1],
    )

    assert res.ok is False
    assert res.requires_owner_approval is True
    assert res.notified_owner is True
    assert deploy_calls == []
    assert len(notifications) == 1
    assert "scripts/siro-gate" in notifications[0]
    assert "refs/tags/v0.1.16-laptop" not in list_remote_tags(str(bare))


def test_promote_branch_auto_rollbacks_and_notifies_when_live_check_fails(tmp_path: Path) -> None:
    bare, dev = _init_bare_and_dev(tmp_path)
    _git(dev, "checkout", "-b", "siro/bad-live")
    (dev / "README.md").write_text("bad runtime\n", encoding="utf-8")
    _git(dev, "add", "README.md")
    _git(dev, "commit", "-m", "bad runtime")

    deploy_calls: list[list[str]] = []
    notifications: list[str] = []
    memory_log = tmp_path / "memory" / "promote-log.md"

    def passing_gate(repo_dir: Path, *, base_ref: str, owner_approved: bool) -> GateReport:
        return GateReport(
            ok=True,
            exit_code=EXIT_OK,
            timestamp="2026-12-16T00:00:00Z",
            repo_dir=str(repo_dir),
            base_ref=base_ref,
            head_commit="abc",
            summary="All checks passed.",
        )

    def failing_live(base_url: str, *, timeout_sec: float) -> LiveCheckResult:
        return LiveCheckResult(
            ok=False,
            health_ok=True,
            brain_ok=True,
            chat_ok=False,
            errors=["test chat failed: assistant_terminal error: boom"],
        )

    main_before = _git(bare, "rev-parse", "refs/heads/main")
    res = promote_branch(
        "siro/bad-live",
        origin_repo=str(bare),
        source_repo=dev,
        base_dir=tmp_path / "siro",
        memory_log=memory_log,
        skip_sync=True,
        no_systemd=True,
        gate_fn=passing_gate,
        verify_fn=failing_live,
        notify_fn=lambda msg: (notifications.append(msg), True)[1],
        deploy_runner=lambda cmd: (deploy_calls.append(list(cmd)), (0, "ok", ""))[1],
    )

    assert res.ok is False
    assert res.tag == "v0.1.16-laptop"
    assert res.rolled_back is True
    assert res.notified_owner is True
    assert [c[1] for c in deploy_calls] == ["deploy", "rollback"]
    assert len(notifications) == 1
    assert "自動退回" in notifications[0]
    assert "rolled-back" in memory_log.read_text(encoding="utf-8")
    # Audit fix #2: main MUST NOT be polluted and failed candidate tag MUST be removed!
    assert _git(bare, "rev-parse", "refs/heads/main") == main_before
    assert "refs/tags/v0.1.16-laptop" not in list_remote_tags(str(bare))


def test_verify_owner_approval_blocks_siro_self_approval(tmp_path: Path) -> None:
    approval_dir = tmp_path / "approvals"
    approval_dir.mkdir()
    ok_siro, msg = verify_owner_approval(
        head_commit="abcdef123456",
        branch="siro/tamper",
        approval_dir=approval_dir,
        current_user="siro",
    )
    assert ok_siro is False
    assert "cannot self-approve" in msg

    ok_owner, _ = verify_owner_approval(
        head_commit="abcdef123456",
        branch="siro/tamper",
        approval_dir=approval_dir,
        current_user="jasonliao",
    )
    assert ok_owner is True


def test_prepare_clean_copy_hydrates_models_tokenizer_and_runtime(tmp_path: Path) -> None:
    base = tmp_path / "siro"
    cur = base / "releases" / "v0.1.24-laptop"
    (cur / "models" / "vrm-renderer").mkdir(parents=True)
    (cur / "models" / "vrm-renderer" / "index.html").write_text("ok", encoding="utf-8")
    (cur / "models" / "siro-gsv-v3").mkdir(parents=True)
    (cur / "models" / "siro-gsv-v3" / "siro_v3-e12.ckpt").write_bytes(b"x" * 2048)
    (cur / "config" / "body-assets" / "siro-vrm").mkdir(parents=True)
    (cur / "config" / "body-assets" / "siro-vrm" / "model.vrm").write_bytes(b"vrm")
    (cur / ".siro-data" / "tokenizers" / "gpt-oss-20b").mkdir(parents=True)
    (cur / ".siro-data" / "tokenizers" / "gpt-oss-20b" / "tokenizer.json").write_text(
        "{}", encoding="utf-8"
    )
    (cur / "target" / "debug").mkdir(parents=True)
    (cur / "target" / "debug" / "siro-runtime").write_bytes(b"elf")
    (base / "current").symlink_to(cur)

    clean = tmp_path / "clean"
    (clean / "models" / "siro-gsv-v3").mkdir(parents=True)
    (clean / "models" / "siro-gsv-v3" / "siro_v3-e12.ckpt").write_text(
        "version https://git-lfs.github.com/spec/v1\n", encoding="utf-8"
    )

    _prepare_clean_copy(clean, base, None, "uv")
    assert (clean / "models" / "vrm-renderer" / "index.html").is_file()
    assert (clean / "models" / "siro-gsv-v3" / "siro_v3-e12.ckpt").stat().st_size == 2048
    assert (clean / "config" / "body-assets" / "siro-vrm" / "model.vrm").is_file()
    assert (clean / ".siro-data" / "tokenizers" / "gpt-oss-20b" / "tokenizer.json").is_file()


def _ws_encode_text(text: str) -> bytes:
    payload = text.encode("utf-8")
    n = len(payload)
    if n < 126:
        return bytes([0x81, n]) + payload
    return bytes([0x81, 126]) + struct.pack("!H", n) + payload


def test_verify_live_deployment_real_http_and_ws_loopback() -> None:
    """Exercise verify_live_deployment over real loopback TCP sockets (health + brain + WS chat)."""
    ws_sockets: list[socket.socket] = []
    ws_lock = threading.Lock()
    stop_event = threading.Event()

    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", 0))
    server.listen(16)
    server.settimeout(0.5)
    port = server.getsockname()[1]

    def handle_client(conn: socket.socket) -> None:
        try:
            raw = b""
            while b"\r\n\r\n" not in raw:
                chunk = conn.recv(4096)
                if not chunk:
                    return
                raw += chunk
            head_bytes, _rest = raw.split(b"\r\n\r\n", 1)
            head = head_bytes.decode("latin-1")
            lines = head.splitlines()
            method, path, _ = lines[0].split(" ", 2)
            headers = {
                k.lower(): v.strip()
                for line in lines[1:]
                if ":" in line
                for k, v in [line.split(":", 1)]
            }

            if path == "/ws/control" and headers.get("upgrade", "").lower() == "websocket":
                key = headers["sec-websocket-key"]
                accept = base64.b64encode(
                    hashlib.sha1(
                        (key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")
                    ).digest()
                ).decode("ascii")
                conn.sendall(
                    (
                        "HTTP/1.1 101 Switching Protocols\r\n"
                        "Upgrade: websocket\r\n"
                        "Connection: Upgrade\r\n"
                        f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                    ).encode("ascii")
                )
                # Read client's authenticate frame (small masked frame)
                conn.recv(4096)
                conn.sendall(_ws_encode_text(json.dumps({"type": "snapshot"})))
                with ws_lock:
                    ws_sockets.append(conn)
                while not stop_event.is_set():
                    stop_event.wait(0.05)
                return

            body_json: dict[str, object]
            if path == "/health/ready":
                body_json = {"state": "healthy"}
            elif path == "/v1/brain/status":
                body_json = {"enabled": True, "available": True, "chat_route": "claude-resident"}
            elif path == "/v1/session" and method == "POST":
                body_json = {"token": "test-tok-123"}
            elif (
                path.startswith("/v1/conversations/")
                and path.endswith("/turns")
                and method == "POST"
            ):
                session_id = path.split("/")[3]
                with ws_lock:
                    for ws in list(ws_sockets):
                        ws.sendall(
                            _ws_encode_text(
                                json.dumps(
                                    {
                                        "type": "assistant_delta",
                                        "session_id": session_id,
                                        "text": "OK!",
                                    }
                                )
                            )
                        )
                        ws.sendall(
                            _ws_encode_text(
                                json.dumps(
                                    {
                                        "type": "assistant_terminal",
                                        "session_id": session_id,
                                        "state": "completed",
                                        "error": None,
                                    }
                                )
                            )
                        )
                body_json = {"turn_id": "turn-1"}
            else:
                conn.sendall(
                    b"HTTP/1.1 404 Not Found\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}"
                )
                return

            payload = json.dumps(body_json).encode("utf-8")
            resp_head = (
                "HTTP/1.1 200 OK\r\n"
                "Content-Type: application/json\r\n"
                f"Content-Length: {len(payload)}\r\n"
                "Connection: close\r\n\r\n"
            ).encode("ascii")
            conn.sendall(resp_head + payload)
        finally:
            if conn not in ws_sockets:
                conn.close()

    def serve() -> None:
        while not stop_event.is_set():
            try:
                conn, _ = server.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            threading.Thread(target=handle_client, args=(conn,), daemon=True).start()

    t = threading.Thread(target=serve, daemon=True)
    t.start()
    try:
        result = verify_live_deployment(f"http://127.0.0.1:{port}", timeout_sec=10.0)
        assert result.ok is True, result.errors
        assert result.health_ok is True
        assert result.brain_ok is True
        assert result.chat_ok is True
        assert result.chat_reply_preview == "OK!"
    finally:
        stop_event.set()
        for ws in ws_sockets:
            ws.close()
        server.close()
        t.join(timeout=2.0)
