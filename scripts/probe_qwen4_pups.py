"""Verify the pinned Loyal 35B repack, optionally smoke-test a dedicated Linux CPU server.

No SIRO configuration, user messages, tool execution, provider fallback or model downloads.
Use --server only with a reviewed, patched llama-server binary inside a memory-limited scope.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx

# DogukanUrker/Pack-of-Pups-PTQ1_S-GGUF @ e74a73f399dfdd0e0c3d4223dfedf2ba6eb0043d
SIZE = 17_131_740_704
SHA256 = "fa440f1d8db19c5491043fb1da62724f89e71c013e25bee4cf3ea3c965036335"
MIB = 1024**2
TOOL = {
    "type": "function",
    "function": {
        "name": "read_note",
        "description": "讀取指定的測試筆記",
        "parameters": {
            "type": "object",
            "properties": {"id": {"type": "string"}},
            "required": ["id"],
            "additionalProperties": False,
        },
    },
}


def verify(model: Path) -> None:
    with model.open("rb") as f:
        size = os.fstat(f.fileno()).st_size
        if size != SIZE:
            raise ValueError(f"incomplete or wrong model: {size}/{SIZE} bytes")
        if hashlib.file_digest(f, "sha256").hexdigest() != SHA256:
            raise ValueError("model SHA-256 mismatch")


def completion(client: httpx.Client, alias: str, prompt: str, *, tool: bool) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "model": alias,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": 96,
        "temperature": 0,
        "chat_template_kwargs": {"enable_thinking": False},
        "stream": False,
    }
    if tool:
        payload["tools"] = [TOOL]
    start = time.monotonic()
    response = client.post("/v1/chat/completions", json=payload)
    response.raise_for_status()
    body = response.json()
    (choice,) = body["choices"]
    message = choice["message"]
    calls = message.get("tool_calls") or []
    if tool:
        call = calls[0] if isinstance(calls, list) and len(calls) == 1 else {}
        valid = (
            choice["finish_reason"] == "tool_calls"
            and call.get("type") == "function"
            and isinstance(call.get("id"), str)
            and bool(call["id"].strip())
            and call["function"]["name"] == "read_note"
            and json.loads(call["function"]["arguments"]) == {"id": "T-17"}
        )
    else:
        valid = (
            choice["finish_reason"] == "stop"
            and not calls
            and message["content"].strip() == "測試電腦與軟體"
        )
    return {
        "pass": valid,
        "total_ms": round((time.monotonic() - start) * 1000),
        "completion_tokens": body.get("usage", {}).get("completion_tokens"),
    }


def probe(client: httpx.Client, alias: str) -> dict[str, Any]:
    # Verify we reached our own server before submitting even a synthetic prompt.
    models = client.get("/v1/models").raise_for_status().json()["data"]
    if [m["id"] for m in models] != [alias]:
        raise ValueError("unexpected model endpoint")
    return {
        "traditional_chinese": completion(
            client,
            alias,
            "逐字轉為繁體字。不要加標點或解釋。\n测试电脑与软体",
            tool=False,
        ),
        "tool_selection": completion(
            client, alias, "請用工具讀取編號 T-17 的測試筆記。只呼叫一次。", tool=True
        ),
    }


def proc_value(path: Path, key: str) -> int:
    for line in path.read_text().splitlines():
        if line.startswith(key + ":"):
            return int(line.split()[1])
    raise ValueError(f"missing Linux process metric: {key}")


def benchmark(server: Path, model: Path) -> dict[str, Any]:
    with socket.socket() as reserved:
        reserved.bind(("127.0.0.1", 0))
        port = reserved.getsockname()[1]
    alias = f"pups-{uuid4().hex}"
    key = uuid4().hex
    args = [
        str(server),
        "-m",
        str(model),
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        "--alias",
        alias,
        "--api-key",
        key,
        "-ngl",
        "0",
        "-t",
        "4",
        "-np",
        "1",
        "-c",
        "2048",
        "-b",
        "128",
        "-ub",
        "64",
        "--load-mode",
        "mmap",
        "--lazy-mode",
        "on",
        "-ot",
        "per_layer_token_embd=CPU",
        "--no-warmup",
        "--jinja",
    ]
    start = time.monotonic()
    with (
        tempfile.TemporaryDirectory() as home,
        httpx.Client(
            base_url=f"http://127.0.0.1:{port}",
            headers={"Authorization": f"Bearer {key}"},
            trust_env=False,
            timeout=120,
            follow_redirects=False,
        ) as client,
        subprocess.Popen(
            args,
            cwd=home,
            env={"HOME": home, "PATH": os.defpath, "CUDA_VISIBLE_DEVICES": ""},
            stdin=subprocess.DEVNULL,
            stdout=sys.stderr,
        ) as child,
    ):
        try:
            proc = Path(f"/proc/{child.pid}")
            while True:
                if child.poll() is not None:
                    raise RuntimeError(f"server exited with {child.returncode}")
                if time.monotonic() - start > 120:
                    raise TimeoutError("server startup timed out")
                try:
                    if client.get("/health", timeout=1).status_code == 200:
                        break
                except httpx.TransportError:
                    pass
                time.sleep(0.25)
            ready_ms = round((time.monotonic() - start) * 1000)
            before = proc_value(proc / "io", "read_bytes")
            cases = probe(client, alias)
            # Linux accounts physical reads, not page-cache hits. Include both requests.
            read_bytes = proc_value(proc / "io", "read_bytes") - before
            peak_kib = proc_value(proc / "status", "VmHWM")
            return {
                "ready_ms": ready_ms,
                "cases": cases,
                "server_peak_rss_mib": round(peak_kib / 1024, 2),
                "requests_disk_read_mib": round(read_bytes / MIB, 2),
                "pass": all(case["pass"] for case in cases.values()),
            }
        finally:
            child.terminate()
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("model", type=Path)
    parser.add_argument("--server", type=Path, help="opt in to actual CPU inference")
    args = parser.parse_args()
    report: dict[str, Any] = {"verified": False, "inference": "not_run"}
    try:
        model = args.model.resolve(strict=True)
        verify(model)
        report.update(verified=True, sha256=SHA256)
        if args.server:
            report["inference"] = "failed"
            report["inference"] = benchmark(args.server.resolve(strict=True), model)
    except (
        OSError,
        ValueError,
        RuntimeError,
        httpx.HTTPError,
        KeyError,
        TypeError,
        AttributeError,
    ) as exc:
        report["error"] = str(exc)
        print(json.dumps(report))
        return 1
    print(json.dumps(report))
    return int(bool(args.server) and not report["inference"]["pass"])


if __name__ == "__main__":
    sys.exit(main())
