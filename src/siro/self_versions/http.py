"""Loopback HTTP routes + the daily automatic snapshot. Off with SIRO_SELF_VERSIONS=0."""

from __future__ import annotations

import logging
import os
import threading
from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from siro.self_versions.store import PARTS, SelfVersions, as_dict, data_dir

FLAG = "SIRO_SELF_VERSIONS"
INTERVAL_ENV = "SIRO_SELF_VERSIONS_HOURS"
_log = logging.getLogger("siro.self_versions")
_LOCAL = {"127.0.0.1", "testclient"}


class RestoreBody(BaseModel):
    version: str
    parts: list[str] = sorted(PARTS)


class SnapshotBody(BaseModel):
    reason: str = "manual"
    pinned: bool = False


def _local(request: Request) -> None:
    if request.client is None or request.client.host not in _LOCAL:
        raise HTTPException(status_code=403, detail="loopback only")


def build_router(store: SelfVersions) -> APIRouter:
    router = APIRouter(prefix="/v1/self/versions")

    @router.get("")
    def list_versions(request: Request) -> dict[str, object]:
        _local(request)
        return {
            "versions": [as_dict(v) for v in store.list()],
            "constitution_changed": store.constitution_changed(),
        }

    @router.post("")
    def snapshot(request: Request, body: SnapshotBody) -> dict[str, object]:
        _local(request)
        return as_dict(store.snapshot(body.reason, pinned=body.pinned))

    @router.get("/{version}/diff")
    def diff(request: Request, version: str, against: str | None = None) -> dict[str, object]:
        _local(request)
        try:
            return store.diff(version, against)
        except (ValueError, FileNotFoundError) as error:
            raise HTTPException(status_code=404, detail=str(error)) from error

    @router.post("/restore")
    def restore(request: Request, body: RestoreBody) -> dict[str, object]:
        _local(request)
        try:
            return store.restore(body.version, frozenset(body.parts))
        except (ValueError, FileNotFoundError) as error:
            raise HTTPException(status_code=400, detail=str(error)) from error

    return router


def _auto_loop(store: SelfVersions, every: timedelta, stop: threading.Event) -> None:
    # Wait a little so startup (model loads, migrations) finishes first.
    if stop.wait(300):
        return
    while not stop.is_set():
        latest = store.latest()
        due = (
            latest is None
            or datetime.now(UTC) - datetime.fromisoformat(latest.created_at) >= every * 0.9
        )
        if due:
            try:
                info = store.snapshot("daily automatic")
                _log.info("self snapshot %s saved", info.version)
            except Exception:
                _log.exception("self snapshot failed")
        if stop.wait(3600):
            return


def router_from_env() -> APIRouter | None:
    if os.environ.get(FLAG, "1") == "0":
        return None
    store = SelfVersions(data_dir())
    hours = float(os.environ.get(INTERVAL_ENV, "24"))
    stop = threading.Event()
    threading.Thread(
        target=_auto_loop,
        args=(store, timedelta(hours=hours), stop),
        name="siro-self-versions",
        daemon=True,
    ).start()
    return build_router(store)
