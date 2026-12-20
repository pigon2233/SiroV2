"""Linux CPU microbenchmark for the pinned Pack of Pups PTQ1_S file, not an LLM.

Run with python -m scripts.benchmark_pups_experts MODEL. Each layer's real router
receives synthetic inputs, not hidden states propagated through the transformer.
No downloads, model server, global cache flush, GPU or tool execution.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import mmap
import os
import struct
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import BinaryIO

import numpy as np
from numpy.typing import NDArray

from scripts.probe_qwen4_pups import MIB, SHA256, SIZE, proc_value, verify

# Offsets are deliberately specific to the SHA-256 checked in main(). Do not
# interpret other GGUFs using the private PTQ1_S type id or these offsets.
DIRECTORY = 10_979_100
DATA = 11_035_680
SIGNS = 10_952_476
MATRIX = 2048 * 512 // 128 * 36
PROJECTIONS = ("gate", "up", "down")
FloatArray = NDArray[np.float32]
Index = dict[str, int]


def layout(file: BinaryIO) -> Index:
    file.seek(DIRECTORY)
    index = {}
    for _ in range(882):
        (length,) = struct.unpack("<Q", file.read(8))
        name = file.read(length).decode()
        (rank,) = struct.unpack("<I", file.read(4))
        shape = struct.unpack(f"<{rank}Q", file.read(8 * rank))
        kind, offset = struct.unpack("<IQ", file.read(12))
        if name.endswith(".ffn_gate_inp.weight"):
            if kind != 0 or shape != (2048, 256):
                raise ValueError("unexpected router layout")
        elif name.endswith("_exps.weight"):
            expected = (512, 2048, 256) if "down_exps" in name else (2048, 512, 256)
            if kind != 146 or shape != expected:
                raise ValueError("unexpected PTQ1_S layout")
        else:
            continue
        index[name] = DATA + offset
    if len(index) != 160:
        raise ValueError("incomplete expert index")
    return index


def rotate(x: FloatArray, signs: FloatArray) -> FloatArray:
    """Loyal explicit-post: apply normalized 512-wide Hadamard, then signs."""
    y = x.copy()
    for bit in range(9):
        pairs = y.reshape(-1, 2, 1 << bit)
        left, right = pairs[:, 0].copy(), pairs[:, 1]
        pairs[:, 0] = left + right
        right[:] = left - right
    return y * signs / np.float32(512**0.5)


# Loyal pack.json v2: each quartet has a two-bit level and a nonzero count.
LEVELS = np.array([-0.4787151814, -0.1083579659, 0.3102559745, 0.8389428258], dtype="f4")
STEPS = 1 + LEVELS[:, None] / np.sqrt(np.array([1, 1, 2, 3, 4], dtype="f4"))
# PTQ1_S uses transposed base-3 digits in groups of 16, 8 and 2 bytes.
DIGITS = np.array(
    [[((byte * 3**n) % 256) * 3 // 256 - 1 for n in range(5)] for byte in range(256)],
    dtype=np.int8,
)


def unpack(data: bytes) -> FloatArray:
    blocks = np.frombuffer(data, dtype=np.uint8).reshape(-1, 36)
    trits = np.empty((len(blocks), 128), dtype=np.int8)
    for start, width, count in ((0, 16, 5), (16, 8, 5), (24, 2, 4)):
        digits = DIGITS[blocks[:, start : start + width], :count]
        trits[:, start * 5 : start * 5 + width * count] = digits.transpose(0, 2, 1).reshape(
            len(blocks), -1
        )
    scales = blocks[:, 26:28].view("<f2").astype("f4")
    codes = ((blocks[:, 28:, None] >> np.arange(0, 8, 2, dtype=np.uint8)) & 3).reshape(-1, 32)
    groups = trits.reshape(-1, 32, 4)
    gains = scales * STEPS[codes, np.count_nonzero(groups, axis=2)]
    return np.asarray((groups * gains[:, :, None]).ravel(), dtype=np.float32)


def routed_branch(
    x: FloatArray,
    weights: FloatArray,
    matrices: list[bytes],
    signs: FloatArray,
    pool: ThreadPoolExecutor | None = None,
) -> FloatArray:
    """Evaluate only the routed SwiGLU sum, not the shared expert or attention."""
    rotated = rotate(x, signs[512:])

    def evaluate(i: int) -> FloatArray:
        # Read order: all selected gate matrices, then all up, then all down.
        gate = np.einsum("ij,j->i", unpack(matrices[i]).reshape(512, 2048), rotated)
        up = np.einsum("ij,j->i", unpack(matrices[i + 8]).reshape(512, 2048), rotated)
        hidden = rotate(up * gate * np.exp(-np.logaddexp(0, -gate)), signs[:512])
        down = unpack(matrices[i + 16]).reshape(2048, 512)
        return np.asarray(np.einsum("ij,j->i", down, hidden), dtype=np.float32)

    outputs = map(evaluate, range(8)) if pool is None else pool.map(evaluate, range(8))
    result = np.zeros(2048, dtype="f4")
    for weight, output in zip(weights, outputs, strict=True):
        result += weight * output
    if not np.isfinite(result).all() or not result.any():
        raise ValueError("invalid routed output")
    return result


def read_matrix(fd: int, offset: int) -> bytes:
    """Read the enclosing aligned range; the GGUF data is not page-aligned."""
    skip = offset % mmap.PAGESIZE
    length = (skip + MATRIX + mmap.PAGESIZE - 1) // mmap.PAGESIZE * mmap.PAGESIZE
    with mmap.mmap(-1, length) as buffer:
        if os.preadv(fd, [buffer], offset - skip) != length:
            raise OSError("short expert read")
        return buffer[skip : skip + MATRIX]


def load(
    fd: int, offsets: list[int], previous: dict[int, bytes], pool: ThreadPoolExecutor | None
) -> dict[int, bytes]:
    missing = [pos for pos in offsets if pos not in previous]
    if pool is None:
        fetched = {pos: read_matrix(fd, pos) for pos in missing}
    else:
        jobs = {pos: pool.submit(read_matrix, fd, pos) for pos in missing}
        fetched = {pos: job.result() for pos, job in jobs.items()}
    return {pos: previous[pos] if pos in previous else fetched[pos] for pos in offsets}


def routes(
    file: BinaryIO, index: Index, inputs: FloatArray
) -> tuple[list[list[list[int]]], FloatArray]:
    schedule: list[list[list[int]]] = [[] for _ in inputs]
    first = np.empty(8, dtype="f4")
    for layer in range(40):
        file.seek(index[f"blk.{layer}.ffn_gate_inp.weight"])
        router = np.fromfile(file, dtype="<f4", count=256 * 2048).reshape(256, 2048)
        logits = np.einsum("ij,kj->ki", router, inputs)
        for step, scores in enumerate(logits):
            chosen = np.argsort(-scores)[:8]
            if layer == 0 and step == 0:
                probs = np.exp(scores[chosen] - scores[chosen[0]])
                first[:] = probs / probs.sum()
            schedule[step].append(
                [
                    index[f"blk.{layer}.ffn_{part}_exps.weight"] + int(expert) * MATRIX
                    for part in PROJECTIONS
                    for expert in chosen
                ]
            )
    return schedule, first


def replay(
    fd: int, schedule: list[list[list[int]]], pool: ThreadPoolExecutor | None, cache: bool
) -> tuple[str, list[dict[str, float]]]:
    previous: list[dict[int, bytes]] = [{} for _ in schedule[0]]
    digest = hashlib.sha256()
    samples: list[dict[str, float]] = []
    io = Path("/proc/self/io")
    for step in schedule:
        hits = 0
        elapsed = 0.0
        before = proc_value(io, "read_bytes")
        for layer, offsets in enumerate(step):
            hits += sum(pos in previous[layer] for pos in offsets)
            start = time.perf_counter()
            matrices = load(fd, offsets, previous[layer], pool)
            elapsed += time.perf_counter() - start
            for data in matrices.values():
                digest.update(data)
            if cache:
                previous[layer] = matrices  # cap at one selection per layer, not an unbounded LRU
        samples.append(
            {
                "load_ms": round(1000 * elapsed, 2),
                "disk_mib": round((proc_value(io, "read_bytes") - before) / MIB, 2),
                "matrix_hits": hits,
            }
        )
    return digest.hexdigest(), samples


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("model", type=Path)
    args = parser.parse_args()
    rng = np.random.default_rng(35)
    inputs = rng.standard_normal((3, 2048), dtype=np.float32)
    inputs[1] = 0.8 * inputs[0] + 0.6 * inputs[1]
    inputs[2] = inputs[1]  # explicit upper bound on cache hits, not a real conversation
    with args.model.open("rb") as file:
        pinned = Path(f"/proc/self/fd/{file.fileno()}")
        verify(pinned)
        index = layout(file)
        file.seek(SIGNS)
        signs = np.fromfile(file, dtype="<i4", count=2560).astype("f4")
        schedule, weights = routes(file, index, inputs)
        fd = os.open(pinned, os.O_RDONLY | os.O_DIRECT)
        try:
            reference, serial = replay(fd, schedule, None, False)
            with ThreadPoolExecutor(max_workers=4) as pool:
                parallel_hash, parallel = replay(fd, schedule, pool, False)
                cached_hash, cached = replay(fd, schedule, pool, True)
            if reference != parallel_hash or reference != cached_hash:
                raise ValueError("serial, parallel and cached expert data differ")
            matrices = list(load(fd, schedule[0][0], {}, None).values())
        finally:
            os.close(fd)
    start = time.perf_counter()
    output = routed_branch(inputs[0], weights, matrices, signs)
    serial_ms = (time.perf_counter() - start) * 1000
    start = time.perf_counter()
    with ThreadPoolExecutor(max_workers=4) as pool:
        threaded = routed_branch(inputs[0], weights, matrices, signs, pool)
    parallel_ms = (time.perf_counter() - start) * 1000
    np.testing.assert_array_equal(output, threaded)
    print(
        json.dumps(
            {
                "sha256": SHA256,
                "file_bytes": SIZE,
                "inference": "not_run",
                "synthetic_inputs": ["initial", "correlated_0.8", "identical_repeat"],
                "serial": serial,
                "parallel_4": parallel,
                "parallel_4_cached": cached,
                "expert_payload_sha256": reference,
                "layer0_routed_norm": float(np.linalg.norm(output)),
                "layer0_serial_ms": round(serial_ms, 2),
                "layer0_parallel_4_ms": round(parallel_ms, 2),
                "process_peak_rss_mib": proc_value(Path("/proc/self/status"), "VmHWM") / 1024,
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
