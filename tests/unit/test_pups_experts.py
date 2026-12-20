"""Independent scalar checks and synthetic file reads. No model download."""

import hashlib
import io
import math
import mmap
import random
import struct
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
import pytest

from scripts import benchmark_pups_experts as bench


def scalar_block(data: bytes) -> list[float]:
    """Reference by element index; step constants from the repack's PTQ1_S table."""
    gains = (
        (0.5212848, 0.66149724, 0.7236136, 0.7606424),
        (0.89164203, 0.92337936, 0.9374395, 0.94582105),
        (1.310256, 1.2193841, 1.1791264, 1.155128),
        (1.8389428, 1.5932221, 1.4843639, 1.4194714),
    )
    scale = struct.unpack_from("<e", data, 26)[0]
    codes = int.from_bytes(data[28:], "little")
    result: list[float] = []
    for group in range(32):
        values = []
        for index in range(group * 4, group * 4 + 4):
            if index < 80:
                start, width, pos = 0, 16, index
            elif index < 120:
                start, width, pos = 16, 8, index - 80
            else:
                start, width, pos = 24, 2, index - 120
            digit, col = divmod(pos, width)
            byte = data[start + col]
            values.append((byte * 3 ** (digit + 1) // 256) % 3 - 1)
        count = sum(map(abs, values))
        factor = scale * gains[codes & 3][max(count, 1) - 1]
        result.extend(value * factor for value in values)
        codes >>= 2
    return result


def test_ptq1_s_against_scalar_reference() -> None:
    rng = random.Random(1)
    blocks = [
        rng.randbytes(26) + struct.pack("<e", scale) + rng.randbytes(8)
        for scale in (0.125, 0.25, 3.0, 0.0)
    ]
    expected = [value for block in blocks for value in scalar_block(block)]
    np.testing.assert_allclose(bench.unpack(b"".join(blocks)), expected, rtol=2e-6)


def test_rotation_uses_post_signs_and_independent_blocks() -> None:
    x = np.zeros(2048, dtype="f4")
    x[19], x[1024] = 1, -2
    signs = np.where(np.arange(2048) % 3 == 0, -1, 1).astype("f4")
    row = [(-1) ** (i & 19).bit_count() for i in range(512)]
    expected = np.array(row + [0] * 512 + [-2] * 512 + [0] * 512) / math.sqrt(512)
    np.testing.assert_allclose(bench.rotate(x, signs), expected * signs)


@pytest.mark.parametrize("name", ["ffn_gate_inp", "ffn_gate_exps", "ffn_down_exps"])
def test_reject_wrong_tensor_layout(name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bench, "DIRECTORY", 0)
    key = f"blk.0.{name}.weight".encode()
    record = struct.pack("<Q", len(key)) + key + struct.pack("<IQIQ", 1, 2048, 0, 0)
    with pytest.raises(ValueError, match="layout"):
        bench.layout(io.BytesIO(record))


def test_reject_wrong_file_before_parsing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    model = tmp_path / "wrong.gguf"
    model.write_bytes(b"GGUF")
    monkeypatch.setattr(sys, "argv", ["bench", str(model)])
    with pytest.raises(ValueError, match="wrong model"):
        bench.main()


def test_router_top_eight_and_expert_offsets(tmp_path: Path) -> None:
    # All layers share one synthetic router but have different expert regions.
    router = np.zeros((256, 2048), dtype="<f4")
    router[:, 0] = np.arange(256)
    path = tmp_path / "router"
    router.tofile(path)
    index = {}
    for layer in range(40):
        index[f"blk.{layer}.ffn_gate_inp.weight"] = 0
        for i, part in enumerate(("gate", "up", "down")):
            index[f"blk.{layer}.ffn_{part}_exps.weight"] = (3 * layer + i) * 256 * bench.MATRIX
    inputs = np.zeros((2, 2048), dtype="f4")
    inputs[:, 0] = [1, -1]
    with path.open("rb") as file:
        trace, weights = bench.routes(file, index, inputs)
    assert len(trace[0]) == len(trace[1]) == 40
    assert trace[0][0][:8] == [i * bench.MATRIX for i in range(255, 247, -1)]
    assert trace[1][39][16:] == [(119 * 256 + i) * bench.MATRIX for i in range(8)]
    expected = np.exp(-np.arange(8))
    np.testing.assert_allclose(weights, expected / expected.sum(), rtol=1e-6)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux preadv and procfs")
def test_replay_preserves_order_and_evicts_old_entries(tmp_path: Path) -> None:
    offsets = [1568 + i * bench.MATRIX for i in range(3)]
    a, b, c = offsets
    model = tmp_path / "matrices"
    payload = random.Random(2).randbytes(c + bench.MATRIX + mmap.PAGESIZE)
    model.write_bytes(payload)
    schedule = [[[a, b]], [[b, c]], [[a, b]], [[b, a]]]
    expected = hashlib.sha256()
    for step in schedule:
        for pos in step[0]:
            expected.update(payload[pos : pos + bench.MATRIX])
    with model.open("rb") as file, ThreadPoolExecutor(max_workers=2) as pool:
        for workers, cache in ((None, False), (pool, False), (pool, True)):
            digest, samples = bench.replay(file.fileno(), schedule, workers, cache)
            assert digest == expected.hexdigest()
            assert [s["matrix_hits"] for s in samples] == ([0, 1, 1, 2] if cache else [0] * 4)
        with pytest.raises(OSError, match="short expert read"):
            bench.read_matrix(file.fileno(), len(payload))


def test_routed_branch_respects_projection_order(monkeypatch: pytest.MonkeyPatch) -> None:
    # Each fake projection is a scaled identity on the first 512 channels.
    def projection(data: bytes) -> bench.FloatArray:
        return (np.eye(512, 2048, dtype="f4") * data[0]).ravel()

    monkeypatch.setattr(bench, "unpack", projection)
    monkeypatch.setattr(bench, "rotate", lambda x, signs: x)
    matrices = [bytes([i]) for i in range(1, 25)]
    weights = np.zeros(8, dtype="f4")
    weights[1] = 1
    x = np.ones(2048, dtype="f4")
    signs = np.ones(2560, dtype="f4")
    expected = np.zeros_like(x)
    # Expert 1 has gate=2, up=10, down=18. Down uses the flat 2048 x 512 view.
    expected[::4] = 2 * 10 * 18 / (1 + math.exp(-2))
    with ThreadPoolExecutor(max_workers=2) as pool:
        for workers in (None, pool):
            result = bench.routed_branch(x, weights, matrices, signs, workers)
            np.testing.assert_allclose(result, expected, rtol=1e-6)
