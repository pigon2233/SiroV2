"""Bounded CPU inference for one verified Loyal Pack of Pups GGUF.

No model downloads, cloud fallback, tool dispatch, or shared conversation state.
See docs/collaboration/ASTRA-PUPS-RUN.md for the local AVX2 build.
"""

from __future__ import annotations

import ctypes as ct
import hashlib
import mmap
import os
import struct
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, cast

import numpy as np
from numpy.typing import NDArray

SHA256 = "fa440f1d8db19c5491043fb1da62724f89e71c013e25bee4cf3ea3c965036335"
SIZE = 17_131_740_704
DIRECTORY = 10_979_100
DATA = 11_035_680
SIGNS = 10_952_476
MATRIX = 2048 * 512 // 128 * 36
FloatArray = NDArray[np.float32]
CONTEXT = 8192
GROUP_BUDGET = 512  # QSA selects 2048 tokens in complete groups of four
PREFILL = 1536  # two passes for the longest cacheable prefix, no larger kernel allocations
KERNEL_BATCH = 192
EOS = 248044
END = 248046
Ids = NDArray[np.int64]


def rotate(x: FloatArray, signs: FloatArray) -> FloatArray:
    """Apply a normalized 512-wide Hadamard, then the explicit-post signs."""
    y = x.copy()
    for bit in range(9):
        pairs = y.reshape(-1, 2, 1 << bit)
        left, right = pairs[:, 0].copy(), pairs[:, 1]
        pairs[:, 0] = left + right
        right[:] = left - right
    return y * signs / np.float32(512**0.5)


def ptq_rows(rows: bytes) -> FloatArray:
    """PTQ1_0 lookup rows have no two-bit step adjustments."""
    packed = np.frombuffer(rows, "u1").reshape(-1, 28)
    trits = np.empty((len(packed), 128), dtype="f4")
    for start, width, count in ((0, 16, 5), (16, 8, 5), (24, 2, 4)):
        codes = packed[:, start : start + width].astype("u2")
        for digit in range(count):
            pos = start * 5 + digit * width
            codes *= 3
            trits[:, pos : pos + width] = (codes >> 8).astype("f4") - 1
            codes &= 255
    return np.asarray(trits * packed[:, 26:].view("<f2").astype("f4"), dtype=np.float32)


def sigmoid(x: FloatArray) -> FloatArray:
    # The negative tail rounds towards zero. Overflow in exp there gives exactly
    # the desired reciprocal, without a logaddexp and two extra full-size arrays.
    y = np.negative(x)
    with np.errstate(over="ignore"):
        np.exp(y, out=y)
    y += 1
    return cast(FloatArray, np.reciprocal(y, out=y))


def silu(x: FloatArray) -> FloatArray:
    return x * sigmoid(x)


def softmax(x: FloatArray) -> FloatArray:
    e = np.exp(x - x.max(axis=-1, keepdims=True))
    return cast(FloatArray, e / e.sum(axis=-1, keepdims=True))


def rms(x: FloatArray, scale: FloatArray) -> FloatArray:
    # GGUF already folds the +1 into the scale for the non-gated RMS norms.
    return cast(FloatArray, x * scale / np.sqrt((x * x).mean(axis=-1, keepdims=True) + 1e-6))


def rotary(x: FloatArray, start: int, stride: int = 1) -> None:
    theta = 1e7 ** (-np.arange(32, dtype="f4") / 32)
    phase = (start + np.arange(len(x), dtype="f4") * stride)[:, None, None] * theta
    c, s = np.cos(phase), np.sin(phase)
    a, b = x[..., :32].copy(), x[..., 32:64]
    x[..., :32], b[:] = a * c - b * s, a * s + b * c


