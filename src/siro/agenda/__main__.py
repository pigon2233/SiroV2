"""`python -m siro.agenda list|produce|preview` (uses SIRO_DATA_DIR and the local Ollama model).

``preview`` renders the next item's sentence with the local model and speaks nothing.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from collections.abc import Awaitable, Callable
from datetime import datetime

import httpx

from siro.adapters.models import ollama_options
from siro.agenda.core import Agenda
from siro.self_versions.store import data_dir
from siro.services.agent.tool_decision import NUM_CTX, _ollama_base


def ollama_ask_from_env() -> Callable[[str], Awaitable[str | None]] | None:
    model = os.environ.get("SIRO_OLLAMA_MODEL") or os.environ.get("SIRO_HANDS_MODEL")
    if not model:
        return None
    base = _ollama_base(os.environ)

    async def ask(prompt: str) -> str | None:
        options: dict[str, object] = {
            "temperature": 0.7,
            "num_predict": 160,
            "num_ctx": ollama_options.context_length(os.environ, model, NUM_CTX),
        }
        if (layers := ollama_options.gpu_layers(os.environ, model)) is not None:
            options["num_gpu"] = layers
        async with httpx.AsyncClient(trust_env=False, timeout=120.0) as client:
            response = await client.post(
                f"{base}/api/chat",
                json={
                    "model": model,
                    "stream": False,
                    "think": False,
                    "options": options,
                    "keep_alive": ollama_options.keep_alive(os.environ),
                    "messages": [{"role": "user", "content": prompt}],
                },
            )
        response.raise_for_status()
        return str(response.json()["message"].get("content") or "")

    return ask


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m siro.agenda")
    parser.add_argument("command", choices=["list", "produce", "preview"])
    parser.add_argument("--kind", help="preview: only items of this kind, e.g. growth")
    args = parser.parse_args(argv)
    agenda = Agenda(data_dir(), ask=ollama_ask_from_env())
    now = datetime.now().astimezone()
    result: object
    if args.command == "list":
        result = agenda.items()
    elif args.command == "produce":
        result = asyncio.run(agenda.produce(now))
    else:
        result = asyncio.run(agenda.preview(now, args.kind))
    json.dump(result, sys.stdout, ensure_ascii=False, indent=1)
    print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
