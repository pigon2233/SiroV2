import sqlite3
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from siro.self_versions.http import build_router
from siro.self_versions.store import SelfVersions


def _db(data: Path, rows: list[str]) -> None:
    connection = sqlite3.connect(data / "siro.db")
    connection.execute("CREATE TABLE IF NOT EXISTS memories (text TEXT)")
    connection.execute("DELETE FROM memories")
    connection.executemany("INSERT INTO memories VALUES (?)", [(r,) for r in rows])
    connection.commit()
    connection.close()


def _rows(data: Path) -> list[str]:
    connection = sqlite3.connect(data / "siro.db")
    try:
        return [r[0] for r in connection.execute("SELECT text FROM memories ORDER BY text")]
    finally:
        connection.close()


@pytest.fixture
def setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, SelfVersions]:
    constitution = tmp_path / "constitution.md"
    constitution.write_text("rules", encoding="utf-8")
    monkeypatch.setenv("SIRO_CONSTITUTION", str(constitution))
    data = tmp_path / "data"
    data.mkdir()
    _db(data, ["a"])
    (data / "computer-playbooks").mkdir()
    (data / "computer-playbooks" / "game.md").write_text("v1", encoding="utf-8")
    return data, SelfVersions(data)


def test_snapshot_change_restore_and_undo(setup: tuple[Path, SelfVersions]) -> None:
    data, store = setup
    first = store.snapshot("start")
    assert first.version == "v0001" and first.files == 1

    _db(data, ["a", "b"])
    (data / "computer-playbooks" / "game.md").write_text("v2", encoding="utf-8")
    (data / "computer-playbooks" / "new.md").write_text("x", encoding="utf-8")
    diff = store.diff("v0001")
    assert diff["files_changed"] == ["computer-playbooks/game.md"]
    assert diff["files_added"] == ["computer-playbooks/new.md"]
    assert diff["rows_changed"] == {"memories": 1}

    result = store.restore("v0001")
    assert result["undo_with"] == "v0002"
    assert _rows(data) == ["a"]
    assert (data / "computer-playbooks" / "game.md").read_text(encoding="utf-8") == "v1"
    assert not (data / "computer-playbooks" / "new.md").exists()

    store.restore("v0002")  # undo the rollback
    assert _rows(data) == ["a", "b"]
    assert (data / "computer-playbooks" / "new.md").exists()


def test_restore_only_files_keeps_memory(setup: tuple[Path, SelfVersions]) -> None:
    data, store = setup
    store.snapshot()
    _db(data, ["a", "b"])
    (data / "computer-playbooks" / "game.md").write_text("v2", encoding="utf-8")
    store.restore("v0001", frozenset({"files"}))
    assert _rows(data) == ["a", "b"]
    assert (data / "computer-playbooks" / "game.md").read_text(encoding="utf-8") == "v1"


def test_prune_keeps_pinned(setup: tuple[Path, SelfVersions]) -> None:
    data, _ = setup
    store = SelfVersions(data, keep=2)
    store.snapshot("origin", pinned=True)
    for _ in range(4):
        store.snapshot()
    assert [v.version for v in store.list()] == ["v0001", "v0004", "v0005"]


def test_constitution_change_detected(setup: tuple[Path, SelfVersions], tmp_path: Path) -> None:
    _, store = setup
    store.snapshot()
    assert store.constitution_changed() is False
    (tmp_path / "constitution.md").write_text("edited", encoding="utf-8")
    assert store.constitution_changed() is True


def test_invalid_version_rejected(setup: tuple[Path, SelfVersions]) -> None:
    _, store = setup
    with pytest.raises(ValueError):
        store.restore("../x")


def test_http_routes(setup: tuple[Path, SelfVersions]) -> None:
    data, store = setup
    app = FastAPI()
    app.include_router(build_router(store))
    client = TestClient(app)
    assert client.post("/v1/self/versions", json={"reason": "t"}).json()["version"] == "v0001"
    _db(data, ["z"])
    listed = client.get("/v1/self/versions").json()
    assert len(listed["versions"]) == 1
    assert client.get("/v1/self/versions/v0001/diff").json()["rows_changed"] == {}
    restored = client.post("/v1/self/versions/restore", json={"version": "v0001"}).json()
    assert restored["status"] == "restored"
    assert _rows(data) == ["a"]
    assert client.post("/v1/self/versions/restore", json={"version": "v9999"}).status_code == 400
