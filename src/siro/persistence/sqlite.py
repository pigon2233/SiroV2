"""SQLite WAL persistence with atomic outbox/inbox operations."""

from __future__ import annotations

import asyncio
import hashlib
import os
import sqlite3
import tempfile
from collections.abc import Sequence
from contextlib import closing
from contextvars import copy_context
from dataclasses import dataclass
from datetime import UTC, datetime
from importlib.resources import files
from pathlib import Path
from threading import Event as ThreadEvent
from typing import TypeVar

from siro.contracts.events import Event
from siro.ports.persistence import Transaction

T = TypeVar("T")


@dataclass(frozen=True, slots=True)
class Migration:
    version: int
    name: str
    sql: str
    checksum: str


@dataclass(frozen=True, slots=True)
class OutboxRecord:
    event_id: str
    subject: str
    payload: bytes
    state: str
    attempts: int
    last_error: str | None = None


class MigrationError(RuntimeError):
    pass


def load_migrations() -> tuple[Migration, ...]:
    """Load ordered SQL migrations bundled with the package."""

    directory = files("siro.persistence").joinpath("migrations")
    migrations: list[Migration] = []
    for resource in sorted(directory.iterdir(), key=lambda item: item.name):
        if not resource.name.endswith(".sql"):
            continue
        version_text, _, label = resource.name.partition("_")
        sql = resource.read_text(encoding="utf-8")
        migrations.append(
            Migration(
                version=int(version_text),
                name=label.removesuffix(".sql"),
                sql=sql,
                checksum=hashlib.sha256(sql.encode()).hexdigest(),
            )
        )
    versions = [migration.version for migration in migrations]
    if versions != list(range(1, len(migrations) + 1)):
        raise MigrationError(f"migration versions must be contiguous from 1: {versions}")
    return tuple(migrations)


