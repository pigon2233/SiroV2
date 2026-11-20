"""Loopback routes for the agenda. The gateway builds the Agenda and the background tick."""

from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, HTTPException, Request

from siro.agenda.core import Agenda

_LOCAL = {"127.0.0.1", "testclient"}


def _local(request: Request) -> None:
    if request.client is None or request.client.host not in _LOCAL:
        raise HTTPException(status_code=403, detail="loopback only")


def build_router(agenda: Agenda) -> APIRouter:
    router = APIRouter(prefix="/v1/agenda")

    @router.get("")
    def items(request: Request) -> dict[str, object]:
        _local(request)
        return {"items": agenda.items()}

    @router.post("/tick")
    async def tick(request: Request) -> dict[str, object]:
        _local(request)
        return await agenda.tick(datetime.now().astimezone(), force=True)

    return router
