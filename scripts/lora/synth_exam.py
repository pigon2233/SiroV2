# ruff: noqa: RUF001
"""Synthetic hands-decider training data for the 3 exam tasks (E8a feasibility only).

Real traces are still few, so this builds screens in the exact format ``HandsAgent`` shows the
model (``observe.windows_text`` + ``observe.tree_text``) with the correct next action.
Usage: python scripts/lora/synth_exam.py OUT_DIR [N_PER_TASK]
Writes dataset-train.jsonl / dataset-eval.jsonl in the same chat format as ``evolve.dataset``.
"""

from __future__ import annotations

import json
import random
import sys
from pathlib import Path
from typing import Any

from siro.services.hands import observe
from siro.services.hands.agent import SYSTEM

NOTEPAD_TITLES = ("無題 - メモ帳", "無題 - Notepad", "無標題 - 記事本")
EXPLORER_TITLES = ("ローカル ディスク (C:)", "Local Disk (C:)", "本機磁碟 (C:)")
OTHERS = (
    ("chrome.exe", "新しいタブ - Google Chrome"),
    ("Code.exe", "agent.py - Visual Studio Code"),
    ("explorer.exe", "ダウンロード"),
    ("WindowsTerminal.exe", "PowerShell"),
    ("claude.exe", "Claude"),
)


def _windows(rng: random.Random, extra: list[dict[str, Any]], foreground: int | None) -> list[Any]:
    base = []
    for process, title in rng.sample(OTHERS, rng.randint(1, 3)):
        base.append({"hwnd": rng.randint(1000, 99999), "process": process, "title": title})
    rows = base + extra
    rng.shuffle(rows)
    for row in rows:
        row["foreground"] = row["hwnd"] == foreground
    return rows


def _view(windows: list[Any], tree: dict[str, Any] | None) -> str:
    detail = "前景視窗受保護，不能讀取內容。" if tree is None else observe.tree_text(tree)
    return observe.windows_text(windows) + "\n\n" + detail


def _start(rng: random.Random) -> str:
    """A desktop with no target app yet: some unrelated windows, one in front."""
    windows = _windows(rng, [], None)
    windows[0]["foreground"] = True
    first = windows[0]
    tree = {
        "hwnd": first["hwnd"],
        "process": first["process"],
        "title": first["title"],
        "elements": [],
    }
    return _view(windows, tree)


def _user(goal: str, history: list[str], view: str) -> str:
    done = "\n".join(history) or "(還沒有)"
    return f"目標：{goal}\n\n做過的步驟：\n{done}\n\n現在畫面：\n{view}"


def _answer(**fields: Any) -> str:
    return json.dumps(fields, ensure_ascii=False)


def notepad(rng: random.Random, stage: int) -> tuple[str, str]:
    token = f"{rng.randint(0, 9999):04d}"
    text = f"SIRO 體檢 {token}"
    goal = f"打開一個新的記事本視窗，輸入「{text}」"
    hwnd = rng.randint(1000, 99999)
    title = rng.choice(NOTEPAD_TITLES)
    if stage == 0:
        return _user(goal, [], _start(rng)), _answer(
            thought="還沒有記事本，先開一個。", action="launch", target="notepad"
        )
    editor = {
        "id": rng.randint(2, 9),
        "depth": 1,
        "role": "document",
        "name": "テキスト エディター",
        "actions": ["set_text"],
    }
    window = {"hwnd": hwnd, "process": "notepad.exe", "title": title}
    if stage == 1:
        tree = {
            "hwnd": hwnd,
            "process": "notepad.exe",
            "title": title,
            "elements": [
                {"id": 0, "depth": 0, "role": "window", "name": title, "actions": []},
                editor,
            ],
        }
        view = _view(_windows(rng, [window], hwnd), tree)
        history = ["第1步 launch notepad → 成功"]
        return _user(goal, history, view), _answer(
            thought="記事本開好了，把文字輸入編輯區。",
            action="set_text",
            id=editor["id"],
            text=text,
        )
    typed = {**editor, "value": text}
    tree = {
        "hwnd": hwnd,
        "process": "notepad.exe",
        "title": title,
        "elements": [{"id": 0, "depth": 0, "role": "window", "name": title, "actions": []}, typed],
    }
    view = _view(_windows(rng, [window], hwnd), tree)
    history = [
        "第1步 launch notepad → 成功，畫面有變化",
        f"第2步 set_text [{editor['id']}]「{editor['name']}」 ← 「{text[:40]}」 → 成功，畫面有變化",
    ]
    return _user(goal, history, view), _answer(
        thought="編輯區已經有要輸入的文字。", action="done", say="記事本已經輸入好了。"
    )


