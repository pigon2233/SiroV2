"""Snapshot, list, diff and restore SIRO's self (memory database + self files)."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import threading
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path

DIR_NAME = "self-versions"
DATABASE_NAME = "siro.db"
# Directories under SIRO_DATA_DIR that are part of how SIRO behaves. Missing ones are skipped.
SELF_DIRS = ("computer-playbooks", "genome")
PARTS = frozenset({"memory", "files"})
DEFAULT_KEEP = 60
_VERSION_RE = re.compile(r"^v(\d{4,})$")
_lock = threading.Lock()


@dataclass(frozen=True, slots=True)
class VersionInfo:
    version: str
    created_at: str
    reason: str
    pinned: bool
    files: int
    memory_bytes: int
    constitution_sha256: str | None


def data_dir(env: dict[str, str] | None = None) -> Path:
    values = os.environ if env is None else env
    return Path(values.get("SIRO_DATA_DIR") or ".siro-data")


def constitution_path() -> Path:
    override = os.environ.get("SIRO_CONSTITUTION")
    if override:
        return Path(override)
    return Path(__file__).resolve().parents[3] / "config" / "constitution.md"


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _file_hashes(root: Path) -> dict[str, str]:
    if not root.is_dir():
        return {}
    return {
        path.relative_to(root).as_posix(): _sha256(path)
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def _sqlite_copy(source: Path, destination: Path) -> None:
    """Consistent copy with SQLite's online backup API (safe while SIRO is running)."""
    src = sqlite3.connect(f"file:{source}?mode=ro", uri=True, timeout=30)
    try:
        dst = sqlite3.connect(destination, timeout=30)
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()


def _integrity_ok(path: Path) -> bool:
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return bool(connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok")
    finally:
        connection.close()


def _table_counts(path: Path) -> dict[str, int]:
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        names = [
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )
        ]
        return {
            name: connection.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0]
            for name in sorted(names)
        }
    finally:
        connection.close()