def qsa_mask(scores: FloatArray, start: int, length: int) -> NDArray[np.bool_]:
    """Exclude future tokens before ranking; a partial final group is always visible."""
    mask = np.arange(length)[None, :] > np.arange(start, length)[:, None]
    for i, row in enumerate(scores):
        complete = (start + i + 1) // 4
        if complete > GROUP_BUDGET:
            excluded = np.argsort(-row[:complete], kind="stable")[GROUP_BUDGET:]
            mask[i, : 4 * complete].reshape(-1, 4)[excluded] = True
    return np.asarray(mask, dtype=np.bool_)


def ngrams(ids: list[int], factors: list[int], offsets: list[int], sizes: list[int]) -> Ids:
    # Python integers avoid accidental signed overflow for token products.
    rows = []
    a = b = EOS
    for token in ids:
        pair = factors[0] * token ^ factors[1] * a
        triple = pair ^ factors[2] * b
        rows.append([offsets[i] + (pair if i < 8 else triple) % sizes[i] for i in range(16)])
        a, b = token, a if token != EOS else EOS
    return np.asarray(rows, dtype=np.int64)


def q8_rows(data: bytes) -> FloatArray:
    blocks = np.frombuffer(data, dtype=np.uint8).reshape(-1, 34)
    return np.asarray(
        blocks[:, 2:].view("i1") * blocks[:, :2].view("<f2").astype("f4"), dtype=np.float32
    ).ravel()


