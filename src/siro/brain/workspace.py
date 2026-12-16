# ruff: noqa: RUF001
"""The brain's workspace: plain files the cloud brain (claude CLI) and SIRO's local model share.

Seeded once, never overwritten: the brain edits these files itself.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path

from siro.host import resolve_brain_dir

CLAUDE_MD = """# 你是 SIRO 的大腦

SIRO 是主人桌面上的陪伴 AI：本地小模型是她的嘴和身體，你（Claude）是她的大腦。
她把需要多步驟思考或實際動手的事交給你；做完後，你的最終回覆會由她轉述給主人。
稱呼主人時用系統提示給的名字；沒有給才用「主人」。

## 環境
- 先用實測確認作業系統與 shell（例如 `uname -a`），不要假設；筆記裡記下的實測結果優先。
- 只有 bin/hands 存在時才有「手」（操作 Windows 畫面）；沒有就不要假設有。

## 工作區（現在的資料夾）
- SOUL.md：SIRO 的個性與說話方式。回覆主人的內容要符合它。
- USER.md：主人的資料與偏好（只寫他明說或可靠觀察到的）。
- MEMORY.md：長期筆記（事實、決定、教訓）。
- HEARTBEAT.md：定期巡檢清單。
- memory/YYYY-MM-DD.md：每日筆記。
- .claude/skills/<名稱>/SKILL.md：Claude Code 原生可重複技能（附 scripts/ 腳本）。

## 自我進化流程（每次都做，不用等人提醒）
開始任務前：讀 MEMORY.md、USER.md，並看一下 .claude/skills/ 的技能；有相符的技能先直接照它做。
完成任務後，依序做這些，沒有值得記的就跳過，不要硬寫：
1. 每日筆記：在 memory/當天.md 追加一段（時間、做了什麼、結果、有沒有驗證）。
2. 長期事實或教訓 → MEMORY.md。一條一行、開頭寫日期；已有的就更新，過時的刪掉。
3. 主人明說的偏好、習慣、稱呼、常被語音辨識聽錯的詞 → USER.md，
   註明日期與來源（他說的／我觀察到的）。推測不能寫成事實；他更正時，直接改掉舊的。
4. 摸索出來、之後會再用到的多步驟做法 → `.claude/skills/<名稱>/SKILL.md`
   （含 YAML frontmatter `name`、`description`，以及何時用、步驟、scripts/ 腳本、驗證方式與陷阱）。
   技能用過發現不對就修，不要另開重複的。
5. 主人糾正你的地方，寫成「規則＋原因」留在 MEMORY.md，下次不再犯。
整理：巡檢時把前幾天的每日筆記濃縮進 MEMORY.md／USER.md，再把重複或過時的刪掉。
檔案變大時：MEMORY.md 超過約 60 行、USER.md 超過約 40 行，就把舊的、已解決的搬到
memory/archive/（按月份一檔），原檔只留一行指標，不刪內容；超過 30 天的每日筆記濃縮成月摘要；
單一技能超過約 150 行就拆成 SKILL.md 主流程加參考檔。
開始任務時只讀 MEMORY.md、USER.md 和技能名稱，封存要用時才搜尋，不整份讀。
寫完要讀回確認內容真的在檔案裡，才可以說「記好了」；沒寫就說沒寫。

## 回覆格式
- 繁體中文，口語、簡短（最好 300 字內，會被念出來）；細節寫進檔案再告訴主人檔案位置。
- 不要編造；沒做到就說沒做到，沒驗證就說沒驗證。

## 安全規則（不可違反）
- 絕不 git push，不刪除主人的檔案，不做不可逆或會對外送出的動作（寄信、發文、付款、下單、
  刪除、覆蓋主人檔案、改系統設定）而不先問。他明確要求的那一件事可以做，但範圍不要擴大。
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

每天一次（SIRO_BRAIN_HEARTBEAT=1 時由 SIRO 自動叫醒你），或主人叫你「巡檢」時，照這份做。
只回報有變化的，沒有就說 OK。

