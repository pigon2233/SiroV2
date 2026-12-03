# ruff: noqa: RUF001
import asyncio
import json
from pathlib import Path
from typing import Any

from siro.evolve import evolver, genome, trainer, traces


def _backend(calls: list[str], *, vram: int | None = 6000, ram: int | None = 20000) -> trainer.Backend:
    async def free_vram() -> int | None:
        return vram

    async def free_ram() -> int | None:
        return ram

    async def unload() -> None:
        calls.append("unload")

    async def train(data: Path, tag: str, limit: int) -> trainer.TrainResult:
        calls.append(f"train:{limit}")
        return trainer.TrainResult(minutes=1.0, peak_vram_gib=4.5, eval_before=2.0, eval_after=1.0)

    async def create(tag: str, name: str) -> None:
        calls.append(f"create:{name}")

    async def remove(name: str) -> None:
        calls.append(f"rm:{name}")

    return trainer.Backend(free_vram, free_ram, unload, train, create, remove)


def _rows(data: Path, count: int) -> None:
    folder = traces.train_dir(data)
    folder.mkdir(parents=True, exist_ok=True)
    action = json.dumps({"action": "wait", "reason": "x"})
    with (folder / traces.TEACHER).open("w", encoding="utf-8") as handle:
        for index in range(count):
            row = {"system": "s", "user": f"u{index}", "assistant": action, "run_id": f"r{index}"}
            handle.write(json.dumps(row) + "\n")


def _run(
    data: Path, backend: trainer.Backend, score_after: float, **kwargs: Any
) -> dict[str, Any] | None:
    async def exam() -> dict[str, Any]:
        return {"score": score_after, "tasks": []}

    return asyncio.run(
        trainer.run(
            data,
            backend,
            exam,
            {"score": 0.333},
            prepare_data=lambda d: None,
            today="2026-11-21",
            **kwargs,
        )
    )


def test_gating_needs_examples_or_smoke_file(tmp_path: Path) -> None:
    _rows(tmp_path, 3)
    assert trainer.should_train(tmp_path, {})[0] is False
    assert trainer.should_train(tmp_path, {"SIRO_TRAIN_MIN_EXAMPLES": "3"})[:2] == (True, "data")
    trainer.smoke_path(tmp_path).write_text("")
    assert trainer.should_train(tmp_path, {})[:2] == (True, "smoke")
    assert not trainer.train_enabled({"SIRO_EVOLVE_TRAIN": "0"})


def test_not_gated_means_nothing_happens(tmp_path: Path) -> None:
    calls: list[str] = []
    assert _run(tmp_path, _backend(calls), 1.0) is None
    assert calls == []
    assert evolver.read_growth(tmp_path) == []


def test_adopts_only_when_score_improves(tmp_path: Path) -> None:
    trainer.smoke_path(tmp_path).parent.mkdir(parents=True)
    trainer.smoke_path(tmp_path).write_text("")
    calls: list[str] = []
    entry = _run(tmp_path, _backend(calls), 0.667)
    assert entry is not None and entry["adopted"] is True
    assert genome.load(tmp_path).decider_model == "siro-hands:20261121"
    assert "rm:siro-hands:20261121" not in calls
    assert not trainer.smoke_path(tmp_path).exists()  # one-time
    row = evolver.read_growth(tmp_path)[-1]
    assert row["kind"] == "train" and row["score_before"] == 0.333 and row["score_after"] == 0.667
    assert row["peak_vram"] == 4.5


def test_equal_or_worse_reverts_genome_and_removes_model(tmp_path: Path) -> None:
    trainer.smoke_path(tmp_path).parent.mkdir(parents=True)
    trainer.smoke_path(tmp_path).write_text("")
    calls: list[str] = []
    entry = _run(tmp_path, _backend(calls), 0.333)
    assert entry is not None and entry["adopted"] is False
    assert genome.load(tmp_path).decider_model is None
    assert calls.count("rm:siro-hands:20261121") >= 1


def test_aborts_cleanly_when_gpu_ram_or_owner_blocks(tmp_path: Path) -> None:
    trainer.smoke_path(tmp_path).parent.mkdir(parents=True)
    trainer.smoke_path(tmp_path).write_text("")
    for backend_kwargs, idle in (({"vram": 1000}, None), ({"ram": 1000}, None), ({}, "busy")):
        calls: list[str] = []

        async def busy() -> bool:
            return False

        kwargs: dict[str, Any] = {"idle": busy} if idle else {}
        entry = _run(tmp_path, _backend(calls, **backend_kwargs), 1.0, **kwargs)
        assert entry is not None and entry["adopted"] is False and entry["aborted"]
        assert not any(c.startswith(("train", "create")) for c in calls)
        assert genome.load(tmp_path).decider_model is None
        trainer.smoke_path(tmp_path).write_text("")


def test_failed_exam_restores_genome(tmp_path: Path) -> None:
    trainer.smoke_path(tmp_path).parent.mkdir(parents=True)
    trainer.smoke_path(tmp_path).write_text("")
    calls: list[str] = []

    async def boom() -> dict[str, Any]:
        raise RuntimeError("exam crashed")

    entry = asyncio.run(
        trainer.run(
            tmp_path, _backend(calls), boom, {"score": 0.0}, prepare_data=lambda d: None
        )
    )
    assert entry is not None and "exam crashed" in entry["aborted"]
    assert genome.load(tmp_path).decider_model is None


def test_genome_decider_model_roundtrip(tmp_path: Path) -> None:
    assert genome.resolve_model(tmp_path, "base") == "base"
    genome.save(tmp_path, genome.Genome(decider_model="siro-hands:1"))
    assert genome.resolve_model(tmp_path, "base") == "siro-hands:1"
    candidate, _ = genome.apply(genome.load(tmp_path), [{"op": "add_rule", "text": "先看畫面"}])
    assert candidate.decider_model == "siro-hands:1"