class Kernel:
    def __init__(self, path: Path, threads: int) -> None:
        if not 1 <= threads <= 8:
            raise ValueError("expected 1..8 workers")
        if not {"avx2", "fma", "f16c"} <= set(Path("/proc/cpuinfo").read_text().split()):
            raise ValueError("Pups requires AVX2, FMA and F16C")
        self.threads = threads
        lib = ct.CDLL(str(path.resolve()))
        self.fn = lib.pups_mm
        self.fn.argtypes = [
            ct.c_void_p,
            ct.c_int64,
            ct.c_int,
            ct.c_int,
            ct.c_int,
            ct.c_void_p,
            ct.c_int,
            ct.c_void_p,
            ct.c_int,
        ]
        self.fn.restype = ct.c_int
        self._expert_mm = getattr(lib, "pups_expert_mm", None)
        if self._expert_mm:
            self._expert_mm.argtypes = [
                ct.POINTER(ct.c_void_p),
                ct.POINTER(ct.c_int),
                ct.c_int,
                ct.c_int,
                ct.c_void_p,
                ct.c_int,
                ct.c_void_p,
                ct.c_int,
            ]
            self._expert_mm.restype = ct.c_int
        self._rotate = getattr(lib, "pups_rotate", None)
        self._delta = getattr(lib, "pups_delta", None)
        if self._rotate:
            self._rotate.argtypes = [ct.c_void_p] * 2 + [ct.c_int] * 3
            self._rotate.restype = None
        if self._delta:
            self._delta.argtypes = [ct.c_void_p] * 7 + [ct.c_int] * 2
            self._delta.restype = None

    def rotate(self, x: FloatArray, signs: FloatArray) -> FloatArray:
        n, width = x.shape
        if not 1 <= n <= PREFILL or width not in (512, 2048) or signs.shape != (width,):
            raise ValueError("invalid rotation")
        if self._rotate is None:
            return rotate(x, signs)
        y = np.array(x, dtype="f4", copy=True, order="C")
        signs = np.ascontiguousarray(signs, dtype="f4")
        self._rotate(y.ctypes.data, signs.ctypes.data, n, width, self.threads)
        return y

    def expert_mm(
        self, matrices: list[NDArray[np.uint8]], counts: list[int], x: FloatArray
    ) -> FloatArray:
        """Project contiguous runs of tokens with different, equally sized expert weights."""
        batch, width = x.shape
        if (
            width not in (512, 2048)
            or not 1 <= batch <= PREFILL
            or not 1 <= len(counts) <= 32
            or len(counts) != len(matrices)
            or min(counts) < 1
            or sum(counts) != batch
            or any(
                w.dtype != np.uint8 or not w.flags.c_contiguous or w.nbytes != MATRIX
                for w in matrices
            )
        ):
            raise ValueError("invalid expert group")
        rows = 2048 * 512 // width
        if self._expert_mm is None:
            if len(counts) != 1:
                raise ValueError("legacy CPU library requires one expert")
            return self.mm(matrices[0], 146, rows, x)
        x = np.ascontiguousarray(x, dtype="f4")
        y = np.empty((batch, rows), dtype="f4")
        # Keep the NumPy owners live until every native worker has joined.
        pointers = (ct.c_void_p * len(matrices))(*(w.ctypes.data for w in matrices))
        ends = (ct.c_int * len(counts))(*np.cumsum(counts).tolist())
        if self._expert_mm(
            pointers, ends, len(counts), width, x.ctypes.data, batch, y.ctypes.data, self.threads
        ):
            raise ValueError("invalid grouped CPU projection")
        return y

    def delta(
        self,
        q: FloatArray,
        k: FloatArray,
        v: FloatArray,
        decay: FloatArray,
        beta: FloatArray,
        state: FloatArray,
        checkpoint: Callable[[], None],
    ) -> FloatArray:
        n = len(q)
        if (
            not 1 <= n <= PREFILL
            or q.shape != (n, 16, 128)
            or k.shape != q.shape
            or v.shape != (n, 32, 128)
            or decay.shape != (n, 32)
            or beta.shape != decay.shape
            or state.shape != (32, 128, 128)
            or state.dtype != np.float32
            or not state.flags.c_contiguous
            or not state.flags.writeable
        ):
            raise ValueError("invalid recurrent state")
        result = np.empty(v.shape, dtype="f4")
        if self._delta is not None:
            arrays = [np.ascontiguousarray(a, dtype="f4") for a in (q, k, v, decay, beta)]
            for j in range(0, n, 32):
                checkpoint()
                self._delta(
                    *(a[j:].ctypes.data for a in arrays),
                    state.ctypes.data,
                    result[j:].ctypes.data,
                    min(32, n - j),
                    self.threads,
                )
            return result
        # Compatible with the original projection-only CPU library.
        for j in range(n):
            if j % 32 == 0:
                checkpoint()
            state *= decay[j, :, None, None]
            keys = np.tile(k[j], (2, 1))
            delta = (v[j] - np.einsum("ij,ijk->ik", keys, state)) * beta[j, :, None]
            state += keys[:, :, None] * delta[:, None, :]
            result[j] = np.einsum("ij,ijk->ik", np.tile(q[j], (2, 1)), state)
        return result

    def mm(self, data: NDArray[np.uint8], kind: int, n: int, x: FloatArray) -> FloatArray:
        batch, width = x.shape
        if not data.flags.c_contiguous or not 1 <= n <= 248320 or not 1 <= batch <= PREFILL:
            raise ValueError("unexpected packed matrix")
        if batch > KERNEL_BATCH:
            return np.concatenate(
                [
                    self.mm(data, kind, n, x[i : i + KERNEL_BATCH])
                    for i in range(0, batch, KERNEL_BATCH)
                ]
            )
        x = np.ascontiguousarray(x, dtype="f4")
        y = np.empty((batch, n), dtype="f4")
        if self.fn(
            data.ctypes.data,
            data.nbytes,
            kind,
            n,
            width,
            x.ctypes.data,
            batch,
            y.ctypes.data,
            self.threads,
        ):
            raise ValueError("invalid CPU matrix dimensions")
        return y


