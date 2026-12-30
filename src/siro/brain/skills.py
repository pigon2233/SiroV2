# ruff: noqa: RUF001
"""Phase 5 Claude Code native skills library (`.claude/skills/<name>/SKILL.md`).

Manages reusable procedures and helper scripts inside the brain workspace so repeated
tasks reuse tested steps and run significantly faster the second time around.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import time
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path

SKILL_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")
_FRONTMATTER_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n?(.*)$", re.S)
_YAML_KV_RE = re.compile(r"^([A-Za-z0-9_-]+)\s*:\s*(.*)$")


@dataclass(frozen=True)
class SkillEntry:
    name: str
    description: str
    path: str
    scripts: list[str] = field(default_factory=list)
    use_count: int = 0
    last_used_at: float | None = None

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


def validate_skill_name(name: str) -> str:
    cleaned = name.strip().lower()
    if not SKILL_NAME_RE.match(cleaned):
        raise ValueError(
            f"invalid skill name '{name}': use 1-48 lowercase letters, digits, '-' or '_'"
        )
    return cleaned


def parse_skill_markdown(text: str, fallback_name: str) -> tuple[str, str, str]:
    """Return `(name, description, body)` from a SKILL.md with optional YAML frontmatter."""
    name = fallback_name
    description = ""
    body = text
    match = _FRONTMATTER_RE.match(text)
    if match:
        header, body = match.group(1), match.group(2)
        for line in header.splitlines():
            kv = _YAML_KV_RE.match(line.strip())
            if not kv:
                continue
            key, val = kv.group(1).strip().lower(), kv.group(2).strip().strip('"').strip("'")
            if key == "name" and val:
                name = val
            elif key == "description" and val:
                description = val
    if not description:
        for line in body.splitlines():
            stripped = line.strip().lstrip("#").strip()
            if stripped:
                description = stripped[:160]
                break
    return name, description, body.strip()


def format_skill_markdown(name: str, description: str, body: str) -> str:
    """Format a Claude Code native `SKILL.md` with YAML frontmatter."""
    safe_desc = " ".join(description.split()).replace('"', "'")[:240]
    clean_body = body.strip()
    return f'---\nname: {name}\ndescription: "{safe_desc}"\n---\n\n{clean_body}\n'


class SkillLibrary:
    """Manages `<brain_root>/.claude/skills/<name>/SKILL.md` and helper scripts."""

    def __init__(self, brain_root: Path) -> None:
        self.brain_root = brain_root
        self.skills_dir = brain_root / ".claude" / "skills"
        self.legacy_dir = brain_root / "skills"
        self._meta_path = self.skills_dir / ".skills-meta.json"

    def ensure_dir(self) -> Path:
        self.skills_dir.mkdir(parents=True, exist_ok=True)
        return self.skills_dir

    def _load_meta(self) -> dict[str, dict[str, object]]:
        try:
            data = json.loads(self._meta_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return {str(k): dict(v) for k, v in data.items() if isinstance(v, dict)}
        except (OSError, ValueError):
            pass
        return {}

    def _save_meta(self, meta: Mapping[str, Mapping[str, object]]) -> None:
        self.ensure_dir()
        tmp = self._meta_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, self._meta_path)

    def sync_legacy_skills(self) -> list[str]:
        """Mirror any legacy `<brain_root>/skills/<name>/SKILL.md` into `.claude/skills/`."""
        if not self.legacy_dir.is_dir():
            return []
        self.ensure_dir()
        migrated: list[str] = []
        for candidate in sorted(self.legacy_dir.iterdir()):
            if not candidate.is_dir():
                continue
            src_md = candidate / "SKILL.md"
            if not src_md.is_file():
                continue
            slug = re.sub(r"[^a-z0-9_-]+", "-", candidate.name.lower()).strip("-")
            if not slug or not SKILL_NAME_RE.match(slug):
                continue
            dst_dir = self.skills_dir / slug
            dst_md = dst_dir / "SKILL.md"
            if dst_md.is_file():
                continue
            raw = src_md.read_text(encoding="utf-8", errors="replace")
            _, desc, body = parse_skill_markdown(raw, slug)
            dst_dir.mkdir(parents=True, exist_ok=True)
            dst_md.write_text(format_skill_markdown(slug, desc or slug, body), encoding="utf-8")
            src_scripts = candidate / "scripts"
            if src_scripts.is_dir():
                shutil.copytree(src_scripts, dst_dir / "scripts", dirs_exist_ok=True)
            migrated.append(slug)
        return migrated

    def list_skills(self) -> list[SkillEntry]:
        if not self.skills_dir.is_dir():
            return []
        meta = self._load_meta()
        entries: list[SkillEntry] = []
        for folder in sorted(self.skills_dir.iterdir()):
            if not folder.is_dir() or folder.name.startswith("."):
                continue
            md_path = folder / "SKILL.md"
            if not md_path.is_file():
                continue
            raw = md_path.read_text(encoding="utf-8", errors="replace")
            name, desc, _ = parse_skill_markdown(raw, folder.name)
            scripts_dir = folder / "scripts"
            scripts = (
                sorted(p.name for p in scripts_dir.iterdir() if p.is_file())
                if scripts_dir.is_dir()
                else []
            )
            info = meta.get(folder.name, {})
            raw_uses = info.get("use_count", 0)
            uses = int(raw_uses) if isinstance(raw_uses, int) else 0
            raw_last = info.get("last_used_at")
            last_used = float(raw_last) if isinstance(raw_last, int | float) else None
            entries.append(
                SkillEntry(
                    name=name,
                    description=desc,
                    path=str(md_path),
                    scripts=scripts,
                    use_count=uses,
                    last_used_at=last_used,
                )
            )
        return entries

    def save_skill(
        self,
        name: str,
        description: str,
        body: str,
        *,
        scripts: Mapping[str, str] | None = None,
    ) -> SkillEntry:
        slug = validate_skill_name(name)
        skill_dir = self.ensure_dir() / slug
        skill_dir.mkdir(parents=True, exist_ok=True)
        md_path = skill_dir / "SKILL.md"
        md_path.write_text(
            format_skill_markdown(slug, description.strip() or slug, body),
            encoding="utf-8",
        )
        saved_scripts: list[str] = []
        if scripts:
            scripts_dir = skill_dir / "scripts"
            scripts_dir.mkdir(parents=True, exist_ok=True)
            for fname, content in scripts.items():
                clean_name = Path(fname).name
                if not clean_name or clean_name in {".", ".."} or "/" in fname or "\\" in fname:
                    raise ValueError(f"invalid script filename '{fname}'")
                target = scripts_dir / clean_name
                target.write_text(content, encoding="utf-8")
                target.chmod(target.stat().st_mode | stat.S_IEXEC)
                saved_scripts.append(clean_name)
        return SkillEntry(
            name=slug,
            description=description.strip() or slug,
            path=str(md_path),
            scripts=sorted(saved_scripts),
        )

    def record_use(self, name: str) -> None:
        slug = validate_skill_name(name)
        meta = self._load_meta()
        entry = meta.get(slug, {})
        prev = entry.get("use_count", 0)
        count = (int(prev) if isinstance(prev, int) else 0) + 1
        meta[slug] = {"use_count": count, "last_used_at": time.time()}
        self._save_meta(meta)
        from siro.eventlog import emit

        emit("skill.used.v1", "brain.skills", {"name": slug, "use_count": count})

    def delete_skill(self, name: str) -> bool:
        slug = validate_skill_name(name)
        target = self.skills_dir / slug
        if not target.is_dir():
            return False
        shutil.rmtree(target)
        meta = self._load_meta()
        if slug in meta:
            meta.pop(slug, None)
            self._save_meta(meta)
        return True

    def prompt_hint(self, max_skills: int = 12) -> str:
        """Compact summary of available native `.claude/skills/` for background prompts."""
        skills = self.list_skills()
        if not skills:
            return (
                "技能庫：目前 `.claude/skills/` 為空。"
                "若本次做法具重複價值，完成後請寫成 `.claude/skills/<名稱>/SKILL.md`（附腳本）。"
            )
        names = "、".join(f"{s.name}（{s.description[:32]}）" for s in skills[:max_skills])
        return (
            f"可用技能（.claude/skills/）：{names}。"
            "同類型任務優先直接沿用現有技能與腳本；若摸索出可重複的新做法，"
            "完成後請沉澱成 `.claude/skills/<名稱>/SKILL.md`（含 YAML frontmatter 與可執行腳本）。"
        )
