from __future__ import annotations

import asyncio
import sqlite3
import threading
from contextlib import closing
from pathlib import Path

import pytest

from siro.persistence.sqlite import SQLiteStore, apply_migrations, load_migrations
from siro.ports.persistence import Transaction


async def _wait(event: threading.Event) -> None:
    async with asyncio.timeout(3):
        while not event.is_set():
            await asyncio.sleep(0.002)


def _database(tmp_path: Path) -> SQLiteStore:
    path = tmp_path / "source.db"
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("PRAGMA journal_mode=WAL")
        apply_migrations(connection, load_migrations())
        connection.execute("CREATE TABLE txn_fixture(value TEXT NOT NULL)")
        connection.execute("INSERT INTO txn_fixture VALUES ('initial')")
        connection.commit()
    return SQLiteStore(path)


def _value(path: Path) -> str:
    with closing(sqlite3.connect(path)) as connection:
        return str(connection.execute("SELECT value FROM txn_fixture").fetchone()[0])


@pytest.mark.asyncio
@pytest.mark.parametrize("cancellations", [1, 3])
async def test_cancelled_transaction_keeps_writer_owner_until_commit_finishes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cancellations: int
) -> None:
    store = _database(tmp_path)
    await store.initialize()
    entered = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    original = store._run_transaction_sync

    def blocked(work: Transaction[object]) -> object:
        entered.set()
        assert release.wait(4), "synthetic transaction release missing"
        try:
            return original(work)
        finally:
            finished.set()

    monkeypatch.setattr(store, "_run_transaction_sync", blocked)

    def first(connection: sqlite3.Connection) -> None:
        connection.execute("UPDATE txn_fixture SET value='first'")

    def second(connection: sqlite3.Connection) -> None:
        connection.execute("UPDATE txn_fixture SET value='second'")

    running = asyncio.create_task(store.run_transaction(first))
    queued: asyncio.Task[None] | None = None
    try:
        await _wait(entered)
        queued = asyncio.create_task(store.run_transaction(second))
        await asyncio.sleep(0.01)
        assert not queued.done()
        for _ in range(cancellations):
            running.cancel()
            await asyncio.sleep(0.01)
        assert not running.done(), "cancelled caller must wait for the SQLite worker"
        assert store._writer_lock.locked()
        assert not queued.done(), "queued writer must not overtake the cancelled transaction"
        assert _value(store.path) == "initial"
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(running, 3)
        await asyncio.wait_for(queued, 3)
        assert finished.is_set()
        assert _value(store.path) == "second"
        assert not store._writer_lock.locked()
    finally:
        release.set()
        if queued is not None and not queued.done():
            queued.cancel()
        await asyncio.gather(running, *([queued] if queued else []), return_exceptions=True)
        await _wait(finished)
