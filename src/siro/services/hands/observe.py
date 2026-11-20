"""Turn siro-hands output into a short text view the decision model can read."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

MAX_WINDOWS = 15
MAX_ELEMENTS = 120
_SKIP_ROLES = frozenset({"titlebar"})


def windows_text(windows: Sequence[Mapping[str, Any]]) -> str:
    lines = []
    for window in windows[:MAX_WINDOWS]:
        mark = "★前景 " if window.get("foreground") else ""
        process, title = window.get("process", ""), window.get("title", "")
        lines.append(f"- {mark}hwnd={window['hwnd']} {process} 「{title}」")
    return "\n".join(lines) or "(沒有視窗)"


def tree_text(tree: Mapping[str, Any]) -> str:
    lines = [f"視窗 hwnd={tree.get('hwnd')} {tree.get('process', '')} 「{tree.get('title', '')}」"]
    shown = 0
    for element in tree.get("elements", []):
        if shown >= MAX_ELEMENTS:
            lines.append("…(還有更多元件)")
            break
        role = element.get("role", "")
        actions = element.get("actions") or []
        name = element.get("name", "")
        if role in _SKIP_ROLES or (not actions and not name):
            continue
        value = element.get("value")
        parts = [f"[{element['id']}]", role]
        if name:
            parts.append(f"「{name}」")
        if value:
            parts.append(f"值=「{str(value)[:80]}」")
        if actions:
            parts.append("{" + ",".join(actions) + "}")
        if not element.get("enabled", True):
            parts.append("(停用)")
        lines.append("  " * min(int(element.get("depth", 0)), 6) + " ".join(parts))
        shown += 1
    return "\n".join(lines)


def signature(tree: Mapping[str, Any]) -> tuple[Any, ...]:
    """Cheap fingerprint: did anything visible change after an action?"""
    return (
        tree.get("hwnd"),
        tree.get("title"),
        tuple(
            (e.get("role"), e.get("name"), e.get("value"))
            for e in tree.get("elements", [])[:MAX_ELEMENTS]
        ),
    )
