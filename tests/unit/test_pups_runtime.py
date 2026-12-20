"""Synthetic CPU regression tests; no network, model files or real tool calls."""

import platform
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import cast

import numpy as np
import pytest

from scripts.benchmark_pups_experts import unpack
from siro.adapters.models.pups_runtime import (
    EOS,
    MATRIX,
    FloatArray,
    Kernel,
    Session,
    Weights,
    ngrams,
    ptq_rows,
    q8_rows,
    qsa_mask,
    rms,
    rotary,
    rotate,
    sigmoid,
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
    # Exercise the 192-token kernel boundary and its final single-token batch.
    large = rng.standard_normal((193, width), dtype="f4")
    result = cpu.mm(raw, kind, 13, large)
    expected = large.astype("f8") @ ref.astype("f8").T
    # Scale float32 accumulation error by the input products.
    magnitude = np.abs(large.astype("f8")) @ np.abs(ref.astype("f8")).T
    assert np.all(np.abs(result - expected) <= 1e-6 * magnitude + 1e-7)
    np.testing.assert_array_equal(result[::32], cpu.mm(raw, kind, 13, large[::32]))


@pytest.mark.parametrize("width", [512, 2048])
def test_batched_hadamard_matches_reference(cpu: Kernel, width: int) -> None:
    rng = np.random.default_rng(22)
    signs = rng.choice([-1, 1], width).astype("f4")
    x = rng.standard_normal((39, width), dtype="f4")[::2]
    original = x.copy()
    np.testing.assert_array_equal(cpu.rotate(x, signs), rotate(x, signs))
    np.testing.assert_array_equal(x, original)
    with pytest.raises(ValueError):
        cpu.rotate(x, signs[:-1])


def test_delta_matches_numpy_across_chunk_and_head_boundaries(cpu: Kernel) -> None:
    rng = np.random.default_rng(12)
    q, k = rng.standard_normal((2, 37, 16, 128), dtype="f4") / np.float32(16)
    v = rng.standard_normal((37, 32, 128), dtype="f4")
    decay, beta = rng.random((2, 37, 32), dtype="f4")
    state = rng.standard_normal((32, 128, 128), dtype="f4")
    initial = state.copy()
    expected = np.empty_like(v)
    for j in range(len(q)):
        state *= decay[j, :, None, None]
        keys = np.tile(k[j], (2, 1))
        delta = (v[j] - np.einsum("ij,ijk->ik", keys, state)) * beta[j, :, None]
        state += keys[:, :, None] * delta[:, None, :]
        expected[j] = np.einsum("ij,ijk->ik", np.tile(q[j], (2, 1)), state)
    calls = []
    result = cpu.delta(q, k, v, decay, beta, initial, lambda: calls.append(1))
    assert len(calls) >= 2
    np.testing.assert_array_equal(result, expected)
    np.testing.assert_array_equal(initial, state)
    with pytest.raises(ValueError):
        cpu.delta(q, k, v, decay, beta, initial[:, :, ::2], lambda: None)


def test_prefix_restores_only_initialized_rows_without_aliasing() -> None:
    with ThreadPoolExecutor(1) as workers:
        session = Session(cast(Weights, object()), workers, lambda: None)
        session.tokens = [9, 8]
        session.conv["x"] = np.ones((1, 3), dtype="f4")
        session.states["x"] = np.ones((2, 2), dtype="f4")
        session.kv["a"] = (np.ones((4, 2, 256), "f4"), np.ones((4, 2, 256), "f4"))
        session.index["a"] = np.ones((4, 128), "f4")
        saved = session.snapshot()
        assert len(saved.kv["a"][0]) == len(saved.index["a"]) == 2
        for _ in range(2):
            session.tokens.append(1)
            session.conv["x"].fill(0)
            session.states["x"].fill(0)
            session.kv["a"][0].fill(0)
            session.index["a"].fill(0)
            session.restore(saved)
            assert session.tokens == [9, 8]
            assert session.conv["x"].all() and session.states["x"].all()
            assert session.kv["a"][0][:2].all() and session.index["a"][:2].all()


def test_cpu_fails_closed_before_short_read(cpu: Kernel) -> None:
    x = np.ones((1, 512), dtype="f4")
    with pytest.raises(ValueError, match="dimensions"):
        cpu.mm(np.zeros(143, dtype=np.uint8), 146, 1, x)
    with pytest.raises(ValueError, match="dimensions"):
        cpu.mm(np.zeros(144, dtype=np.uint8), 143, 1, x)


@pytest.mark.parametrize("width", [512, 2048])
def test_grouped_experts_match_separate_projections(cpu: Kernel, width: int) -> None:
    rng = np.random.default_rng(823)
    counts = [1, 3, 4, 8, 17, 193]
    matrices = rng.integers(0, 256, (len(counts), MATRIX), dtype="u1")
    matrices.reshape(-1, 36)[:, 26:28] = [0, 32]
    x = rng.standard_normal((sum(counts), width), dtype="f4")
    assert cpu._expert_mm is not None
    actual = cpu.expert_mm(list(matrices), counts, x)
    parts = np.split(x, np.cumsum(counts)[:-1])
    expected = np.concatenate(
        [cpu.mm(w, 146, 2048 * 512 // width, part) for w, part in zip(matrices, parts, strict=True)]
    )
    np.testing.assert_array_equal(actual, expected)
    with pytest.raises(ValueError):
        cpu.expert_mm([matrices[0, :-1]], [1], x[:1])
    with pytest.raises(ValueError):
        cpu.expert_mm([matrices[0]], [2], x[:1])
    with pytest.raises(ValueError):
        cpu.expert_mm([matrices[0]], [1], x[:1, :128])


def test_routed_batch_is_identical_to_legacy_including_accumulation(
    cpu: Kernel, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rng = np.random.default_rng(129)
    count = 36
    packed = rng.integers(0, 256, (count + 2, MATRIX), dtype="u1")
    packed.reshape(-1, 36)[:, 26:28] = [0, 32]
    path = tmp_path / "experts"
    path.write_bytes(packed.tobytes())
    weights = object.__new__(Weights)
    weights.kernel = cpu
    weights.signs = rng.choice([-1, 1], 2560).astype("f4")
    weights.tensors = {
        f"ffn_{name}_exps.weight": (i * MATRIX, 146, ())
        for i, name in enumerate(("gate", "up", "down"))
    }
    logits = rng.standard_normal((72, count), dtype="f4")
    x = rng.standard_normal((72, 2048), dtype="f4")
    monkeypatch.setattr(weights, "project", lambda name, a: logits if name == "ffn_gate_inp" else a)
    monkeypatch.setattr(weights, "vector", lambda name: np.zeros(2048, dtype="f4"))
    with path.open("rb") as source, ThreadPoolExecutor(3) as workers:
        weights.fd = source.fileno()
        session = Session(weights, workers, lambda: None)
        actual = session.experts("", x)
        calls = 0
        original = cpu.expert_mm

        def stop_after_gate(
            matrices: list[np.ndarray], counts: list[int], selected: FloatArray
        ) -> FloatArray:
            nonlocal calls
            calls += 1
            return original(matrices, counts, selected)

        def checkpoint() -> None:
            if calls:
                raise InterruptedError

        with monkeypatch.context() as patch:
            patch.setattr(cpu, "expert_mm", stop_after_gate)
            interrupted = Session(weights, workers, checkpoint)
            with pytest.raises(InterruptedError):
                interrupted.experts("", x)
            assert calls == 1
        monkeypatch.setattr(cpu, "_expert_mm", None)
        expected = session.experts("", x)
    np.testing.assert_array_equal(actual, expected)


def test_vector_sigmoid_stable_at_extreme_logits() -> None:
    x = np.linspace(-110, 110, 10001, dtype="f4")
    with np.errstate(over="raise"):
        actual = sigmoid(x)
    expected = np.exp(-np.logaddexp(0, -x.astype("f8")))
    np.testing.assert_allclose(actual, expected, atol=1e-37, rtol=2e-7)
    assert actual.dtype == np.float32


def test_parallel_ple_lookup_restores_duplicates_and_order(tmp_path: Path) -> None:
    params = [[11, 13, 17], [101 * i for i in range(16)], [101] * 16]
    data = np.random.default_rng(8).integers(0, 256, (1616, 28), dtype="u1")
    data[:, 26:] = [0, 56]
    path = tmp_path / "synthetic"
    path.write_bytes(data.tobytes())
    weights = object.__new__(Weights)
    weights.ple_params = params
    weights.tensors = {"per_layer_token_embd.weight": (0, 0, ())}
    ids = list(range(50)) * 16
    rows = data[ngrams(ids, *params)]
    with path.open("rb") as source, ThreadPoolExecutor(3) as workers:
        weights.fd = source.fileno()
        actual = weights.lookup(ids, workers, lambda: None)
    np.testing.assert_array_equal(actual, ptq_rows(rows.tobytes()).reshape(len(ids), 2048))


def test_causal_tiles_match_one_token_at_a_time() -> None:
    class Projections:
        def vector(self, name: str) -> FloatArray:
            return np.ones(256, dtype="f4")

        def project(self, name: str, x: FloatArray) -> FloatArray:
            if name.endswith("attn_q"):
                return np.tile(x, (1, 16))
            if name.endswith("k_proj"):
                return x[:, :128]
            return x

    rng = np.random.default_rng(32)
    x = rng.standard_normal((43, 512), dtype="f4")
    with ThreadPoolExecutor(1) as workers:

        def evaluate(batches: list[FloatArray]) -> FloatArray:
            session = Session(cast(Weights, Projections()), workers, lambda: None)
            results = []
            for batch in batches:
                results.append(session.attention("layer.", batch.copy()))
                session.tokens.extend([1] * len(batch))
            return np.concatenate(results)

        expected = evaluate(list(np.split(x, len(x))))
        actual = evaluate([x[:4], x[4:]])
    np.testing.assert_allclose(actual, expected, atol=2e-5, rtol=1e-5)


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
