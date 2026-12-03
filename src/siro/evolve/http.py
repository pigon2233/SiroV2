"""Loopback routes + the background observer. Off with SIRO_EVOLVE_OBSERVE=0."""

from __future__ import annotations

import asyncio
import logging
import os
import threading
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request

from siro.evolve import evolver, exam, friction, gaps, genome, trainer
from siro.self_versions.store import DATABASE_NAME, data_dir
from siro.services.hands.agent import JsonChat
from siro.services.hands.client import HandsClient, binary_from_env

FLAG = "SIRO_EVOLVE_OBSERVE"
_log = logging.getLogger("siro.evolve")
_LOCAL = {"127.0.0.1", "testclient"}
HISTORY_SHOWN = 14


def _loader(data: Path) -> Callable[[], genome.Genome]:
    return lambda: genome.load(data)


async def evolve_tonight(
    client: HandsClient,
    data: Path,
    decide: JsonChat,
    report: dict[str, Any],
    day: str,
    *,
    force: bool,
) -> dict[str, Any]:
    """Canary first; then, unless that just rolled back, one evolve run on a failing exam."""
    if not force:
        canary = evolver.canary_check(data, report, day)
        if canary is not None and canary["rollback"]:
            return canary

    async def trial() -> dict[str, Any]:
        return await exam.run_exam(
            client, decide, data, candidate=True, genome_loader=_loader(data)
        )

    async def owner_away() -> bool:
        return float((await client.request("idle"))["idle_seconds"]) >= evolver.IDLE_MIN_SECONDS

    return await evolver.evolve(data, report, trial, idle=None if force else owner_away, today=day)


async def train_tonight(
    client: HandsClient,
    data: Path,
    decide: JsonChat,
    outcome: dict[str, Any],
    report: dict[str, Any],
    now: datetime,
) -> None:
    """After exam + genome evolve: maybe train a candidate decider (score judged by the exam)."""
    if not trainer.should_train(data)[0]:
        return
    score = float(outcome.get("result", report["score"]))  # the genome as it now stands
    if outcome.get("kind") == "evolve" and not outcome.get("adopted"):
        score = float(report["score"])
    if score >= 1.0:  # a perfect exam cannot improve
        return

    async def owner_away() -> bool:
        return float((await client.request("idle"))["idle_seconds"]) >= evolver.IDLE_MIN_SECONDS

    async def trial() -> dict[str, Any]:
        return await exam.run_exam(
            client, decide, data, candidate=True, genome_loader=_loader(data)
        )

    await trainer.run(
        data,
        trainer.system_backend(data),
        trial,
        {"score": score},
        idle=owner_away,
        today=now.date().isoformat(),
    )


def genome_decider(data: Path, default: str, values: Mapping[str, str]) -> JsonChat:
    """Decider whose model is re-read from the genome on every call (time machine rolls it back)."""
    from siro.services.agent.tool_decision import ollama_json_chat

    async def chat(system: str, user: str, schema: Mapping[str, Any], num_predict: int) -> str:
        model = genome.resolve_model(data, default)
        return await ollama_json_chat(model, values)(system, user, schema, num_predict)

    return chat


def decide_from_env(
    values: Mapping[str, str] | None = None, data: Path | None = None
) -> JsonChat | None:
    values = os.environ if values is None else values
    model = values.get("SIRO_HANDS_MODEL") or values.get("SIRO_OLLAMA_MODEL")
    if not model:
        return None
    return genome_decider(data or data_dir(), model, values)


def refresh_day(data: Path, day: str) -> dict[str, object]:
    friction.write_day(data, data / DATABASE_NAME, day)
    return gaps.write(data, day)


def _local(request: Request) -> None:
    if request.client is None or request.client.host not in _LOCAL:
        raise HTTPException(status_code=403, detail="loopback only")


def build_router(
    data: Path, decide: JsonChat | None, binary: Path, busy: threading.Lock
) -> APIRouter:
    router = APIRouter(prefix="/v1/evolve")

    @router.get("/gaps")
    def latest_gaps(request: Request) -> dict[str, object]:
        _local(request)
        return {"gaps": gaps.latest(data)}

    @router.get("/exam")
    def history(request: Request) -> dict[str, object]:
        _local(request)
        return {"exams": gaps.exam_history(data)[-HISTORY_SHOWN:]}

    @router.get("/growth")
    def growth(request: Request) -> dict[str, object]:
        _local(request)
        return {"growth": evolver.read_growth(data)[-HISTORY_SHOWN:]}

    @router.post("/exam/run")
    async def run_now(request: Request) -> dict[str, object]:
        _local(request)
        if decide is None or not binary.is_file():
            raise HTTPException(status_code=503, detail="hands or model not available")
        if not busy.acquire(blocking=False):
            raise HTTPException(status_code=409, detail="an exam is already running")
        try:
            return await exam.run_with_own_client(binary, decide, data, genome_loader=_loader(data))
        finally:
            busy.release()

    return router


def _tick(data: Path, decide: JsonChat | None, binary: Path, busy: threading.Lock) -> None:
    now = datetime.now().astimezone()
    yesterday = (now - timedelta(days=1)).date().isoformat()
    if not (gaps.evolve_dir(data) / f"friction-{yesterday}.jsonl").is_file():
        refresh_day(data, yesterday)
    if decide is None or not binary.is_file() or not busy.acquire(blocking=False):
        return
    try:

        async def go() -> None:
            client = HandsClient(binary)
            try:
                if await exam.gate_open(client, data, now):
                    report = await exam.run_exam(client, decide, data, genome_loader=_loader(data))
                    refresh_day(data, now.date().isoformat())
                    if evolver.evolve_enabled():
                        outcome = await evolve_tonight(
                            client, data, decide, report, now.date().isoformat(), force=False
                        )
                        if trainer.train_enabled() and outcome.get("kind") != "canary":
                            await train_tonight(client, data, decide, outcome, report, now)
            finally:
                await client.close()

        asyncio.run(go())
    finally:
        busy.release()


def _loop(data: Path, decide: JsonChat | None, binary: Path, busy: threading.Lock) -> None:
    stop = threading.Event()
    if stop.wait(600):  # let startup finish first
        return
    while not stop.is_set():
        try:
            _tick(data, decide, binary, busy)
        except Exception:
            _log.exception("evolve observer tick failed")
        stop.wait(3600)


def router_from_env() -> APIRouter | None:
    if os.environ.get(FLAG, "1") == "0":
        return None
    data = data_dir()
    decide = decide_from_env()
    binary = binary_from_env()
    busy = threading.Lock()
    threading.Thread(
        target=_loop, args=(data, decide, binary, busy), name="siro-evolve", daemon=True
    ).start()
    return build_router(data, decide, binary, busy)
