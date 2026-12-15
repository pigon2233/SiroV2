"""Independent feature flags for SIRO 2.1 companion modules (all OFF by default)."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass

FLAG_CORE_STANCE = "SIRO_COMPANION_CORE_STANCE"
FLAG_HEARTBEAT_GUARD = "SIRO_COMPANION_HEARTBEAT_GUARD"
FLAG_COOLDOWN_GATE = "SIRO_COMPANION_COOLDOWN_GATE"
FLAG_RHYTHM = "SIRO_COMPANION_RHYTHM"
FLAG_ANTI_SYCOPHANCY = "SIRO_COMPANION_ANTI_SYCOPHANCY"
FLAG_FEP = "SIRO_COMPANION_FEP"
FLAG_TELEMETRY = "SIRO_COMPANION_TELEMETRY"


def _on(env: Mapping[str, str], name: str) -> bool:
    return env.get(name, "0").strip() == "1"


@dataclass(frozen=True, slots=True)
class CompanionFlags:
    core_stance: bool = False
    heartbeat_guard: bool = False
    cooldown_gate: bool = False
    rhythm: bool = False
    anti_sycophancy: bool = False
    fep: bool = False
    telemetry: bool = False

    def any_enabled(self) -> bool:
        return (
            self.core_stance
            or self.heartbeat_guard
            or self.cooldown_gate
            or self.rhythm
            or self.anti_sycophancy
            or self.fep
            or self.telemetry
        )


def flags_from_env(env: Mapping[str, str] | None = None) -> CompanionFlags:
    values = os.environ if env is None else env
    return CompanionFlags(
        core_stance=_on(values, FLAG_CORE_STANCE),
        heartbeat_guard=_on(values, FLAG_HEARTBEAT_GUARD),
        cooldown_gate=_on(values, FLAG_COOLDOWN_GATE),
        rhythm=_on(values, FLAG_RHYTHM),
        anti_sycophancy=_on(values, FLAG_ANTI_SYCOPHANCY),
        fep=_on(values, FLAG_FEP),
        telemetry=_on(values, FLAG_TELEMETRY),
    )