class Weights:
    """Keep the same verified descriptor for dense mapping and sparse reads."""

    def __init__(self, file: BinaryIO, kernel: Kernel, checkpoint: Callable[[], None]) -> None:
        self.kernel = kernel
        self.file = file
        self.fd = file.fileno()
        if os.fstat(self.fd).st_size != SIZE:
            raise ValueError("unexpected PTQ1_S size")
        file.seek(0)
        digest = hashlib.sha256()
        while part := file.read(4 * 1024**2):
            checkpoint()
            digest.update(part)
        if digest.hexdigest() != SHA256:
            raise ValueError("unexpected PTQ1_S checksum")
        self.tensors: dict[str, tuple[int, int, tuple[int, ...]]] = {}
        file.seek(DIRECTORY)
        for _ in range(882):
            name = file.read(struct.unpack("<Q", file.read(8))[0]).decode()
            rank = struct.unpack("<I", file.read(4))[0]
            shape = struct.unpack(f"<{rank}Q", file.read(rank * 8))
            kind, offset = struct.unpack("<IQ", file.read(12))
            self.tensors[name] = (DATA + offset, kind, shape)
        self.dense = mmap.mmap(
            self.fd, self.tensors["blk.0.ffn_gate_exps.weight"][0], access=mmap.ACCESS_READ
        )
        self.signs = np.frombuffer(self.dense, "<i4", 2560, SIGNS).astype("f4")
        self.ple_params = [
            list(struct.unpack_from(f"<{n}Q", self.dense, offset))
            for offset, n in ((1794, 3), (1867, 16), (2048, 16))
        ]
        os.posix_fadvise(self.fd, 0, 0, os.POSIX_FADV_RANDOM)

    def vector(self, name: str) -> FloatArray:
        offset, kind, dims = self.tensors[name]
        if kind != 0:
            raise ValueError("expected floating point tensor")
        return np.frombuffer(self.dense, "<f4", int(np.prod(dims)), offset).reshape(dims[::-1])

    def project(self, name: str, x: FloatArray) -> FloatArray:
        offset, kind, (width, n) = self.tensors[name + ".weight"]
        if kind not in (0, 8) or width != x.shape[1]:
            raise ValueError("unexpected projection")
        size = width * n * (128 if kind == 0 else 34) // 32
        return self.kernel.mm(np.frombuffer(self.dense, "u1", size, offset), kind, n, x)

    def embed(self, ids: list[int]) -> FloatArray:
        offset = self.tensors["token_embd.weight"][0]
        stride = 2048 // 32 * 34
        rows = [q8_rows(self.dense[offset + i * stride : offset + (i + 1) * stride]) for i in ids]
        return np.tile(np.stack(rows), (1, 4))

    def lookup(
        self, ids: list[int], workers: ThreadPoolExecutor, checkpoint: Callable[[], None]
    ) -> FloatArray:
        base = self.tensors["per_layer_token_embd.weight"][0]
        indices, positions = np.unique(ngrams(ids, *self.ple_params).ravel(), return_inverse=True)

        def read(chunk: Ids) -> bytes:
            checkpoint()
            return b"".join(os.pread(self.fd, 28, base + int(i) * 28) for i in chunk)

        if len(indices) <= 128:
            rows = read(indices)
        else:
            chunks = (indices[i : i + 128] for i in range(0, len(indices), 128))
            rows = b"".join(workers.map(read, chunks))
        return ptq_rows(rows)[positions].reshape(len(ids), 2048)


@dataclass(frozen=True, slots=True, repr=False)
class Prefix:
    """Owned copies only; never retain a request, worker, or unused context rows."""

    tokens: tuple[int, ...]
    conv: dict[str, FloatArray]
    states: dict[str, FloatArray]
    kv: dict[str, tuple[FloatArray, FloatArray]]
    index: dict[str, FloatArray]


