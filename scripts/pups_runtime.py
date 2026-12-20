"""Offline SIRO model-port checks. Only synthetic prompts, never dispatch tools."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from unittest.mock import patch

from scripts.probe_qwen4_pups import MIB, proc_value
from siro.adapters.models.pups import PupsModel
from siro.adapters.models.router import choose_conversation_model
from siro.ports.models import (
    CancellationToken,
    ModelChunk,
    ModelMessage,
    ModelRequest,
    Privacy,
    ToolDefinition,
)


async def check(model: PupsModel, *, tool: bool, native: bool = False) -> bool:
    note = ToolDefinition(
        "read_note",
        "讀取指定的測試筆記",
        {
            "type": "object",
            "properties": {"id": {"type": "string"}},
            "required": ["id"],
            "additionalProperties": False,
        },
    )
    prompt = (
        "請用工具讀取編號 T-17 的測試筆記。只呼叫一次。"
        if tool
        else "逐字轉為繁體字。不要加標點或解釋。\n测试电脑与软体"
    )
    request = ModelRequest(
        prompt,
        "synthetic",
        max_output_tokens=64,
        tools=(note,) if tool else (),
        messages=(ModelMessage("user", prompt),) if native else (),
        conversation_id="synthetic-check",
    )
    text = ""
    calls = []
    finished = False
    usage = 0
    io = Path("/proc/self/io")
    start = time.monotonic()
    before = proc_value(io, "read_bytes")
    count = await asyncio.to_thread(model.count, request) - request.max_output_tokens
    first = None
    async for chunk in model.stream(request, CancellationToken()):
        if first is None:
            first = time.monotonic() - start
        if chunk.kind == "text":
            text += chunk.text
        elif chunk.tool_call:
            calls.append((chunk.tool_call.name, chunk.tool_call.arguments))
        elif chunk.kind == "finished":
            finished = True
        elif chunk.kind == "usage":
            usage = chunk.usage_tokens
    ok = (
        finished
        and usage > count
        and (
            (not text and calls == [("read_note", {"id": "T-17"})])
            if tool
            else (not calls and text.strip() == "測試電腦與軟體")
        )
    )
    print(
        json.dumps(
            {
                "pass": ok,
                "text": text,
                "tool_proposals": calls,
                "prompt_tokens": count,
                "output_including_stop": usage - count,
                "first_event_s": first,
                "total_s": time.monotonic() - start,
                "read_mib": (proc_value(io, "read_bytes") - before) / MIB,
                "peak_rss_mib": proc_value(Path("/proc/self/status"), "VmHWM") / 1024,
            },
            ensure_ascii=False,
        ),
        flush=True,
    )
    return ok


async def check_cancel(model: PupsModel) -> bool:
    """Measure both the end of the visible stream and release of the inference slot."""
    token = CancellationToken()
    request = ModelRequest("合成中斷測試。" * 160, "cancel", max_output_tokens=16)
    cancelled = 0.0

    def interrupt() -> None:
        nonlocal cancelled
        cancelled = time.monotonic()
        token.cancel()

    def wait_idle() -> bool:
        if not model._busy.acquire(timeout=10):
            return False
        model._busy.release()
        return True

    timer = asyncio.get_running_loop().call_later(0.5, interrupt)
    try:
        chunks = [chunk async for chunk in model.stream(request, token)]
    finally:
        timer.cancel()
    ended = time.monotonic()
    idle = await asyncio.to_thread(wait_idle)
    ok = token.cancelled and not chunks and idle
    print(
        json.dumps(
            {
                "pass": ok,
                "cancel_stream_s": ended - cancelled if cancelled else None,
                "cancel_idle_s": time.monotonic() - cancelled if cancelled and idle else None,
                "chunks": len(chunks),
            }
        ),
        flush=True,
    )
    return ok


async def check_priority(model: PupsModel) -> bool:
    """Measure actual worker handover, not just cancellation of the visible stream."""
    if not await check(model, tool=False):
        return False
    started = threading.Event()
    handover: list[float] = []
    infer = model._infer

    def measure(
        request: ModelRequest,
        stop: threading.Event,
        send: Callable[[ModelChunk], None] | None,
    ) -> None:
        if request.conversation_id:
            handover.append(time.monotonic() - start)
        else:
            started.set()
        infer(request, stop, send)

    async def auxiliary() -> bool:
        request = ModelRequest("背景摘要測試。" * 160, "aux", max_output_tokens=16)
        try:
            async for _ in model.stream(request, cancellation):
                return False
        except RuntimeError as exc:
            return str(exc) == "Pups auxiliary inference preempted"
        return False

    cancellation = CancellationToken()
    with patch.object(model, "_infer", measure):
        task = asyncio.create_task(auxiliary())
        try:
            if not await asyncio.to_thread(started.wait, 3):
                return False
            await asyncio.sleep(0.5)
            start = time.monotonic()
            reply = await check(model, tool=False, native=True)
            ok = reply and await task and len(handover) == 1 and handover[0] < 1
            print(json.dumps({"pass": ok, "foreground_worker_start_s": handover}), flush=True)
            return ok
        finally:
            cancellation.cancel()
            await asyncio.gather(task, return_exceptions=True)


def check_gateway(
    *, follow_up: bool = False, idle_resume: bool = False, memory_cycle: bool = False
) -> bool:
    """Isolated real Gateway probe. Never dispatch proposals or listen on a port."""
    import uvicorn
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from siro.adapters.models.pups_compact import compact_system
    from siro.adapters.models.pups_runtime import Prefix, Session
    from siro.core.memory import LIVE_CONTEXT_MARKER
    from siro.services.presentation.gateway import main as serve

    ready = threading.Event()
    failed = threading.Event()
    warmup, infer, restore = PupsModel.warmup, PupsModel._infer, Session.restore
    started = time.monotonic()
    hits: list[int] = []
    passed = 0
    first: float | None = None
    answer: list[str] = []
    baseline = (
        PupsModel.from_env({**os.environ, "SIRO_PUPS_COMPACT_MEMORY": "0"})
        if memory_cycle
        else None
    )
    prompts = [
        "妳好，請只用繁體中文回答一句簡短的問候，不用工具。",  # noqa: RUF001
        "再用繁體中文說一句簡短的晚安，不用工具。",  # noqa: RUF001
    ]
    if follow_up:
        prompts.extend(
            [
                "假設故事裡的船名是「藍松果」。只回答「收到」，不用工具。",  # noqa: RUF001
                "剛才故事裡的船叫什麼名字？只回答船名，不用工具。",  # noqa: RUF001
            ]
        )
    if memory_cycle:
        question = "我的天文社代號是什麼？只回答代號，沒有資料就說不知道，不用工具。"  # noqa: RUF001
        prompts = ["請記住：我的天文社代號是紫杉七號。", question, question, question]  # noqa: RUF001

    async def warm(model: PupsModel, request: ModelRequest) -> None:
        try:
            await warmup(model, request)
            print(json.dumps({"startup_and_warm_s": time.monotonic() - started}), flush=True)
        except Exception:
            failed.set()
            raise
        finally:
            ready.set()

    def reuse(session: Session, prefix: Prefix) -> None:
        if not hits:
            arrays = [*prefix.conv.values(), *prefix.states.values(), *prefix.index.values()]
            for key, value in prefix.kv.values():
                arrays.extend((key, value))
            size = sum(a.nbytes for a in arrays) / MIB
            print(json.dumps({"prefix_arrays_mib": size}), flush=True)
        hits.append(len(prefix.tokens))
        restore(session, prefix)

    def measure(
        model: PupsModel,
        request: ModelRequest,
        stop: threading.Event,
        send: Callable[[ModelChunk], None] | None,
    ) -> None:
        if request.privacy != Privacy.LOCAL_ONLY:
            raise RuntimeError("unexpected cloud routing")
        if send is None:
            infer(model, request, stop, None)
            return
        if baseline and request.conversation_id == "browser":
            content = compact_system(request, compact_memory=True)
            fixed, _, live = content.partition(LIVE_CONTEXT_MARKER)
            expected = ("紫杉七號", "紫杉七號", "青銅九號", None)[passed]
            if any(code in fixed for code in ("紫杉七號", "青銅九號")):
                raise RuntimeError("dynamic fact entered static prompt")
            if expected:
                if '"owner_memories":' not in live or expected not in live:
                    raise RuntimeError("missing compact memory")
            elif "NO_SOURCE" not in live:
                raise RuntimeError("expected no memory after deletion")
            for code in ("紫杉七號", "青銅九號"):
                if code != expected and any(code in m.content for m in request.messages):
                    raise RuntimeError("unexpected stale synthetic fact")
            print(
                json.dumps(
                    {"prior_input_tokens": baseline.count(request) - request.max_output_tokens}
                ),
                flush=True,
            )

        def text_only(chunk: ModelChunk) -> None:
            nonlocal first
            if chunk.tool_call is not None:
                raise RuntimeError("probe forbids tool execution")
            # Idle maintenance can also call the model; it isn't the user's reply.
            if request.conversation_id == "browser" and chunk.kind == "text" and chunk.text:
                if first is None:
                    first = time.monotonic() - started
                answer.append(chunk.text)
            send(chunk)

        print(
            json.dumps(
                {
                    "foreground": request.conversation_id == "browser",
                    "tokens": model.count(request) - request.max_output_tokens,
                    "tools": len(request.tools),
                }
            ),
            flush=True,
        )
        infer(model, request, stop, text_only)

    def run(app: FastAPI, **kwargs: object) -> None:
        nonlocal started, passed, first
        with TestClient(app) as client:
            if not ready.wait(900):
                raise TimeoutError("warmup did not complete")
            if failed.is_set():
                return
            for turn, prompt in enumerate(prompts, 1):
                if idle_resume and turn == 2:
                    print(json.dumps({"idle_before_turn_2_s": 305}), flush=True)
                    time.sleep(305)
                first = None
                answer.clear()
                started = time.monotonic()
                token = client.post(
                    "/v1/session", headers={"origin": "http://127.0.0.1:8000"}
                ).json()["token"]
                headers = {"authorization": f"Bearer {token}"}
                if memory_cycle and turn > 1:
                    records = client.get("/v1/memories", headers=headers).json()["items"]
                    if len(records) != 1 or not records[0]["source_event_ids"]:
                        raise RuntimeError("expected one sourced synthetic memory")
                    path = "/v1/memories/" + records[0]["memory_id"]
                    if turn == 3:
                        corrected = client.post(
                            path + "/correct",
                            headers=headers,
                            json={"text": "我的天文社代號是青銅九號。"},
                        )
                        if corrected.raise_for_status().json()["revision"] != 2:
                            raise RuntimeError("memory correction was not persisted")
                    elif turn == 4:
                        client.delete(path, headers=headers).raise_for_status()
                        if client.get("/v1/memories", headers=headers).json()["items"]:
                            raise RuntimeError("expected no active memory")
                    started = time.monotonic()
                response = client.post(
                    "/v1/conversations/browser/turns", headers=headers, json={"text": prompt}
                )
                result = client.get("/v1/agent-runs/browser", headers=headers).json()
                total = time.monotonic() - started
                ok = (
                    response.status_code == 200
                    and result.get("state") == "completed"
                    and result.get("backend") == PupsModel.name
                    and result.get("error") is None
                    and first is not None
                    and total < 120
                    and len(hits) == passed + 1
                    and (not follow_up or turn != 4 or "藍松果" in "".join(answer))
                )
                if memory_cycle:
                    text = "".join(answer)
                    if turn == 2:
                        ok = ok and "紫杉七號" in text
                    elif turn == 3:
                        ok = ok and "青銅九號" in text and "紫杉" not in text
                    elif turn == 4:
                        ok = (
                            ok and "不知道" in text and not any(k in text for k in ("紫杉", "青銅"))
                        )
                print(
                    json.dumps(
                        {
                            "pass": ok,
                            "turn": turn,
                            "synthetic_answer": "".join(answer),
                            "first_s": first,
                            "total_s": total,
                            "restored": hits,
                            "error": result.get("error"),
                            "peak_rss_mib": proc_value(Path("/proc/self/status"), "VmHWM") / 1024,
                        },
                        ensure_ascii=False,
                    ),
                    flush=True,
                )
                if not ok:
                    return
                passed += 1

    with (
        patch.object(uvicorn, "run", run),
        patch.object(PupsModel, "warmup", warm),
        patch.object(PupsModel, "_infer", measure),
        patch.object(Session, "restore", reuse),
    ):
        serve()
    return passed == len(prompts)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("model", type=Path)
    parser.add_argument("--library", type=Path, required=True)
    parser.add_argument("--tokenizer", type=Path, required=True)
    parser.add_argument("--threads", type=int, default=6)
    parser.add_argument("--gateway", action="store_true", help="test two post-warmup 120s turns")
    parser.add_argument("--priority-probe", action="store_true", help="interrupt local side work")
    cases = parser.add_mutually_exclusive_group()
    cases.add_argument("--follow-up", action="store_true", help="add two synthetic history turns")
    cases.add_argument(
        "--memory-cycle", action="store_true", help="store, recall, correct and delete a test fact"
    )
    parser.add_argument(
        "--idle-resume", action="store_true", help="keep startup prefix and idle 305s after turn 1"
    )
    parser.add_argument("--compact-context", action="store_true", help="deduplicate local context")
    parser.add_argument(
        "--cache-prefix", action="store_true", help="also repeat the tool prompt with prefix reuse"
    )
    args = parser.parse_args()
    if args.priority_probe and (args.gateway or args.cache_prefix):
        parser.error("--priority-probe is a separate model-port scenario")
    if (args.follow_up or args.idle_resume or args.memory_cycle) and not args.gateway:
        parser.error("--follow-up, --memory-cycle and --idle-resume require --gateway")
    with tempfile.TemporaryDirectory() as tmp:
        env = {
            "SIRO_PUPS_ENABLED": "1",
            "SIRO_PUPS_MODEL": str(args.model.resolve()),
            "SIRO_PUPS_CPU_LIBRARY": str(args.library.resolve()),
            "SIRO_PUPS_TOKENIZER": str(args.tokenizer.resolve()),
            "SIRO_PUPS_THREADS": str(args.threads),
            "SIRO_PUPS_FOREGROUND_PRIORITY": "1" if args.priority_probe else "0",
            "SIRO_PUPS_PREFIX_CACHE": "1" if args.cache_prefix or args.gateway else "0",
            "SIRO_PUPS_COMPACT_CONTEXT": "1" if args.compact_context or args.memory_cycle else "0",
        }
        if args.gateway:
            if args.memory_cycle:
                env.update(
                    SIRO_PUPS_COMPACT_MEMORY="1",
                    SIRO_PUPS_FOREGROUND_PRIORITY="1",
                    SIRO_AUTO_MEMORY="0",
                    SIRO_REFLECTION="0",
                )
            env.update(
                HOME=tmp,
                PATH="/usr/bin:/bin",
                LANG="C.UTF-8",
                OPENBLAS_NUM_THREADS="1",
                OMP_WAIT_POLICY="PASSIVE",
                SIRO_DATA_DIR=tmp,
                SIRO_PUPS_WARM_SESSION="browser",
                SIRO_PUPS_KEEP_WARM="1" if args.idle_resume or args.memory_cycle else "0",
                SIRO_RUNTIME_PROFILE="candidate",
                SIRO_TTS_WARM="0",
                SIRO_CLAUDE_ENABLED="0",
                SIRO_WORKSPACE_ENABLED="0",
                SIRO_TURN_TIMEOUT_SECONDS="120",
                SIRO_MODEL_MAX_OUTPUT_TOKENS="80",
            )
            with patch.dict(os.environ, env, clear=True):
                passed = check_gateway(
                    follow_up=args.follow_up,
                    idle_resume=args.idle_resume,
                    memory_cycle=args.memory_cycle,
                )
                return 0 if passed else 1
        choice = choose_conversation_model(env, data_dir=Path(tmp))
        if not isinstance(choice.model, PupsModel):
            raise RuntimeError("wrong provider")
        if args.priority_probe:
            return 0 if asyncio.run(check_priority(choice.model)) else 1
        return asyncio.run(check_port(choice.model, args.cache_prefix))


async def check_port(model: PupsModel, cache_prefix: bool) -> int:
    async with asyncio.timeout(600):
        cold = await check(model, tool=False)
        warm = await check(model, tool=False)
        tool = await check(model, tool=True)
        repeat = not cache_prefix or await check(model, tool=True)
        cancelled = await check_cancel(model)
    return 0 if cold and warm and tool and repeat and cancelled else 1


if __name__ == "__main__":
    raise SystemExit(main())