class SelfVersions:
    def __init__(self, data: Path, *, keep: int = DEFAULT_KEEP) -> None:
        self.data = data
        self.root = data / DIR_NAME
        self.keep = keep

    # ---- reading -------------------------------------------------------------------------
    def list(self) -> list[VersionInfo]:
        if not self.root.is_dir():
            return []
        result = []
        for path in sorted(self.root.iterdir()):
            if _VERSION_RE.match(path.name) and (path / "manifest.json").is_file():
                result.append(self._info(path))
        return result

    def latest(self) -> VersionInfo | None:
        versions = self.list()
        return versions[-1] if versions else None

    def _info(self, path: Path) -> VersionInfo:
        manifest = json.loads((path / "manifest.json").read_text(encoding="utf-8"))
        return VersionInfo(
            version=path.name,
            created_at=manifest["created_at"],
            reason=manifest.get("reason", ""),
            pinned=bool(manifest.get("pinned")),
            files=len(manifest.get("files", {})),
            memory_bytes=int(manifest.get("memory_bytes", 0)),
            constitution_sha256=manifest.get("constitution_sha256"),
        )

    def _path(self, version: str) -> Path:
        if not _VERSION_RE.match(version):
            raise ValueError(f"invalid version: {version}")
        path = self.root / version
        if not (path / "manifest.json").is_file():
            raise FileNotFoundError(f"no such version: {version}")
        return path

    def constitution_changed(self) -> bool | None:
        """True when the constitution differs from the latest version's record."""
        latest = self.latest()
        path = constitution_path()
        if latest is None or not path.is_file():
            return None
        return latest.constitution_sha256 != _sha256(path)

    def diff(self, version: str, against: str | None = None) -> dict[str, object]:
        """What changed from ``version`` to ``against`` (default: the current live state)."""
        old = self._path(version)
        old_manifest = json.loads((old / "manifest.json").read_text(encoding="utf-8"))
        old_files: dict[str, str] = old_manifest.get("files", {})
        if against is None:
            new_files = self._live_files()
            live_db = self.data / DATABASE_NAME
            new_counts = _table_counts(live_db) if live_db.is_file() else {}
        else:
            new = self._path(against)
            new_files = json.loads((new / "manifest.json").read_text(encoding="utf-8")).get(
                "files", {}
            )
            new_counts = (
                _table_counts(new / DATABASE_NAME) if (new / DATABASE_NAME).is_file() else {}
            )
        old_counts = _table_counts(old / DATABASE_NAME) if (old / DATABASE_NAME).is_file() else {}
        return {
            "from": version,
            "to": against or "live",
            "files_added": sorted(set(new_files) - set(old_files)),
            "files_removed": sorted(set(old_files) - set(new_files)),
            "files_changed": sorted(
                name
                for name in set(old_files) & set(new_files)
                if old_files[name] != new_files[name]
            ),
            "rows_changed": {
                table: new_counts.get(table, 0) - old_counts.get(table, 0)
                for table in sorted(set(old_counts) | set(new_counts))
                if new_counts.get(table, 0) != old_counts.get(table, 0)
            },
        }

    def _live_files(self) -> dict[str, str]:
        files: dict[str, str] = {}
        for name in SELF_DIRS:
            for relative, digest in _file_hashes(self.data / name).items():
                files[f"{name}/{relative}"] = digest
        return files

    # ---- writing -------------------------------------------------------------------------
    def snapshot(self, reason: str = "manual", *, pinned: bool = False) -> VersionInfo:
        with _lock:
            self.root.mkdir(parents=True, exist_ok=True)
            numbers = [
                int(m.group(1)) for p in self.root.iterdir() if (m := _VERSION_RE.match(p.name))
            ]
            version = f"v{(max(numbers) + 1) if numbers else 1:04d}"
            staging = self.root / f".{version}.tmp"
            shutil.rmtree(staging, ignore_errors=True)
            staging.mkdir()
            try:
                database = self.data / DATABASE_NAME
                memory_bytes = 0
                if database.is_file():
                    _sqlite_copy(database, staging / DATABASE_NAME)
                    if not _integrity_ok(staging / DATABASE_NAME):
                        raise RuntimeError("snapshot database failed integrity check")
                    memory_bytes = (staging / DATABASE_NAME).stat().st_size
                for name in SELF_DIRS:
                    source = self.data / name
                    if source.is_dir():
                        shutil.copytree(source, staging / "files" / name)
                constitution = constitution_path()
                manifest = {
                    "schema": 1,
                    "version": version,
                    "created_at": datetime.now(UTC).isoformat(timespec="seconds"),
                    "reason": reason[:200],
                    "pinned": pinned,
                    "memory_bytes": memory_bytes,
                    "files": {
                        f"{name}/{rel}": digest
                        for name in SELF_DIRS
                        for rel, digest in _file_hashes(staging / "files" / name).items()
                    },
                    "constitution_sha256": _sha256(constitution)
                    if constitution.is_file()
                    else None,
                }
                (staging / "manifest.json").write_text(
                    json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8"
                )
                staging.rename(self.root / version)
            except BaseException:
                shutil.rmtree(staging, ignore_errors=True)
                raise
            self._prune()
            return self._info(self.root / version)

    def set_pinned(self, version: str, pinned: bool) -> None:
        path = self._path(version) / "manifest.json"
        manifest = json.loads(path.read_text(encoding="utf-8"))
        manifest["pinned"] = pinned
        path.write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")

    def restore(self, version: str, parts: frozenset[str] = PARTS) -> dict[str, object]:
        """Return SIRO to ``version``. The current state is saved first, so this is undoable."""
        if not parts or not parts <= PARTS:
            raise ValueError(f"parts must be a subset of {sorted(PARTS)}")
        source = self._path(version)
        db = source / DATABASE_NAME
        if "memory" in parts and db.is_file() and not _integrity_ok(db):
            raise RuntimeError(f"{version} database failed integrity check")
        safety = self.snapshot(f"before restore to {version}")
        with _lock:
            if "memory" in parts and (source / DATABASE_NAME).is_file():
                # Backup API into the live file: other open connections see the restored pages.
                src = sqlite3.connect(f"file:{source / DATABASE_NAME}?mode=ro", uri=True)
                try:
                    dst = sqlite3.connect(self.data / DATABASE_NAME, timeout=60)
                    try:
                        src.backup(dst)
                    finally:
                        dst.close()
                finally:
                    src.close()
            if "files" in parts:
                for name in SELF_DIRS:
                    live = self.data / name
                    saved = source / "files" / name
                    incoming = self.data / f".{name}.restore"
                    shutil.rmtree(incoming, ignore_errors=True)
                    if saved.is_dir():
                        shutil.copytree(saved, incoming)
                    old = self.data / f".{name}.old"
                    shutil.rmtree(old, ignore_errors=True)
                    if live.exists():
                        live.rename(old)
                    if incoming.exists():
                        incoming.rename(live)
                    shutil.rmtree(old, ignore_errors=True)
        return {
            "status": "restored",
            "version": version,
            "parts": sorted(parts),
            "undo_with": safety.version,
            "restart_recommended": "memory" in parts,
        }

    def _prune(self) -> None:
        versions = [v for v in self.list() if not v.pinned]
        for info in versions[: max(0, len(versions) - self.keep)]:
            shutil.rmtree(self.root / info.version, ignore_errors=True)


def as_dict(info: VersionInfo) -> dict[str, object]:
    return asdict(info)
