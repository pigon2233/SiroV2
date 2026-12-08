"""Memory curation, reflection, and memory organization HTTP routes."""

from __future__ import annotations

import asyncio
from collections.abc import Callable

from fastapi import FastAPI, Header, HTTPException, Query

from siro.services.agent.memory_curator import MemoryCurationDryRun
from siro.services.agent.organization import MemoryOrganizer
from siro.services.agent.reflection import Reflection
from siro.services.presentation.gateway_schemas import CurationModeBody


def register_memory_curation_routes(
    app: FastAPI,
    *,
    require_token: Callable[[str | None], None],
    memory_curation: MemoryCurationDryRun | None,
    reflection: Reflection | None,
    memory_organizer: MemoryOrganizer | None,
    background_curation: set[asyncio.Task[int]],
    background_reflection: set[asyncio.Task[dict[str, object]]],
) -> None:
    """Attach /v1/memory-curation*, /v1/reflection*, and /v1/memory-organization routes."""

    @app.get("/v1/memory-curation")
    async def memory_curation_records(
        limit: int = Query(default=100, ge=1, le=500),
        authorization: str | None = Header(default=None),
    ) -> dict[str, object]:
        """D80 P2a: what the write gate would have done. Nothing here changes memories."""
        require_token(authorization)
        if memory_curation is None:
            return {
                "available": False,
                "dry_run": True,
                "mode": "dry-run",
                "backfill": "unavailable",
                "records": [],
            }
        return {
            "available": True,
            "dry_run": memory_curation.mode != "apply",
            "mode": memory_curation.mode,
            "backfill": memory_curation.backfill_state,
            "records": await memory_curation.records(limit),
        }

    @app.get("/v1/reflection")
    async def reflection_records(
        authorization: str | None = Header(default=None),
    ) -> dict[str, object]:
        """D80 D7 B: habits SIRO inferred across several messages (inferred, not owner-stated)."""
        require_token(authorization)
        if reflection is None:
            return {"available": False, "state": "unavailable", "records": []}
        records = await asyncio.to_thread(reflection.records)
        return {"available": True, "state": reflection.state, "records": records}

    @app.post("/v1/reflection/run")
    async def reflection_run(authorization: str | None = Header(default=None)) -> dict[str, object]:
        require_token(authorization)
        if reflection is None:
            raise HTTPException(status_code=503, detail="reflection is unavailable")
        if reflection.state == "running":
            return {"started": False, "state": "running"}
        task = asyncio.create_task(reflection.run(force=True))
        background_reflection.add(task)
        task.add_done_callback(background_reflection.discard)
        return {"started": True, "state": "running"}

    @app.put("/v1/memory-curation/mode")
    async def memory_curation_mode(
        body: CurationModeBody, authorization: str | None = Header(default=None)
    ) -> dict[str, object]:
        """Owner switch: apply invalidates duplicates and superseded memories (undoable)."""
        require_token(authorization)
        if memory_curation is None:
            raise HTTPException(status_code=503, detail="memory curation is unavailable")
        await memory_curation.set_mode(body.mode)
        return {"mode": memory_curation.mode}

    @app.post("/v1/memory-curation/{record_id}/undo")
    async def memory_curation_undo(
        record_id: str, authorization: str | None = Header(default=None)
    ) -> dict[str, object]:
        require_token(authorization)
        if memory_curation is None:
            raise HTTPException(status_code=503, detail="memory curation is unavailable")
        return {"reopened": await memory_curation.undo(record_id)}

    @app.post("/v1/memory-curation/backfill")
    async def memory_curation_backfill(
        authorization: str | None = Header(default=None),
    ) -> dict[str, object]:
        require_token(authorization)
        if memory_curation is None:
            raise HTTPException(status_code=503, detail="memory curation is unavailable")
        if memory_curation.backfill_state == "running":
            return {"started": False, "backfill": "running"}
        task = asyncio.create_task(memory_curation.backfill())
        background_curation.add(task)
        task.add_done_callback(background_curation.discard)
        return {"started": True, "backfill": "running"}

    @app.get("/v1/memory-organization")
    async def organization_status(
        authorization: str | None = Header(default=None),
    ) -> dict[str, object]:
        require_token(authorization)
        if memory_organizer is None:
            return {"enabled": False, "state": "unavailable", "groups": []}
        return await memory_organizer.snapshot()

    @app.post("/v1/memory-organization")
    async def organization_control(
        enabled: bool = Query(),
        refresh: bool = Query(default=False),
        authorization: str | None = Header(default=None),
    ) -> dict[str, object]:
        require_token(authorization)
        if memory_organizer is None:
            raise HTTPException(status_code=503, detail="memory organization unavailable")
        await memory_organizer.configure(enabled)
        if refresh and enabled:
            memory_organizer.request()
        return await memory_organizer.snapshot()
