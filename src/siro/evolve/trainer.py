# ruff: noqa: RUF001
"""Nightly weight learning (stage E8b): QLoRA-train gemma-4-E2B-it for the hands decider.

Runs inside the nightly evolve window, after exam + genome evolve, only while the owner is away
and the GPU can be freed WITHOUT stopping SIRO (Ollama models are unloaded; they reload on the
next call). The candidate model is adopted only if the exam score really improves; otherwise the
genome is restored from the pre-train snapshot and the candidate model is removed.

Env: SIRO_EVOLVE_TRAIN (default on), SIRO_TRAIN_MIN_EXAMPLES (200), SIRO_TRAIN_BASE_MODEL,
SIRO_TRAIN_MINUTES (60), SIRO_TRAIN_MIN_VRAM_MB (2500), SIRO_TRAIN_MIN_RAM_MB (8000).
A one-time ``SIRO_DATA_DIR/train/smoke-once`` file forces one run on synthetic exam data.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx

from siro.evolve import dataset, evolver, genome, traces
from siro.self_versions.store import SelfVersions

FLAG = "SIRO_EVOLVE_TRAIN"
MIN_EXAMPLES_ENV = "SIRO_TRAIN_MIN_EXAMPLES"
BASE_ENV = "SIRO_TRAIN_BASE_MODEL"
MINUTES_ENV = "SIRO_TRAIN_MINUTES"
MIN_VRAM_ENV = "SIRO_TRAIN_MIN_VRAM_MB"
MIN_RAM_ENV = "SIRO_TRAIN_MIN_RAM_MB"
SMOKE_FILE = "smoke-once"
DEFAULT_MIN_EXAMPLES = 200
DEFAULT_BASE = "google/gemma-4-E2B-it"
DEFAULT_MINUTES = 60
DEFAULT_MIN_VRAM_MB = 2500
DEFAULT_MIN_RAM_MB = 8000
PYTHON_VENV = "$HOME/.venvs/siro-lora"
LORA_WORK = "$HOME/lora-work"
log = logging.getLogger(__name__)

RunExam = Callable[[], Awaitable[dict[str, Any]]]
IdleCheck = Callable[[], Awaitable[bool]]


def train_enabled(env: Mapping[str, str] | None = None) -> bool:
    return (os.environ if env is None else env).get(FLAG, "1") != "0"


class TrainAbort(RuntimeError):
    """A clean stop: nothing was changed (or everything was put back)."""


@dataclass
class TrainResult:
    """What the training subprocess produced."""

    minutes: float = 0.0
    peak_vram_gib: float | None = None
    eval_before: float | None = None
    eval_after: float | None = None


@dataclass
class Backend:
    """Everything that touches the machine; tests replace these with fakes."""

    free_vram_mb: Callable[[], Awaitable[int | None]]
    free_ram_mb: Callable[[], Awaitable[int | None]]
    unload_gpu: Callable[[], Awaitable[None]]
    train: Callable[[Path, str, int], Awaitable[TrainResult]]  # data dir, tag, time limit s
    merge_and_create: Callable[[str, str], Awaitable[None]]  # tag, ollama model name
    remove_model: Callable[[str], Awaitable[None]]
    cleanup: Callable[[str], None] = field(default=lambda tag: None)


# ---- gating ----------------------------------------------------------------------------
def example_count(data: Path) -> int:
    seen: set[tuple[str, str]] = set()
    for row in dataset.collect(data):
        seen.add((str(row["system"]), str(row["user"])))
    return len(seen)


def smoke_path(data: Path) -> Path:
    return traces.train_dir(data) / SMOKE_FILE


def should_train(data: Path, env: Mapping[str, str] | None = None) -> tuple[bool, str, int]:
    """(go, reason, examples). ``smoke`` when the one-time flag file is what triggers it."""
    values = os.environ if env is None else env
    count = example_count(data)
    try:
        minimum = int(values.get(MIN_EXAMPLES_ENV, DEFAULT_MIN_EXAMPLES))
    except ValueError:
        minimum = DEFAULT_MIN_EXAMPLES
    if count >= minimum:
        return True, "data", count
    if smoke_path(data).is_file():
        return True, "smoke", count
    return False, f"資料不足 {count}/{minimum}", count


# ---- the run ---------------------------------------------------------------------------
def _int(values: Mapping[str, str], name: str, default: int) -> int:
    try:
        return int(values.get(name, default))
    except ValueError:
        return default


async def run(
    data: Path,
    backend: Backend,
    run_exam: RunExam,
    baseline: dict[str, Any],
    *,
    idle: IdleCheck | None = None,
    env: Mapping[str, str] | None = None,
    today: str | None = None,
    prepare_data: Callable[[Path], None] | None = None,
) -> dict[str, Any] | None:
    """One training attempt. None when gated off; otherwise the growth entry that was written."""
    values = os.environ if env is None else env
    go, reason, examples = should_train(data, values)
    if not go:
        return None
    day = today or datetime.now().date().isoformat()
    tag = day.replace("-", "")
    model_name = f"siro-hands:{tag}"
    base = values.get(BASE_ENV, DEFAULT_BASE)
    score_before = float(baseline["score"])
    started = time.monotonic()
    entry: dict[str, Any] = {
        "date": day,
        "kind": "train",
        "model": model_name,
        "base": base,
        "trigger": reason,
        "examples": examples,
        "score_before": score_before,
        "score_after": None,
        "adopted": False,
        "peak_vram": None,
    }
    versions: SelfVersions | None = None
    snapshot_version = ""
    created = False
    try:
        await _gate_machine(backend, idle, values)
        (prepare_data or default_prepare(reason == "smoke"))(data)
        result = await backend.train(
            traces.train_dir(data), tag, _int(values, MINUTES_ENV, DEFAULT_MINUTES) * 60
        )
        entry["peak_vram"] = result.peak_vram_gib
        entry["eval_loss"] = [result.eval_before, result.eval_after]
        await backend.merge_and_create(tag, model_name)
        created = True
        versions = SelfVersions(data)
        snapshot_version = versions.snapshot(f"before decider {model_name}").version
        entry["snapshot_before"] = snapshot_version
        current = genome.load(data)
        genome.save(
            data, current.model_copy(update={"decider_model": model_name}), f"decider {model_name}"
        )
        try:
            report = await run_exam()
        except BaseException:
            evolver.restore_genome(data, snapshot_version)
            raise
        entry["score_after"] = float(report["score"])
        if float(report["score"]) > score_before:
            entry["adopted"] = True
            entry["snapshot_after"] = versions.snapshot(f"decider adopted {model_name}").version
        else:
            evolver.restore_genome(data, snapshot_version)
            await backend.remove_model(model_name)
    except TrainAbort as error:
        entry["aborted"] = str(error)
    except Exception as error:
        log.warning("training failed", exc_info=True)
        entry["aborted"] = f"{type(error).__name__}: {error}"[:200]
    if created and not entry["adopted"]:
        await _safe(backend.remove_model(model_name))
    try:
        backend.cleanup(tag)
    except Exception:
        log.warning("training cleanup failed", exc_info=True)
    if reason == "smoke":
        smoke_path(data).unlink(missing_ok=True)  # one-time, whatever the outcome
    entry["minutes"] = round((time.monotonic() - started) / 60, 1)
    evolver._append_growth(data, entry)
    return entry


async def _safe(awaitable: Awaitable[Any]) -> None:
    try:
        await awaitable
    except Exception:
        log.warning("cleanup step failed", exc_info=True)


async def _gate_machine(backend: Backend, idle: IdleCheck | None, values: Mapping[str, str]) -> None:
    if idle is not None:
        try:
            away = await idle()
        except Exception:
            away = False
        if not away:
            raise TrainAbort("主人正在使用電腦")
    ram = await backend.free_ram_mb()
    if ram is None or ram < _int(values, MIN_RAM_ENV, DEFAULT_MIN_RAM_MB):
        raise TrainAbort(f"可用記憶體不足（{ram} MB）")
    await backend.unload_gpu()
    vram = await backend.free_vram_mb()
    if vram is None or vram < _int(values, MIN_VRAM_ENV, DEFAULT_MIN_VRAM_MB):
        raise TrainAbort(f"可用 VRAM 不足（{vram} MB）")


def default_prepare(smoke: bool) -> Callable[[Path], None]:
    """Real dataset; a smoke run tops it up with synthetic exam screens (never adopted blindly)."""

    def prepare(data: Path) -> None:
        dataset.build(data)
        if not smoke:
            return
        script = Path(__file__).resolve().parents[3] / "scripts" / "lora" / "synth_exam.py"
        out = traces.train_dir(data) / "work" / "synth"
        shutil.rmtree(out, ignore_errors=True)
        subprocess.run(  # noqa: S603
            [sys.executable, "-I", str(script), str(out), "12"], check=True, timeout=300
        )
        for name in (dataset.TRAIN, dataset.EVAL):
            extra = (out / name).read_text(encoding="utf-8")
            with (traces.train_dir(data) / name).open("a", encoding="utf-8") as handle:
                handle.write(extra)
        shutil.rmtree(out, ignore_errors=True)

    return prepare


# ---- real backend ----------------------------------------------------------------------
def _sh(script: str, timeout: float | None = None) -> subprocess.CompletedProcess[str]:
    """SIRO's backend runs inside WSL, where the siro-lora venv and Ollama live."""
    return subprocess.run(  # noqa: S603
        ["bash", "-lc", script],  # noqa: S607
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )


def _ollama_base(values: Mapping[str, str]) -> str:
    host = (values.get("OLLAMA_HOST") or "127.0.0.1:11434").strip()
    return host.rstrip("/") if host.startswith(("http://", "https://")) else f"http://{host}"


def system_backend(data: Path, values: Mapping[str, str] | None = None) -> Backend:
    env = os.environ if values is None else values
    base = _ollama_base(env)
    base_model = env.get(BASE_ENV, DEFAULT_BASE)
    work = traces.train_dir(data) / "work"
    repo_scripts = Path(__file__).resolve().parents[3] / "scripts" / "lora"
    quant = env.get("SIRO_TRAIN_QUANT", "q4_K_M")

    async def free_vram_mb() -> int | None:
        try:
            out = await asyncio.to_thread(
                subprocess.run,
                ["nvidia-smi", "--query-gpu=memory.free", "--format=csv,noheader,nounits"],  # noqa: S607
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
            return int(out.stdout.strip().splitlines()[0])
        except (OSError, ValueError, IndexError, subprocess.SubprocessError):
            return None

    async def free_ram_mb() -> int | None:
        try:
            out = await asyncio.to_thread(_sh, "free -m | awk '/^Mem:/{print $7}'", 30)
            return int(out.stdout.strip())
        except (OSError, ValueError, subprocess.SubprocessError):
            return None

    async def unload_gpu() -> None:
        async with httpx.AsyncClient(trust_env=False, timeout=30) as client:
            try:
                loaded = (await client.get(f"{base}/api/ps")).json().get("models", [])
            except (httpx.HTTPError, ValueError):
                return
            for item in loaded:
                name = item.get("name") or item.get("model")
                if name:
                    await client.post(f"{base}/api/generate", json={"model": name, "keep_alive": 0})
        await asyncio.sleep(3)

    async def train(train_data: Path, tag: str, limit: int) -> TrainResult:
        out = work / tag
        shutil.rmtree(out, ignore_errors=True)
        out.mkdir(parents=True, exist_ok=True)
        model_dir = f"{LORA_WORK}/{Path(base_model).name}"
        script = (
            f"source {PYTHON_VENV}/bin/activate && "
            f"python '{repo_scripts}/train_qlora.py' {model_dir} "
            f"'{train_data}' '{out / 'adapter'}' --gpu-gib 5"
        )
        started = time.monotonic()
        proc = await asyncio.create_subprocess_exec(
            "bash", "-lc", script,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        )  # fmt: skip
        try:
            output, _ = await asyncio.wait_for(proc.communicate(), timeout=limit)
        except TimeoutError as error:
            proc.kill()
            await asyncio.to_thread(_sh, "pkill -f train_qlora.py", 30)
            raise TrainAbort("訓練超過時間上限") from error
        text = output.decode("utf-8", errors="replace")
        if proc.returncode != 0:
            raise RuntimeError("train_qlora failed: " + text[-300:])
        stats = _last_json(text)
        return TrainResult(
            minutes=round((time.monotonic() - started) / 60, 1),
            peak_vram_gib=stats.get("peak_vram_gib"),
            eval_before=stats.get("eval_before"),
            eval_after=stats.get("eval_after"),
        )

    async def merge_and_create(tag: str, name: str) -> None:
        out = work / tag
        script = (
            f"source {PYTHON_VENV}/bin/activate && python '{repo_scripts}/merge_lora.py' "
            f"{LORA_WORK}/{Path(base_model).name} '{out / 'adapter'}' "
            f"'{out / 'merged'}'"
        )
        done = await asyncio.to_thread(_sh, script, 1800)
        if done.returncode != 0:
            raise RuntimeError("merge failed: " + (done.stdout + done.stderr)[-300:])
        (out / "Modelfile").write_text(f"FROM {out / 'merged'}\n", encoding="utf-8")
        create = await asyncio.create_subprocess_exec(
            "ollama", "create", name, "--quantize", quant, "-f", str(out / "Modelfile"),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        )  # fmt: skip
        output, _ = await asyncio.wait_for(create.communicate(), timeout=3600)
        if create.returncode != 0:
            raise RuntimeError("ollama create failed: " + output.decode(errors="replace")[-300:])

    async def remove_model(name: str) -> None:
        proc = await asyncio.create_subprocess_exec(
            "ollama", "rm", name,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )  # fmt: skip
        await proc.wait()

    def cleanup(tag: str) -> None:
        shutil.rmtree(work / tag, ignore_errors=True)

    return Backend(free_vram_mb, free_ram_mb, unload_gpu, train, merge_and_create, remove_model, cleanup)


def _last_json(text: str) -> dict[str, Any]:
    for line in reversed(text.splitlines()):
        if re.match(r"^\{.*\}$", line.strip()):
            try:
                value = json.loads(line)
            except ValueError:
                continue
            if isinstance(value, dict):
                return value
    return {}


if __name__ == "__main__":  # manual: python -m siro.evolve.trainer prints the gate decision
    from siro.self_versions.store import data_dir

    print(should_train(data_dir()), file=sys.stderr)