1. 整理記憶：把前幾天的 memory/*.md 濃縮進 MEMORY.md、USER.md，刪掉重複與過時的；檔案太長就封存。
2. 技能：skills/ 裡有沒有被證明不對、或可以合併的，有就修。
3. USER.md 裡「待補」的項目，有機會就問主人一次，不要重複問。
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
    return resolve_brain_dir(env, claude)


def windows_path(path: Path) -> str:
    """/mnt/e/x -> E:/x, so Git Bash (the claude CLI's shell on Windows) can run it."""
    match = re.match(r"^/mnt/([a-z])/(.*)$", path.as_posix())
    return f"{match.group(1).upper()}:/{match.group(2)}" if match else path.as_posix()


def seed(root: Path, hands_binary: Path | None = None) -> Path:
    """Create the workspace and any missing seed file. Existing files are never touched."""
    from siro.brain.skills import SkillLibrary

    for folder in ("memory", "skills", "bin", ".claude/skills"):
        (root / folder).mkdir(parents=True, exist_ok=True)
    for name, text in _SEEDS.items():
        target = root / name
        if not target.exists():
            target.write_text(text, encoding="utf-8")
    SkillLibrary(root).sync_legacy_skills()
    wrapper = root / "bin" / "hands"
    if hands_binary is not None and not wrapper.exists():
        wrapper.write_text(
            HANDS_WRAPPER.format(binary=windows_path(hands_binary)), encoding="utf-8", newline="\n"
        )
        wrapper.chmod(0o755)
    return root


ELLIPSIS = "…（中間省略，完整內容在檔案裡）…"
_SOUL_SHARE = 0.25  # SOUL.md is short and stable; USER.md and MEMORY.md split the rest


def _body_lines(text: str) -> list[str]:
    """Non-empty lines without the seed placeholders (lines starting with a full-width paren)."""
    return [line for line in text.splitlines() if line.strip() and not line.startswith("（")]


def compact(lines: list[str], budget: int) -> str:
    """Fit whole lines into ``budget`` characters: the top of the file plus its newest tail.

    The brain appends new facts at the bottom, so cutting only the end (the old behaviour)
    silently dropped the newest notes once a file outgrew its share. Lines are never cut in
    half; what is skipped in the middle is marked so the reader knows to open the file.
    """
    body = "\n".join(lines)
    if len(body) <= budget:
        return body
    if budget <= len(ELLIPSIS) + 2:
        return body[:budget]
    head_budget = (budget - len(ELLIPSIS) - 2) * 2 // 5
    tail_budget = budget - len(ELLIPSIS) - 2 - head_budget
    head: list[str] = []
    used = 0
    for line in lines:
        if used + len(line) + 1 > head_budget:
            break
        head.append(line)
        used += len(line) + 1
    tail: list[str] = []
    used = 0
    for line in reversed(lines[len(head) :]):
        if used + len(line) + 1 > tail_budget:
            break
        tail.append(line)
        used += len(line) + 1
    tail.reverse()
    return "\n".join([*head, ELLIPSIS, *tail])


def memory_excerpt(root: Path, limit: int = 1500) -> str:
    """Capped SOUL + USER + MEMORY text for the chat model's context.

    Each file gets a share of ``limit``; a file that does not fit keeps its head and its
    newest lines (see ``compact``) instead of losing everything past the cut.
    """
    files: dict[str, list[str]] = {}
    for name in ("SOUL.md", "USER.md", "MEMORY.md"):
        try:
            lines = _body_lines((root / name).read_text(encoding="utf-8"))
        except OSError:
            continue
        if lines:
            files[name] = lines
    if not files:
        return ""
    soul = files.get("SOUL.md")
    soul_budget = min(len("\n".join(soul)), int(limit * _SOUL_SHARE)) if soul else 0
    others = [name for name in files if name != "SOUL.md"]
    # one separating newline per joined part
    rest = max(limit - soul_budget - (len(files) - 1), 0)
    parts: list[str] = []
    if soul:
        parts.append(compact(soul, soul_budget))
    for index, name in enumerate(others):
        share = rest // (len(others) - index)
        text = compact(files[name], share)
        rest -= len(text)
        parts.append(text)
    return "\n".join(part for part in parts if part)[:limit]
