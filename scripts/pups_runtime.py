"""Offline SIRO model-port checks. Only synthetic prompts, never dispatch tools."""

from __future__ import annotations

import argparse
import asyncio
import json
import tempfile
import time
from pathlib import Path

from scripts.probe_qwen4_pups import MIB, proc_value
from siro.adapters.models.pups import PupsModel
from siro.adapters.models.router import choose_conversation_model
from siro.ports.models import CancellationToken, ModelRequest, ToolDefinition


async def check(model: PupsModel, *, tool: bool) -> bool:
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
    request = ModelRequest(
        "請用工具讀取編號 T-17 的測試筆記。只呼叫一次。"
        if tool
        else "逐字轉為繁體字。不要加標點或解釋。\n测试电脑与软体",
        "synthetic",
        max_output_tokens=64,
        tools=(note,) if tool else (),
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


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("model", type=Path)
    parser.add_argument("--library", type=Path, required=True)
    parser.add_argument("--tokenizer", type=Path, required=True)
    parser.add_argument("--threads", type=int, default=6)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        choice = choose_conversation_model(
            {
                "SIRO_PUPS_ENABLED": "1",
                "SIRO_PUPS_MODEL": str(args.model.resolve()),
                "SIRO_PUPS_CPU_LIBRARY": str(args.library.resolve()),
                "SIRO_PUPS_TOKENIZER": str(args.tokenizer.resolve()),
                "SIRO_PUPS_THREADS": str(args.threads),
            },
            data_dir=Path(tmp),
        )
        if not isinstance(choice.model, PupsModel):
            raise RuntimeError("wrong provider")
        async with asyncio.timeout(450):
            cold = await check(choice.model, tool=False)
            warm = await check(choice.model, tool=False)
            tool = await check(choice.model, tool=True)
    return 0 if cold and warm and tool else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