def apply_migrations(
    connection: sqlite3.Connection,
    migrations: Sequence[Migration],
) -> None:
    """Apply migrations atomically and reject modified applied migrations."""

    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            checksum TEXT NOT NULL,
            applied_at TEXT NOT NULL
        )
        """
    )
    applied = {
        int(row[0]): (str(row[1]), str(row[2]))
        for row in connection.execute(
            "SELECT version, name, checksum FROM schema_migrations ORDER BY version"
        )
    }
    for migration in migrations:
        existing = applied.get(migration.version)
        if existing is not None:
            if existing != (migration.name, migration.checksum):
                raise MigrationError(f"applied migration {migration.version} was modified")
            continue
        try:
            connection.execute("BEGIN IMMEDIATE")
            for statement in _split_statements(migration.sql):
                connection.execute(statement)
            connection.execute(
                "INSERT INTO schema_migrations(version, name, checksum, applied_at) "
                "VALUES (?, ?, ?, ?)",
                (
                    migration.version,
                    migration.name,
                    migration.checksum,
                    datetime.now(UTC).isoformat(),
                ),
            )
        except Exception:
            connection.rollback()
            raise
        else:
            connection.commit()


def _split_statements(sql: str) -> list[str]:
    """Split migration SQL; migrations intentionally avoid triggers and semicolons in strings."""

    return [statement.strip() for statement in sql.split(";") if statement.strip()]


class SQLiteStore:
    """One-writer SQLite store whose blocking work runs outside the event loop."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._writer_lock = asyncio.Lock()

    async def initialize(self) -> None:
        async with self._writer_lock:
            await asyncio.to_thread(self._initialize_sync)

    def _initialize_sync(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as connection, connection:
            apply_migrations(connection, load_migrations())

    def _connect(self, path: Path | None = None) -> sqlite3.Connection:
        connection = sqlite3.connect(path or self.path, timeout=5)
        try:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("PRAGMA busy_timeout = 5000")
            if path is None or path == self.path:
                connection.execute("PRAGMA journal_mode = WAL")
                connection.execute("PRAGMA synchronous = NORMAL")
        except BaseException as error:
            try:
                connection.close()
            except BaseException as cleanup_error:
                error.add_note(f"connection cleanup failed: {type(cleanup_error).__name__}")
            raise
        return connection

    async def run_transaction(self, work: Transaction[T]) -> T:
        async with self._writer_lock:
            # Shield the worker so caller cancellation cannot release the writer
            # lock while SQLite is still committing on the background thread.
            job = asyncio.create_task(asyncio.to_thread(self._run_transaction_sync, work))
            cancellation_requested = False
            while not job.done():
                try:
                    await asyncio.wait((job,))
                except asyncio.CancelledError:
                    cancellation_requested = True
            result = job.result()
            if cancellation_requested:
                raise asyncio.CancelledError
            return result

    def _run_transaction_sync(self, work: Transaction[T]) -> T:
        with closing(self._connect()) as connection, connection:
            try:
                connection.execute("BEGIN IMMEDIATE")
                result = work(connection)
            except Exception:
                connection.rollback()
                raise
            connection.commit()
            return result

    async def append_event_with_outbox(
        self,
        event: Event,
        *,
        subject: str,
        payload: bytes,
    ) -> bool:
        """Persist a domain event and its outgoing delivery in one transaction."""

        def write(connection: sqlite3.Connection) -> bool:
            event_id = str(event.event_id)
            inserted = connection.execute(
                "INSERT OR IGNORE INTO events"
                "(event_id, type, envelope_json, received_at, trace_id) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    event_id,
                    event.type,
                    event.model_dump_json(),
                    event.received_at.isoformat(),
                    event.trace_id,
                ),
            ).rowcount
            if not inserted:
                return False
            connection.execute(
                "INSERT INTO outbox(event_id, subject, payload, state, attempts) "
                "VALUES (?, ?, ?, 'pending', 0)",
                (event_id, subject, payload),
            )
            return True

        return await self.run_transaction(write)

    async def record_event(self, event: Event) -> bool:
        """Persist a provenance event without scheduling external delivery."""
        return await self.run_transaction(
            lambda connection: bool(
                connection.execute(
                    "INSERT OR IGNORE INTO events"
                    "(event_id, type, envelope_json, received_at, trace_id) VALUES (?, ?, ?, ?, ?)",
                    (
                        str(event.event_id),
                        event.type,
                        event.model_dump_json(),
                        event.received_at.isoformat(),
                        event.trace_id,
                    ),
                ).rowcount
            )
        )

    async def pending_outbox(self, *, limit: int = 100) -> list[OutboxRecord]:
        if limit < 1 or limit > 1000:
            raise ValueError("outbox limit must be between 1 and 1000")

        def read() -> list[OutboxRecord]:
            with closing(self._connect()) as connection, connection:
                rows = connection.execute(
                    "SELECT event_id, subject, payload, state, attempts, last_error FROM outbox "
                    "WHERE state = 'pending' ORDER BY rowid LIMIT ?",
                    (limit,),
                )
                return [
                    OutboxRecord(
                        event_id=str(row["event_id"]),
                        subject=str(row["subject"]),
                        payload=bytes(row["payload"]),
                        state=str(row["state"]),
                        attempts=int(row["attempts"]),
                        last_error=row["last_error"],
                    )
                    for row in rows
                ]

        return await asyncio.to_thread(read)

    async def mark_outbox_sent(self, event_id: str) -> bool:
        def update(connection: sqlite3.Connection) -> bool:
            return bool(
                connection.execute(
                    "UPDATE outbox SET state = 'sent', sent_at = ? "
                    "WHERE event_id = ? AND state = 'pending'",
                    (datetime.now(UTC).isoformat(), event_id),
                ).rowcount
            )

        return await self.run_transaction(update)

    async def mark_outbox_failed(
        self, event_id: str, error: str, *, max_attempts: int = 5
    ) -> str | None:
        """Record a delivery failure and quarantine after the bounded retry budget."""

        if max_attempts < 1:
            raise ValueError("max_attempts must be positive")

        def update(connection: sqlite3.Connection) -> str | None:
            row = connection.execute(
                "SELECT attempts FROM outbox WHERE event_id = ? AND state = 'pending'",
                (event_id,),
            ).fetchone()
            if row is None:
                return None
            attempts = int(row["attempts"]) + 1
            state = "quarantined" if attempts >= max_attempts else "pending"
            connection.execute(
                "UPDATE outbox SET attempts = ?, state = ?, last_error = ?, updated_at = ? "
                "WHERE event_id = ? AND state = 'pending'",
                (
                    attempts,
                    state,
                    error[:1024],
                    datetime.now(UTC).isoformat(),
                    event_id,
                ),
            )
            return state

        return await self.run_transaction(update)

    async def quarantined_outbox(self, *, limit: int = 100) -> list[OutboxRecord]:
        if not 1 <= limit <= 1000:
            raise ValueError("quarantine limit must be between 1 and 1000")

        def read() -> list[OutboxRecord]:
            with closing(self._connect()) as connection, connection:
                rows = connection.execute(
                    "SELECT event_id, subject, payload, state, attempts, last_error "
                    "FROM outbox WHERE state = 'quarantined' ORDER BY rowid LIMIT ?",
                    (limit,),
                )
                return [
                    OutboxRecord(
                        event_id=str(row["event_id"]),
                        subject=str(row["subject"]),
                        payload=bytes(row["payload"]),
                        state=str(row["state"]),
                        attempts=int(row["attempts"]),
                        last_error=row["last_error"],
                    )
                    for row in rows
                ]

        return await asyncio.to_thread(read)

    async def process_once(
        self,
        consumer_id: str,
        event_id: str,
        work: Transaction[T],
    ) -> tuple[bool, T | None]:
        """Run consumer work once; failure rolls back both work and inbox marker."""

        def process(connection: sqlite3.Connection) -> tuple[bool, T | None]:
            inserted = connection.execute(
                "INSERT OR IGNORE INTO inbox(consumer_id, event_id, processed_at) VALUES (?, ?, ?)",
                (consumer_id, event_id, datetime.now(UTC).isoformat()),
            ).rowcount
            if not inserted:
                return False, None
            return True, work(connection)

        return await self.run_transaction(process)

    async def integrity_check(self) -> str:
        def check() -> str:
            with closing(self._connect()) as connection, connection:
                row = connection.execute("PRAGMA integrity_check").fetchone()
                return str(row[0]) if row is not None else "missing result"

        return await asyncio.to_thread(check)

    async def backup_to(self, destination: Path) -> None:
        async with self._writer_lock:
            cancelled = ThreadEvent()
            context = copy_context()
            job = asyncio.get_running_loop().run_in_executor(
                None, context.run, self._backup_sync, destination, cancelled
            )
            cancellation_requested = False
            while not job.done():
                try:
                    await asyncio.wait((job,))
                except asyncio.CancelledError:
                    cancellation_requested = True
                    cancelled.set()
            job.result()
            if cancellation_requested:
                raise asyncio.CancelledError

    def _backup_sync(self, destination: Path, cancelled: ThreadEvent | None = None) -> None:
        def check_cancelled() -> None:
            if cancelled is not None and cancelled.is_set():
                raise asyncio.CancelledError

        def progress(status: int, _remaining: int, _total: int) -> None:
            if status != sqlite3.SQLITE_DONE:
                check_cancelled()

        check_cancelled()
        destination.parent.mkdir(parents=True, exist_ok=True)
        handle, temporary_name = tempfile.mkstemp(
            prefix=f".{destination.name}.", suffix=".tmp", dir=destination.parent
        )
        temporary = Path(temporary_name)
        connections: list[sqlite3.Connection] = []

        def close_connections(primary: BaseException | None = None) -> None:
            failure: BaseException | None = None
            while connections:
                connection = connections.pop()
                try:
                    connection.close()
                except BaseException as error:
                    if primary is not None:
                        primary.add_note(
                            f"backup connection cleanup failed: {type(error).__name__}"
                        )
                    elif failure is None:
                        failure = error
                    else:
                        failure.add_note(
                            f"backup connection cleanup failed: {type(error).__name__}"
                        )
            if failure is not None:
                raise failure

        try:
            os.close(handle)
            check_cancelled()
            source = self._connect()
            connections.append(source)
            target = self._connect(temporary)
            connections.append(target)
            source.backup(target, pages=64, progress=progress)
            check_cancelled()
            result = target.execute("PRAGMA integrity_check").fetchone()
            if result is None or result[0] != "ok":
                raise sqlite3.DatabaseError("backup integrity check failed")
            close_connections()
            check_cancelled()
            os.replace(temporary, destination)
        except BaseException as error:
            close_connections(error)
            try:
                temporary.unlink(missing_ok=True)
            except BaseException as cleanup_error:
                error.add_note(f"backup temporary cleanup failed: {type(cleanup_error).__name__}")
            raise
        else:
            temporary.unlink(missing_ok=True)

    async def restore_from(self, source: Path) -> None:
        async with self._writer_lock:
            cancelled = ThreadEvent()
            job = asyncio.create_task(asyncio.to_thread(self._restore_sync, source, cancelled))
            cancellation_requested = False
            while not job.done():
                try:
                    await asyncio.wait((job,))
                except asyncio.CancelledError:
                    cancellation_requested = True
                    cancelled.set()
            # Observe the worker's primary error before propagating a late cancellation.
            job.result()
            if cancellation_requested:
                raise asyncio.CancelledError

    def _restore_sync(self, source: Path, cancelled: ThreadEvent | None = None) -> None:
        def check_cancelled() -> None:
            if cancelled is not None and cancelled.is_set():
                raise asyncio.CancelledError

        def progress(status: int, _remaining: int, _total: int) -> None:
            # SQLITE_DONE is after commit; raising there cannot undo the copy.
            if status != sqlite3.SQLITE_DONE:
                check_cancelled()

        check_cancelled()
        if not source.is_file():
            raise FileNotFoundError(source)
        workspace = tempfile.TemporaryDirectory(prefix="siro-restore-candidate-")
        try:
            candidate_path = Path(workspace.name) / "candidate.db"
            uri = source.resolve().as_uri() + "?mode=ro"
            with closing(sqlite3.connect(uri, uri=True, timeout=5)) as backup:
                backup.execute("PRAGMA query_only=ON")
                with closing(self._connect(candidate_path)) as candidate:
                    backup.backup(candidate, pages=64, progress=progress)
            check_cancelled()
            with closing(self._connect(candidate_path)) as candidate:
                result = candidate.execute("PRAGMA integrity_check").fetchone()
                if result is None or result[0] != "ok":
                    raise sqlite3.DatabaseError("source backup integrity check failed")
                migrations = load_migrations()
                metadata = candidate.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='schema_migrations'"
                ).fetchone()
                if metadata is not None:
                    rows = candidate.execute(
                        "SELECT version FROM schema_migrations ORDER BY version"
                    ).fetchmany(len(migrations) + 1)
                    if len(rows) > len(migrations) or any(
                        type(row[0]) is not int or row[0] != version
                        for version, row in enumerate(rows, start=1)
                    ):
                        raise MigrationError("backup migration versions must be a known prefix")
                apply_migrations(candidate, migrations)
                result = candidate.execute("PRAGMA integrity_check").fetchone()
                if result is None or result[0] != "ok":
                    raise sqlite3.DatabaseError("restored candidate integrity check failed")
                check_cancelled()
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with closing(self._connect()) as target:
                    check_cancelled()
                    candidate.backup(target, pages=64, progress=progress)
        except BaseException as error:
            try:
                workspace.cleanup()
            except OSError as cleanup_error:
                error.add_note(f"restore candidate cleanup failed: {type(cleanup_error).__name__}")
            raise
        else:
            workspace.cleanup()
