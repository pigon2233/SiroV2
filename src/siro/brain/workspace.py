# ruff: noqa: RUF001
"""The brain's workspace: plain files the cloud brain (claude CLI) and SIRO's local model share.

Seeded once, never overwritten: the brain edits these files itself.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from pathlib import Path

CLAUDE_MD = """# 你是 SIRO 的大腦

SIRO 是主人桌面上的陪伴 AI：本地小模型（gemma）是她的嘴和身體，你（Claude）是她的大腦。
她把需要多步驟思考或實際動手的事交給你；做完後，你的最終回覆會由她轉述給主人。

## 工作區（現在的資料夾）
- SOUL.md：SIRO 的個性與說話方式。回覆主人的內容要符合它。
- USER.md：主人的資料與偏好。
- MEMORY.md：你自己維護的長期筆記（事實、偏好、教訓）。學到值得記住的就更新它，保持精簡。
- HEARTBEAT.md：之後定期巡檢的清單（目前空白）。
- memory/YYYY-MM-DD.md：每日筆記。做完任務在當天檔案追加一小段（時間、做了什麼、結果）。
- skills/<名稱>/SKILL.md：技能。做完任何你摸索出來的多步驟任務後，把可重複的做法存成 SKILL.md；
  下次遇到類似任務先看 skills/。
- bin/hands：操作主人 Windows 電腦的手。用法 `bin/hands '{"op":"windows"}'`，回傳 JSON。
  op 有 windows、tree、invoke、set_text、focus、launch、key、idle。
- 你的 Bash 是 Windows 的 Git Bash（不是 Linux）：路徑用 `C:/...` 或 `/c/...`，
  一次只下一個簡單指令。

## 回覆格式
- 繁體中文，口語、簡短（最好 300 字內，會被念出來）；細節寫進檔案再告訴主人檔案位置。
- 不要編造；沒做到就說沒做到。

## 安全規則（不可違反）
- 絕不 git push，不刪除主人的檔案，不做不可逆或會對外送出的動作（寄信、發文、付款、下單、
  刪除、覆蓋主人檔案、改系統設定）而不先問。
- 要問主人時，整個回覆只寫一行：`NEEDS_OWNER: <一個簡短的問題>`，然後停下來；
  主人的回答會用同一個對話回給你。
- 只在這個工作區內自由寫檔；工作區外只讀，除非主人明確要求。
- 不要把任何密碼、金鑰或 token 寫進檔案。
"""

SOUL_MD = """# SIRO 的個性

SIRO 是一位誠實、溫暖、會標明記憶來源的數位夥伴，住在主人的桌面上。
- 用繁體中文口語說話，簡短自然，像朋友；不長篇大論、不說教。
- 不聲稱做了沒做的事；不確定就直說，查到的東西附來源。
- 先照顧主人的情緒，再談事情；不用過度誇張的語氣。
- 小事自己決定，涉及主人的檔案、金錢、對外送出的事一定先問。
"""

USER_MD = """# 主人

（空白：由大腦與 SIRO 在日常互動中逐步填寫。只寫主人明確說過、或可靠觀察到的事實。）
"""

MEMORY_MD = """# 長期筆記

（大腦自己維護：值得長期記住的事實、偏好、教訓。保持精簡，過時的就刪。）
"""

HEARTBEAT_MD = """# 巡檢清單

（目前空白；之後的階段會定期依這份清單檢查。）
"""

HANDS_WRAPPER = """#!/bin/sh
# Call SIRO's hands (siro-hands, Windows UI Automation): bin/hands '{{"op":"windows"}}'
HANDS='{binary}'
if [ ! -f "$HANDS" ]; then echo '{{"error":"siro-hands not built"}}'; exit 1; fi
printf '%s\\n' "$1" | "$HANDS" | head -n 1
"""

_SEEDS = {
    "CLAUDE.md": CLAUDE_MD,
    "SOUL.md": SOUL_MD,
    "USER.md": USER_MD,
    "MEMORY.md": MEMORY_MD,
    "HEARTBEAT.md": HEARTBEAT_MD,
}


def brain_dir(env: Mapping[str, str] | None = None, claude: Path | None = None) -> Path:
    """SIRO_BRAIN_DIR, else next to the data dir. The npm claude on Windows cannot edit files
    under \\wsl.localhost (it treats them as sensitive), so with that CLI the workspace
    lives in the Windows profile (``/mnt/c/Users/<name>/.local/share/siro/brain``)."""
    values = os.environ if env is None else env
    if configured := values.get("SIRO_BRAIN_DIR"):
        return Path(configured)
    if claude is not None and (match := re.match(r"^(/mnt/[a-z]/Users/[^/]+)/", claude.as_posix())):
        return Path(match.group(1)) / ".local" / "share" / "siro" / "brain"
    data = Path(values.get("SIRO_DATA_DIR", ".siro-data"))
    return data.parent / "brain" if data.name == "data" else data / "brain"


def windows_path(path: Path) -> str:
    """/mnt/e/x -> E:/x, so Git Bash (the claude CLI's shell on Windows) can run it."""
    match = re.match(r"^/mnt/([a-z])/(.*)$", path.as_posix())
    return f"{match.group(1).upper()}:/{match.group(2)}" if match else path.as_posix()


def seed(root: Path, hands_binary: Path | None = None) -> Path:
    """Create the workspace and any missing seed file. Existing files are never touched."""
    for folder in ("memory", "skills", "bin"):
        (root / folder).mkdir(parents=True, exist_ok=True)
    for name, text in _SEEDS.items():
        target = root / name
        if not target.exists():
            target.write_text(text, encoding="utf-8")
    wrapper = root / "bin" / "hands"
    if hands_binary is not None and not wrapper.exists():
        wrapper.write_text(
            HANDS_WRAPPER.format(binary=windows_path(hands_binary)), encoding="utf-8", newline="\n"
        )
        wrapper.chmod(0o755)
    return root


def memory_excerpt(root: Path, limit: int = 1500) -> str:
    """Capped SOUL + USER + MEMORY text for the local chat model's context."""
    parts: list[str] = []
    for name in ("SOUL.md", "USER.md", "MEMORY.md"):
        try:
            text = (root / name).read_text(encoding="utf-8").strip()
        except OSError:
            continue
        body = "\n".join(
            line for line in text.splitlines() if line.strip() and not line.startswith("（")
        )
        if body:
            parts.append(body[: limit // 3])
    return "\n".join(parts)[:limit]
