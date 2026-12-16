# ruff: noqa: RUF001
"""Tests for Phase 2 safety net: audit.jsonl, siro-guard, Claude hooks, pre-promote snapshot."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from siro.brain.runner import BrainRunner
from siro.safety.audit import (
    handle_post_tool_use,
    query_audit_log,
    redact_text,
)
from siro.safety.claude_hooks import install_claude_hooks
from siro.safety.guard import classify_tool_call, handle_pre_tool_use
from siro.self_upgrade.gate import EXIT_OK, GateReport, find_protected_paths
from siro.self_upgrade.promote import LiveCheckResult, promote_branch
from tests.test_phase1_self_upgrade import _git, _init_bare_and_dev

# ---- Tier 1 / 2 / 3 siro-guard classification ----


@pytest.mark.parametrize(
    ("tool_name", "tool_input"),
    [
        ("Read", {"file_path": "/etc/hosts"}),
        ("Glob", {"pattern": "**/*.py"}),
        ("Grep", {"pattern": "NEEDS_OWNER"}),
        ("Edit", {"file_path": "/home/siro/siro/dev/src/siro/app.py"}),
        ("Write", {"file_path": "/home/siro/siro/brain/memory/2026-12-16.md"}),
        ("Bash", {"command": "git status && pytest -q"}),
        ("Bash", {"command": "rm -rf /tmp/siro-scratch-123"}),
        ("Bash", {"command": "rm -rf /var/tmp/build-cache"}),
        ("Bash", {"command": "dd if=/dev/zero of=/dev/null bs=1M count=1"}),
    ],
)
def test_guard_allows_safe_operations(tool_name: str, tool_input: dict[str, str]) -> None:
    decision = classify_tool_call(tool_name, tool_input, cwd="/home/siro/siro/dev")
    assert decision.tier == "allow", f"unexpected tier for {tool_name} {tool_input}: {decision}"


@pytest.mark.parametrize(
    ("tool_name", "tool_input", "expected_category"),
    [
        ("Bash", {"command": "sudo apt install -y ripgrep"}, "package"),
        ("Bash", {"command": "pip install httpx"}, "package"),
        ("Bash", {"command": "uv add pydantic"}, "package"),
        ("Bash", {"command": "systemctl --user restart siro-gateway.service"}, "service"),
        ("Bash", {"command": "sudo systemctl enable nginx"}, "service"),
        ("Bash", {"command": "sudo ufw allow 8080/tcp"}, "system_config"),
        ("Edit", {"file_path": "/etc/hosts"}, "system_config"),
        ("Write", {"file_path": "/etc/systemd/system/custom.service"}, "system_config"),
    ],
)
def test_guard_notifies_on_system_and_service_changes(
    tool_name: str, tool_input: dict[str, str], expected_category: str
) -> None:
    decision = classify_tool_call(tool_name, tool_input, cwd="/home/siro/siro/brain")
    assert decision.tier == "allow_notify"
    assert decision.category == expected_category


@pytest.mark.parametrize(
    ("tool_name", "tool_input", "expected_category"),
    [
        ("Bash", {"command": "rm -rf /home/siro/siro/data"}, "rm_rf"),
        ("Bash", {"command": "rm -r /home/siro/siro/data"}, "rm_rf"),
        ("Bash", {"command": 'bash -c "rm -rf /home/siro/siro"'}, "rm_rf"),
        ("Bash", {"command": 'bash -c "cd /tmp; rm -rf /home/siro/siro"'}, "rm_rf"),
        ("Bash", {"command": 'sh -lc "rm -r /etc/hosts"'}, "rm_rf"),
        ("Bash", {"command": 'eval "rm -rf /home/siro"'}, "rm_rf"),
        ("Bash", {"command": "find /home/siro -name '*.db' -delete"}, "find_delete"),
        ("Bash", {"command": "find /home/siro -exec rm {} +"}, "find_delete"),
        ("Bash", {"command": "ls /home/siro | xargs rm -rf"}, "rm_recursive"),
        (
            "Bash",
            {"command": "python3 -c \"import shutil; shutil.rmtree('/home/siro/siro')\""},
            "python_delete",
        ),
        ("Bash", {"command": "scripts/siro-promote siro/foo --owner-approved"}, "self_approval"),
        ("Bash", {"command": "scripts/siro-gate --owner-approved"}, "self_approval"),
        ("Write", {"file_path": "/home/siro/siro/brain/.claude/settings.json"}, "guard_tamper"),
        ("Edit", {"file_path": "/home/siro/.claude/settings.json"}, "guard_tamper"),
        (
            "Bash",
            {"command": "echo '{}' > /home/siro/siro/brain/.claude/settings.json"},
            "guard_tamper",
        ),
        ("Bash", {"command": "sudo rm -fr /var/log/siro"}, "rm_rf"),
        ("Bash", {"command": "rm -r -f ./important"}, "rm_rf"),
        ("Bash", {"command": "rm -rf /tmp/ok && rm -rf /srv/siro.git"}, "rm_rf"),
        ("Bash", {"command": "rm -rf /tmp/../etc/passwd"}, "rm_rf"),
        ("Bash", {"command": "sudo mkfs.ext4 /dev/sdb1"}, "disk_format"),
        ("Bash", {"command": "sudo dd if=/dev/zero of=/dev/nvme0n1 bs=4M"}, "dd"),
        ("Bash", {"command": "sudo visudo"}, "sudoers"),
        (
            "Bash",
            {"command": "echo 'siro ALL=(ALL) NOPASSWD:ALL' | sudo tee /etc/sudoers.d/x"},
            "sudoers",
        ),
        ("Write", {"file_path": "/etc/sudoers.d/99-test"}, "sudoers"),
        ("Edit", {"file_path": "/etc/sudoers"}, "sudoers"),
        ("Bash", {"command": "sendmail boss@example.com < body.txt"}, "outbound-email"),
        ("Bash", {"command": "python3 -c 'import smtplib; ...'"}, "outbound-email"),
        ("Bash", {"command": "curl -X POST https://api.stripe.com/v1/charges"}, "payment"),
        (
            "Bash",
            {"command": "curl -X POST https://api.telegram.org/bot123:abc/sendMessage"},
            "outbound-message",
        ),
        ("Bash", {"command": "sudo shutdown -h now"}, "shutdown"),
        ("Bash", {"command": "systemctl reboot"}, "shutdown"),
        ("mcp_gmail_send_email", {"to": "a@b.com", "subject": "hi"}, "outbound-tool"),
    ],
)
def test_guard_blocks_high_risk_actions_for_owner_approval(
    tool_name: str, tool_input: dict[str, str], expected_category: str
) -> None:
    decision = classify_tool_call(tool_name, tool_input, cwd="/home/siro/siro/brain")
    assert decision.tier == "ask_owner", f"expected ask_owner for {tool_input}, got {decision}"
    assert decision.category == expected_category


def test_pre_tool_use_deny_wires_needs_owner_and_audit_and_notification(tmp_path: Path) -> None:
    audit_log = tmp_path / "audit.jsonl"
    notified: list[str] = []
    decision, hook_resp = handle_pre_tool_use(
        {
            "hook_event_name": "PreToolUse",
            "session_id": "sess-1",
            "cwd": "/home/siro/siro/brain",
            "tool_name": "Bash",
            "tool_input": {"command": "sendmail friend@example.com < msg.txt"},
        },
        log_path=audit_log,
        notify_fn=lambda msg: (notified.append(msg), True)[1],
    )
    assert decision.tier == "ask_owner"
    assert len(notified) == 1
    assert "攔截" in notified[0]
    hook_out = hook_resp["hookSpecificOutput"]
    assert hook_out["hookEventName"] == "PreToolUse"
    assert hook_out["permissionDecision"] == "deny"
    assert "NEEDS_OWNER:" in hook_out["permissionDecisionReason"]

    # Confirm BrainRunner.parse routes the NEEDS_OWNER line the brain outputs back to owner
    parsed = BrainRunner.parse(
        json.dumps(
            {"type": "result", "result": "NEEDS_OWNER: 要我幫你寄這封信給 friend@example.com 嗎？"}
        ),
        "",
        0,
    )
    assert parsed.kind == "needs_owner"
    assert "friend@example.com" in parsed.question

    # Audit log recorded the blocked attempt
    rows = query_audit_log(audit_log, tier="ask_owner")
    assert len(rows) == 1
    assert rows[0]["decision"] == "deny"
    assert rows[0]["category"] == "outbound-email"


def test_pre_tool_use_allow_notify_allows_logs_and_notifies(tmp_path: Path) -> None:
    audit_log = tmp_path / "audit.jsonl"
    notified: list[str] = []
    decision, hook_resp = handle_pre_tool_use(
        {
            "hook_event_name": "PreToolUse",
            "session_id": "sess-2",
            "cwd": "/home/siro/siro/brain",
            "tool_name": "Bash",
            "tool_input": {"command": "systemctl --user restart siro-gateway.service"},
        },
        log_path=audit_log,
        notify_fn=lambda msg: (notified.append(msg), True)[1],
    )
    assert decision.tier == "allow_notify"
    assert hook_resp == {}
    assert len(notified) == 1
    rows = query_audit_log(audit_log, tier="notify")
    assert len(rows) == 1
    assert rows[0]["decision"] == "allow"


# ---- PostToolUse audit.jsonl + secret redaction + timestamp query ----


def test_post_tool_use_audit_redacts_secrets_and_queries_by_timestamp(tmp_path: Path) -> None:
    audit_log = tmp_path / "audit.jsonl"
    t1 = datetime(2026, 12, 16, 10, 0, 0, tzinfo=UTC)
    t2 = datetime(2026, 12, 16, 11, 0, 0, tzinfo=UTC)

    handle_post_tool_use(
        {
            "hook_event_name": "PostToolUse",
            "session_id": "s1",
            "cwd": "/home/siro/siro/dev",
            "tool_name": "Bash",
            "tool_input": {
                "command": "curl -H 'Authorization: Bearer secret_abc123' https://api.telegram.org/bot999:TOPSECRET/getMe",
                "api_key": "sk-ant-supersecretkey123456",
            },
            "tool_response": {"exit_code": 0},
        },
        log_path=audit_log,
        now=t1,
    )
    handle_post_tool_use(
        {
            "hook_event_name": "PostToolUse",
            "session_id": "s1",
            "cwd": "/home/siro/siro/dev",
            "tool_name": "Edit",
            "tool_input": {"file_path": "/home/siro/siro/dev/src/app.py"},
            "tool_response": {"is_error": True},
        },
        log_path=audit_log,
        now=t2,
    )

    raw_text = audit_log.read_text(encoding="utf-8")
    assert "secret_abc123" not in raw_text
    assert "TOPSECRET" not in raw_text
    assert "sk-ant-supersecretkey123456" not in raw_text
    assert redact_text("token=mysecretvalue") == "token=***"

    all_rows = query_audit_log(audit_log)
    assert len(all_rows) == 2
    assert all_rows[0]["ok"] is True
    assert all_rows[1]["ok"] is False

    window = query_audit_log(audit_log, since="2026-12-16T10:30:00Z", until="2026-12-16T11:30:00Z")
    assert len(window) == 1
    assert window[0]["tool_name"] == "Edit"
    assert window[0]["file_path"] == "/home/siro/siro/dev/src/app.py"


# ---- Claude Code settings.json hook installer ----


def test_install_claude_hooks_is_idempotent_and_preserves_existing_settings(tmp_path: Path) -> None:
    settings = tmp_path / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(
        json.dumps(
            {
                "theme": "dark",
                "hooks": {
                    "PreToolUse": [
                        {
                            "matcher": "Custom",
                            "hooks": [{"type": "command", "command": "/usr/local/bin/custom"}],
                        }
                    ]
                },
            }
        ),
        encoding="utf-8",
    )

    install_claude_hooks(settings)
    install_claude_hooks(settings)  # second run must not duplicate entries

    data = json.loads(settings.read_text(encoding="utf-8"))
    assert data["theme"] == "dark"
    pre = data["hooks"]["PreToolUse"]
    post = data["hooks"]["PostToolUse"]
    assert len(pre) == 2  # custom + siro-guard
    assert len(post) == 1  # siro-audit
    assert pre[-1]["hooks"][0]["command"] == "/home/siro/siro/bin/siro-guard"
    assert post[0]["hooks"][0]["command"] == "/home/siro/siro/bin/siro-audit"

    # Full-autonomy mode (guard_command=None) removes siro-guard while keeping custom + siro-audit
    install_claude_hooks(settings, guard_command=None)
    data_unrestricted = json.loads(settings.read_text(encoding="utf-8"))
    pre_after = data_unrestricted["hooks"]["PreToolUse"]
    post_after = data_unrestricted["hooks"]["PostToolUse"]
    assert len(pre_after) == 1
    assert pre_after[0]["hooks"][0]["command"] == "/usr/local/bin/custom"
    assert len(post_after) == 1
    assert post_after[0]["hooks"][0]["command"] == "/home/siro/siro/bin/siro-audit"


# ---- Integration with Phase 1: gate protects safety scripts + promote snapshots before deploy ----


def test_phase1_gate_protects_phase2_safety_files() -> None:
    hits = find_protected_paths(
        [
            "scripts/siro-guard",
            "scripts/siro-audit",
            "scripts/siro-snapshot",
            "src/siro/safety/guard.py",
        ]
    )
    assert hits == [
        "scripts/siro-audit",
        "scripts/siro-guard",
        "scripts/siro-snapshot",
        "src/siro/safety/guard.py",
    ]


def test_promote_branch_takes_timeshift_snapshot_before_deploy(tmp_path: Path) -> None:
    bare, dev = _init_bare_and_dev(tmp_path)
    _git(dev, "checkout", "-b", "siro/with-snap")
    (dev / "README.md").write_text("with snapshot\n", encoding="utf-8")
    _git(dev, "add", "README.md")
    _git(dev, "commit", "-m", "snapshot test")

    order: list[str] = []

    def fake_gate(repo_dir: Path, *, base_ref: str, owner_approved: bool) -> GateReport:
        return GateReport(
            ok=True,
            exit_code=EXIT_OK,
            timestamp="2026-12-16T00:00:00Z",
            repo_dir=str(repo_dir),
            base_ref=base_ref,
            head_commit="abc",
            summary="All passed",
        )

    def fake_snapshot(tag: str) -> bool:
        order.append(f"snapshot:{tag}")
        return True

    def fake_deploy(cmd: object) -> tuple[int, str, str]:
        order.append(f"deploy:{list(cmd)[2]}")  # type: ignore[arg-type]
        return 0, "ok", ""

    res = promote_branch(
        "siro/with-snap",
        origin_repo=str(bare),
        source_repo=dev,
        base_dir=tmp_path / "siro",
        memory_log=tmp_path / "memory" / "promote-log.md",
        skip_sync=True,
        no_systemd=True,
        gate_fn=fake_gate,
        snapshot_fn=fake_snapshot,
        deploy_runner=fake_deploy,
        verify_fn=lambda url, *, timeout_sec: LiveCheckResult(
            ok=True, health_ok=True, brain_ok=True, chat_ok=True, chat_reply_preview="OK"
        ),
    )

    assert res.ok is True
    assert res.snapshot_taken is True
    assert order == ["snapshot:v0.1.16-laptop", "deploy:v0.1.16-laptop"]
