"""Synthetic CPU regression tests; no network, model files or real tool calls."""

import platform
import shutil
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest

from scripts.benchmark_pups_experts import unpack
from siro.adapters.models.pups_runtime import (
    EOS,
    Kernel,
    ngrams,
    ptq_rows,
    q8_rows,
    qsa_mask,
    rms,
    rotary,
    softmax,
)


@pytest.fixture(scope="module")
def cpu(tmp_path_factory: pytest.TempPathFactory) -> Kernel:
    if sys.platform != "linux" or platform.machine() != "x86_64" or not shutil.which("g++"):
        pytest.skip("requires Linux x86-64 and g++")
    if not {"avx2", "fma", "f16c"} <= set(Path("/proc/cpuinfo").read_text().split()):
        pytest.skip("requires AVX2, FMA and F16C")
    so = tmp_path_factory.mktemp("pups") / "cpu.so"
    subprocess.run(
        [
            "g++",
            "-std=c++17",
            "-O3",
            "-ffast-math",
            "-mavx2",
            "-mf16c",
            "-mfma",
            "-fopenmp",
            "-fPIC",
            "-shared",
            "-Wall",
            "-Wextra",
            "-Werror",
            str(Path(__file__).parents[2] / "scripts/pups_cpu.cpp"),
            "-o",
            str(so),
        ],
        check=True,
        timeout=45,
    )
    return Kernel(so, 2)


@pytest.mark.parametrize("kind", [0, 8, 146])
@pytest.mark.parametrize("width", [512, 2048])
def test_cpu_prefill_and_single_match_reference(cpu: Kernel, kind: int, width: int) -> None:
    rng = np.random.default_rng(42)
    x = rng.standard_normal((7, width), dtype="f4")
    if kind == 0:
        ref = rng.standard_normal((13, width), dtype="f4")
        raw = ref.view(np.uint8)
    else:
        block, stride, scale = (128, 36, 26) if kind == 146 else (32, 34, 0)
        raw = rng.integers(0, 256, (13 * width // block, stride), dtype=np.uint8)
        raw[:, scale : scale + 2] = rng.uniform(0, 0.01, (len(raw), 1)).astype("<f2").view("u1")
        decode = unpack if kind == 146 else q8_rows
        ref = decode(raw.tobytes()).reshape(13, width)
    actual = cpu.mm(raw, kind, 13, x)
    np.testing.assert_allclose(actual, x @ ref.T, atol=1e-4, rtol=1e-5)
    np.testing.assert_array_equal(cpu.mm(raw, kind, 13, x[1:2]), actual[1:2])


def test_cpu_fails_closed_before_short_read(cpu: Kernel) -> None:
    x = np.ones((1, 512), dtype="f4")
    with pytest.raises(ValueError, match="dimensions"):
        cpu.mm(np.zeros(143, dtype=np.uint8), 146, 1, x)
    with pytest.raises(ValueError, match="dimensions"):
        cpu.mm(np.zeros(144, dtype=np.uint8), 143, 1, x)


def test_ple_hash_history_and_reset() -> None:
    factors = [11, 13, 17]
    offsets = [101 * i for i in range(16)]
    actual = ngrams([5, 9, 7, EOS, 7], factors, offsets, [101] * 16)
    assert actual[2, 0] == (7 * 11 ^ 9 * 13) % 101
    assert actual[2, 15] == 1515 + (7 * 11 ^ 9 * 13 ^ 5 * 17) % 101
    assert actual[4, 8] == 808 + (7 * 11 ^ EOS * 13 ^ EOS * 17) % 101


def test_ptq_lookup_has_no_step_adjustments() -> None:
    rows = np.random.default_rng(8).integers(0, 256, (9, 28), dtype=np.uint8)
    rows[:, 26:] = [0, 56]  # 0.5
    ref = unpack(np.pad(rows, ((0, 0), (0, 8))).tobytes())
    np.testing.assert_array_equal(ptq_rows(rows.tobytes()).ravel(), np.sign(ref) * 0.5)


def test_partial_rope_is_consistent_across_decode_boundary() -> None:
    x = np.random.default_rng(7).standard_normal((5, 2, 256), dtype="f4")
    full = x.copy()
    rotary(full, 0)
    np.testing.assert_array_equal(full[:, :, 64:], x[:, :, 64:])
    np.testing.assert_allclose(np.linalg.norm(full, axis=2), np.linalg.norm(x, axis=2), rtol=1e-6)
    rotary(x[:4], 0)
    rotary(x[4:], 4)
    np.testing.assert_array_equal(full, x)


def test_group_rms_and_stable_softmax() -> None:
    x = np.array([[1000, 1000], [-2, 2]], dtype="f4")
    np.testing.assert_allclose(rms(x, np.ones(2, dtype="f4")), [[1, 1], [-1, 1]], atol=1e-6)
    np.testing.assert_allclose(softmax(x).sum(axis=1), [1, 1], rtol=1e-6)


def test_qsa_only_ranks_complete_causal_groups_and_keeps_tail() -> None:
    # 514 groups; future groups score highest, old low-scoring groups are removed.
    scores = np.tile(np.arange(514, dtype="f4"), (10, 1))
    mask = qsa_mask(scores, start=2046, length=2056)
    for row, count in enumerate(range(2047, 2057)):
        evicted = max(count // 4 - 512, 0) * 4
        np.testing.assert_array_equal(np.flatnonzero(~mask[row]), np.arange(evicted, count))
    # The winning set must be content-driven rather than a sliding window.
    scores[-1, 0] = 1000
    mask = qsa_mask(scores, start=2046, length=2056)
    np.testing.assert_array_equal(np.flatnonzero(mask[-1]), np.arange(4, 12))
