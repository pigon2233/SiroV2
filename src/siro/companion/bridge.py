"""Loader for the Rust PyO3 extension ``siro_companion`` with explicit fallback."""

from __future__ import annotations

import importlib
import logging
from types import ModuleType

log = logging.getLogger("siro.companion.bridge")

_MISSING_ERROR = (
    "SIRO 2.1 Rust extension 'siro_companion' is not installed or failed to load; "
    "build it with `maturin develop -m rust/siro-companion/Cargo.toml`. "
    "Falling back to legacy behavior."
)


def load_native(*, warn_if_missing: bool = False) -> ModuleType | None:
    """Returns the compiled ``siro_companion`` module, or ``None`` if unavailable."""
    try:
        return importlib.import_module("siro_companion")
    except Exception as exc:
        if warn_if_missing:
            log.error("%s (%s: %s)", _MISSING_ERROR, type(exc).__name__, exc)
        return None
