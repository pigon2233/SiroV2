"""What SIRO may not do on her own (config/constitution.md rule 3) and where she may not look."""

from __future__ import annotations

import re

# Pressing these needs the owner's yes first (zh-TW / ja / en, the owner's PC is Japanese).
_RISKY = re.compile(
    r"刪除|删除|削除|移除|delete|remove|erase|"
    r"送出|發送|发送|寄出|送信|返信|投稿|send|submit|post|publish|"
    r"付款|支付|支払|購買|購入|下單|注文|結帳|决済|決済|pay|buy|purchase|order|checkout|"
    r"格式化|フォーマット|format|解除安裝|アンインストール|uninstall|"
    r"清空|空にする|empty|永久|完全に|permanent|reset|リセット|初期化|重設",
    re.IGNORECASE,
)
_BLOCKED_PROCESSES = frozenset(
    {"keepass.exe", "keepassxc.exe", "1password.exe", "bitwarden.exe", "regedit.exe", "mmc.exe"}
)
_BLOCKED_TITLE = re.compile(r"銀行|银行|bank|password|パスワード|密碼|密码|credential", re.I)
_SCRIPT_TARGET = re.compile(
    r"(?:^|[\\/])(?:cmd|powershell|pwsh|wscript|cscript|reg|regedit|diskpart|format)(?:\.exe)?$"
    r"|\.(?:bat|cmd|ps1|vbs|js|msi|reg|scr)$",
    re.I,
)
_SECRET = re.compile(r"(?i)(?:sk|gsk|ghp|xox[abp])[-_][A-Za-z0-9_-]{8,}")


def risky_label(name: str) -> bool:
    return bool(_RISKY.search(name or ""))


def window_blocked(process: str, title: str) -> str | None:
    if process.lower() in _BLOCKED_PROCESSES:
        return f"blocked_process:{process}"
    if _BLOCKED_TITLE.search(title or ""):
        return "blocked_title"
    return None


def launch_refused(target: str) -> str | None:
    value = target.strip().strip('"')
    if not value or len(value) > 300:
        return "launch_target_invalid"
    if _SCRIPT_TARGET.search(value):
        return "launch_script_refused"
    return None


def text_refused(text: str) -> str | None:
    return "secret_like_text" if _SECRET.search(text or "") else None


def risky_keys(keys: str) -> bool:
    lowered = keys.lower().replace(" ", "")
    return lowered in {"shift+delete", "alt+f4"} or lowered.endswith("+delete")