def explorer(rng: random.Random, stage: int) -> tuple[str, str]:
    goal = "用檔案總管打開 C 槽"
    if stage == 0:
        return _user(goal, [], _start(rng)), _answer(
            thought="直接用檔案總管開 C 槽。", action="launch", target="C:\\"
        )
    hwnd = rng.randint(1000, 99999)
    title = rng.choice(EXPLORER_TITLES)
    window = {"hwnd": hwnd, "process": "explorer.exe", "title": title}
    tree = {
        "hwnd": hwnd,
        "process": "explorer.exe",
        "title": title,
        "elements": [
            {"id": 0, "depth": 0, "role": "window", "name": title, "actions": []},
            {"id": 1, "depth": 1, "role": "list", "name": "項目ビュー", "actions": []},
        ],
    }
    history = ["第1步 launch C:\\ → 成功，畫面有變化"]
    return _user(goal, history, _view(_windows(rng, [window], hwnd), tree)), _answer(
        thought="視窗標題是 C 槽。", action="done", say="C 槽已經打開了。"
    )


def browser(rng: random.Random, stage: int) -> tuple[str, str]:
    goal = "用瀏覽器打開 https://example.com"
    if stage == 0:
        return _user(goal, [], _start(rng)), _answer(
            thought="直接開網址。", action="launch", target="https://example.com"
        )
    hwnd = rng.randint(1000, 99999)
    history = ["第1步 launch https://example.com → 成功"]
    if stage == 1:
        window = {"hwnd": hwnd, "process": "msedge.exe", "title": "新しいタブ - Microsoft Edge"}
        tree = {
            "hwnd": hwnd,
            "process": "msedge.exe",
            "title": window["title"],
            "elements": [
                {"id": 0, "depth": 0, "role": "window", "name": window["title"], "actions": []}
            ],
        }
        return _user(goal, history, _view(_windows(rng, [window], hwnd), tree)), _answer(
            thought="網頁還在載入，等一下。", action="wait"
        )
    window = {"hwnd": hwnd, "process": "msedge.exe", "title": "Example Domain - Microsoft Edge"}
    tree = {
        "hwnd": hwnd,
        "process": "msedge.exe",
        "title": window["title"],
        "elements": [
            {"id": 0, "depth": 0, "role": "window", "name": window["title"], "actions": []},
            {"id": 1, "depth": 1, "role": "heading", "name": "Example Domain", "actions": []},
        ],
    }
    history.append("第2步 wait → 成功")
    return _user(goal, history, _view(_windows(rng, [window], hwnd), tree)), _answer(
        thought="標題是 Example Domain，網頁已開。", action="done", say="網頁已經打開了。"
    )


MAKERS = ((notepad, 3), (explorer, 2), (browser, 3))


def main() -> None:
    out = Path(sys.argv[1])
    per_task = int(sys.argv[2]) if len(sys.argv) > 2 else 12
    rng = random.Random(7)
    rows = []
    for maker, stages in MAKERS:
        for index in range(per_task):
            user, assistant = maker(rng, index % stages)
            rows.append(
                {
                    "messages": [
                        {"role": "system", "content": SYSTEM},
                        {"role": "user", "content": user},
                        {"role": "assistant", "content": assistant},
                    ]
                }
            )
    rng.shuffle(rows)
    held = max(2, len(rows) // 10)
    out.mkdir(parents=True, exist_ok=True)
    for name, part in (("dataset-train.jsonl", rows[held:]), ("dataset-eval.jsonl", rows[:held])):
        (out / name).write_text(
            "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in part), encoding="utf-8"
        )
    print(f"train={len(rows) - held} eval={held}")


if __name__ == "__main__":
    main()
