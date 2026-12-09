# ruff: noqa: RUF001
"""How SIRO addresses the person she lives with (`SIRO_OWNER_NAME`).

Prompts use 主人 / owner as the role word for that person. When a name is configured she must
call them by it and never say 主人 to them. Unset keeps the historical wording on every host.
"""

from __future__ import annotations

import os
from collections.abc import Mapping

_MAX_NAME = 20


def owner_name(env: Mapping[str, str] | None = None) -> str:
    """The configured name, or "" when unset or unusable (too long, multi-line)."""
    value = (os.environ if env is None else env).get("SIRO_OWNER_NAME", "").strip()
    if not value or len(value) > _MAX_NAME or any(c in value for c in "\r\n\t"):
        return ""
    return value


def address_as(env: Mapping[str, str] | None = None) -> str:
    """What she calls that person in her own words: the name, else 主人."""
    return owner_name(env) or "主人"


def address_rule(env: Mapping[str, str] | None = None) -> str:
    """One prompt line fixing the form of address; "" when no name is configured."""
    name = owner_name(env)
    if not name:
        return ""
    return (
        f"稱呼規則：和你一起生活、跟你說話的這個人叫「{name}」。跟他說話或提到他時一律叫「{name}」，"
        f"絕對不要叫「主人」。提示、記憶或資料裡的「主人」「owner」都是指{name}，只是角色名稱，不是稱呼。"
    )