class Session:
    def __init__(
        self, weights: Weights, workers: ThreadPoolExecutor, checkpoint: Callable[[], None]
    ) -> None:
        self.w = weights
        self.workers = workers
        self.checkpoint = checkpoint
        self.tokens: list[int] = []
        self.conv: dict[str, FloatArray] = {}
        self.states: dict[str, FloatArray] = {}
        self.kv: dict[str, tuple[FloatArray, FloatArray]] = {}
        self.index: dict[str, FloatArray] = {}

    def snapshot(self) -> Prefix:
        n = len(self.tokens)
        return Prefix(
            tuple(self.tokens),
            {p: x.copy() for p, x in self.conv.items()},
            {p: x.copy() for p, x in self.states.items()},
            {p: (k[:n].copy(), v[:n].copy()) for p, (k, v) in self.kv.items()},
            {p: x[:n].copy() for p, x in self.index.items()},
        )

    def restore(self, prefix: Prefix) -> None:
        def expand(x: FloatArray) -> FloatArray:
            out = np.empty((CONTEXT, *x.shape[1:]), dtype="f4")
            out[: len(x)] = x
            return out

        self.tokens = list(prefix.tokens)
        self.conv = {p: x.copy() for p, x in prefix.conv.items()}
        self.states = {p: x.copy() for p, x in prefix.states.items()}
        self.kv = {p: (expand(k), expand(v)) for p, (k, v) in prefix.kv.items()}
        self.index = {p: expand(x) for p, x in prefix.index.items()}

    def convolve(self, name: str, x: FloatArray, dilation: int = 1) -> FloatArray:
        taps = self.w.vector(name + ".weight")
        count = 3 * dilation
        history = self.conv.get(name)
        if history is None:
            history = np.zeros((count, x.shape[1]), dtype="f4")
        sequence = np.concatenate((history, x))
        self.conv[name] = sequence[-count:].copy()
        out = np.zeros_like(x)
        for j in range(4):
            out += sequence[j * dilation : j * dilation + len(x)] * taps[:, j]
        return silu(out)

    def lexical(self, prefix: str, x: FloatArray, ids: list[int]) -> FloatArray:
        previous = self.tokens[-2:]
        embeddings = self.w.lookup(previous + ids, self.workers, self.checkpoint)[len(previous) :]

        def norm(name: str, y: FloatArray) -> FloatArray:
            return rms(
                y.reshape(-1, 4, 2048),
                self.w.vector(prefix + "ple_norm_" + name + ".weight").reshape(4, 2048),
            )

        key = norm("key", self.w.project(prefix + "ple_key", embeddings))
        score = (key * norm("query", x)).sum(axis=2, keepdims=True) / 2048**0.5
        gate = sigmoid(np.sign(score) * np.sqrt(np.maximum(abs(score), 1e-6)))
        value = gate * self.w.project(prefix + "ple_value", embeddings)[:, None, :]
        return value.reshape(x.shape) + self.convolve(
            prefix + "ple_conv1d", norm("conv", value).reshape(x.shape), 3
        )

    def mix(self, prefix: str, x: FloatArray) -> tuple[FloatArray, FloatArray]:
        scale = self.w.vector(prefix + "norm.weight").reshape(4, 2048)
        z = rms(x.reshape(-1, 4, 2048), scale)
        name = "down" if prefix == "output_hc_" else "down_inject"
        down = self.w.project(prefix + name, z.reshape(x.shape)) * np.float32(0.25)
        mix = sigmoid(self.w.project(prefix + "up", silu(down[:, :256])))
        return (mix.reshape(z.shape) * z).mean(axis=1), 2 * sigmoid(down[:, 256:])

    def recurrent(self, p: str, x: FloatArray) -> FloatArray:
        merged = self.w.project(p + "attn_qkv_gate", x)
        qkv = self.convolve(p + "ssm_conv1d", merged[:, :8192])
        q, k, v = np.split(qkv.reshape(len(x), 64, 128), [16, 32], axis=1)
        q = np.asarray(
            q / np.sqrt((q * q).sum(axis=2, keepdims=True) + 1e-6) / np.float32(128**0.5),
            dtype=np.float32,
        )
        k = np.asarray(k / np.sqrt((k * k).sum(axis=2, keepdims=True) + 1e-6), dtype=np.float32)
        beta, alpha = np.split(self.w.project(p + "ssm_beta_alpha", x), 2, axis=1)
        decay = np.exp(
            self.w.vector(p + "ssm_a") * np.logaddexp(0, alpha + self.w.vector(p + "ssm_dt.bias"))
        )
        beta = sigmoid(beta)
        state = self.states.get(p)
        if state is None:
            state = self.states[p] = np.zeros((32, 128, 128), dtype="f4")
        result = self.w.kernel.delta(q, k, v, decay, beta, state, self.checkpoint)
        y = rms(result, self.w.vector(p + "ssm_norm.weight"))
        # Qwen4's output_gate_type is sigmoid; the depthwise convolution still uses SiLU.
        return self.w.project(p + "ssm_out", y.reshape(len(x), -1) * sigmoid(merged[:, 8192:]))

    def selection(self, p: str, x: FloatArray) -> NDArray[np.bool_]:
        start = len(self.tokens)
        length = start + len(x)
        if p not in self.index:
            self.index[p] = np.empty((CONTEXT, 128), dtype="f4")
        keys = self.index[p]
        keys[start:length] = self.w.project(p + "indexer.k_proj", x)
        groups = length // 4
        if groups <= GROUP_BUDGET:
            return np.arange(length)[None, :] > np.arange(start, length)[:, None]
        pooled = keys[: groups * 4].reshape(groups, 4, 128).mean(axis=1)
        k = rms(pooled, self.w.vector(p + "indexer.k_norm.weight"))
        rotary(k[:, None, :], 0, stride=4)
        q = rms(
            self.w.project(p + "indexer.q_proj", x).reshape(-1, 4, 128),
            self.w.vector(p + "indexer.q_norm.weight"),
        )
        rotary(q, start)
        # The positive constant 1/sqrt(128) does not affect ranking.
        scores = np.maximum(q @ k.T, 0).sum(axis=1)
        return qsa_mask(scores, start, length)

    def attention(self, p: str, x: FloatArray) -> FloatArray:
        q, gate = np.split(self.w.project(p + "attn_q", x).reshape(-1, 16, 512), 2, axis=2)
        q = rms(q, self.w.vector(p + "attn_q_norm.weight"))
        k = rms(
            self.w.project(p + "attn_k", x).reshape(-1, 2, 256),
            self.w.vector(p + "attn_k_norm.weight"),
        )
        v = self.w.project(p + "attn_v", x).reshape(-1, 2, 256)
        start = len(self.tokens)
        rotary(q, start)
        rotary(k, start)
        if p not in self.kv:
            shape = (CONTEXT, 2, 256)
            self.kv[p] = np.empty(shape, dtype="f4"), np.empty(shape, dtype="f4")
        keys, values = self.kv[p]
        length = start + len(x)
        keys[start:length], values[start:length] = k, v
        mask = self.selection(p, x)
        weighted = np.empty_like(q)
        # Keep score buffers bounded even when a batch spans the QSA threshold.
        for pos in range(0, len(x), 32):
            self.checkpoint()
            part = q[pos : pos + 32].reshape(-1, 2, 8, 256)
            queries = part.transpose(1, 0, 2, 3).reshape(2, -1, 256)
            # Later keys have zero probability for this entire causal tile.
            visible = start + pos + len(part)
            scores = (queries @ keys[:visible].transpose(1, 2, 0)).reshape(
                2, -1, 8, visible
            ) * np.float32(0.0625)
            scores = np.where(mask[None, pos : pos + 32, None, :visible], -np.inf, scores)
            result = softmax(scores).reshape(2, -1, visible) @ values[:visible].transpose(1, 0, 2)
            weighted[pos : pos + 32] = (
                result.reshape(2, -1, 8, 256).transpose(1, 0, 2, 3).reshape(-1, 16, 256)
            )
        return self.w.project(
            p + "attn_output", (weighted.reshape(q.shape) * sigmoid(gate)).reshape(len(x), 4096)
        )

    def experts(self, p: str, x: FloatArray) -> FloatArray:
        logits = self.w.project(p + "ffn_gate_inp", x)
        top = np.argsort(-logits, axis=1)[:, :8]
        probs = softmax(np.take_along_axis(logits, top, axis=1))
        signs = self.w.signs
        rotated = self.w.kernel.rotate(x, signs[512:])
        offsets = [
            self.w.tensors[p + "ffn_" + name + "_exps.weight"][0] for name in ("gate", "up", "down")
        ]

        def fetch(offset: int) -> NDArray[np.uint8]:
            self.checkpoint()
            return np.frombuffer(os.pread(self.w.fd, MATRIX, offset), dtype="u1")

        unique, sizes = np.unique(top, return_counts=True)
        jobs = [
            self.workers.submit(fetch, base + int(i) * MATRIX) for i in unique for base in offsets
        ]
        shared = silu(self.w.project(p + "ffn_gate_shexp", x)) * self.w.project(
            p + "ffn_up_shexp", x
        )
        scale = sigmoid(np.einsum("ij,j->i", x, self.w.vector(p + "ffn_gate_inp_shexp.weight")))
        output = self.w.project(p + "ffn_down_shexp", shared) * scale[:, None]
        # Stable sorting keeps tokens within each expert in their original order.
        # A token may occur in several groups; accumulate by ascending expert ID
        # rather than using advanced assignment with duplicate indices.
        order = np.argsort(top.ravel(), kind="stable")
        rows, ranks = np.divmod(order, top.shape[1])
        limit = 32 if self.w.kernel._expert_mm is not None else 1
        i = start = 0
        while i < len(unique):
            self.checkpoint()
            end = i + 1
            total = int(sizes[i])
            while end < min(i + limit, len(unique)) and total + sizes[end] <= 512:
                total += int(sizes[end])
                end += 1
            counts = sizes[i:end].tolist()
            selected = rotated[rows[start : start + total]]

            gate, up, down = (
                [job.result() for job in jobs[3 * i + j : 3 * end : 3]] for j in range(3)
            )
            self.checkpoint()
            hidden = silu(self.w.kernel.expert_mm(gate, counts, selected))
            self.checkpoint()
            hidden *= self.w.kernel.expert_mm(up, counts, selected)
            self.checkpoint()
            branch = self.w.kernel.expert_mm(
                down, counts, self.w.kernel.rotate(hidden, signs[:512])
            )
            pos = 0
            for count in counts:
                indices = rows[start : start + count]
                scores = probs[indices, ranks[start : start + count], None]
                output[indices] += scores * branch[pos : pos + count]
                start += count
                pos += count
            i = end
        return output

    def forward(self, ids: list[int], *, logits: bool = True) -> FloatArray:
        if (
            not 1 <= len(ids) <= PREFILL
            or len(self.tokens) + len(ids) > CONTEXT
            or any(not 0 <= i < 248320 for i in ids)
        ):
            raise ValueError("invalid batch or context limit exceeded")
        x = self.w.embed(ids)
        for layer in range(40):
            self.checkpoint()
            p = f"blk.{layer}."
            if layer == 1:
                x += self.lexical(p, x, ids)
            for part in ("attn", "ffn"):
                z, inject = self.mix(p + "hc_" + part + "_", x)
                if part == "ffn":
                    y = self.experts(p, z)
                elif layer % 4 == 3:
                    y = self.attention(p, z)
                else:
                    y = self.recurrent(p, z)
                x += (y[:, None, :] * inject[:, :, None]).reshape(x.shape)
        self.tokens.extend(ids)
        if not logits:
            return x
        last, _ = self.mix("output_hc_", x[-1:])
        scores = self.w.project("output", last)[0]
        if not np.isfinite(scores).all():
            raise ValueError("non-finite logits")
        return np.asarray(scores, dtype=np.float32)
