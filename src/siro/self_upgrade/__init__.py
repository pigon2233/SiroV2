"""SIRO Phase 1 self-upgrade gate and promotion pipeline (stdlib-only)."""

from __future__ import annotations

from siro.self_upgrade.gate import (
    EXIT_GATE_FAILED,
    EXIT_NEEDS_OWNER_APPROVAL,
    EXIT_OK,
    PROTECTED_PATH_PATTERNS,
    GateReport,
    StepResult,
    collect_changed_files,
    find_protected_paths,
    run_gate,
)
from siro.self_upgrade.promote import (
    LiveCheckResult,
    PromoteResult,
    next_laptop_tag,
    promote_branch,
    validate_branch_name,
    verify_live_deployment,
)

__all__ = [
    "EXIT_GATE_FAILED",
    "EXIT_NEEDS_OWNER_APPROVAL",
    "EXIT_OK",
    "PROTECTED_PATH_PATTERNS",
    "GateReport",
    "LiveCheckResult",
    "PromoteResult",
    "StepResult",
    "collect_changed_files",
    "find_protected_paths",
    "next_laptop_tag",
    "promote_branch",
    "run_gate",
    "validate_branch_name",
    "verify_live_deployment",
]
