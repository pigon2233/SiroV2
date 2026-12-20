"""Time a fixed synthetic prefill through the real, verified 35B weights."""

import argparse
import json
import resource
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from statistics import median

import numpy as np
from numpy.typing import NDArray

from scripts.probe_qwen4_pups import MIB, proc_value
from siro.adapters.models.pups_runtime import PREFILL, FloatArray, Kernel, Session, Weights


def compare_experts(
    session: Session, layer: str, inputs: FloatArray, expected: FloatArray, reference: Kernel
) -> tuple[float, float]:
    """Use the same verified weights and routing inputs; exclude the first (cold) call."""
    current = session.w.kernel
    samples: tuple[list[float], list[float]] = ([], [])
    try:
        for order in ((0, 1), (1, 0), (1, 0), (0, 1)):
            for index in order:
                session.w.kernel = (reference, current)[index]
                start = time.perf_counter()
                output = session.experts(layer, inputs)
                samples[index].append(time.perf_counter() - start)
                np.testing.assert_array_equal(output, expected)
    finally:
        session.w.kernel = current
    return median(samples[0]), median(samples[1])


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("model", type=Path)
    parser.add_argument("--library", type=Path, required=True)
    parser.add_argument(
        "--compare-experts", type=Path, help="alternate with a trusted reference library per layer"
    )
    parser.add_argument("--threads", type=int, default=6)
    parser.add_argument("--tokens", type=int, default=768)
    parser.add_argument("--layers", type=int, default=4)
    args = parser.parse_args()
    if not 1 <= args.layers <= 40 or not 1 <= args.tokens <= PREFILL:
        parser.error("invalid layer count or prefill length")
    elapsed: defaultdict[str, float] = defaultdict(float)

    class TimedKernel(Kernel):
        def expert_mm(
            self, matrices: list[NDArray[np.uint8]], counts: list[int], x: FloatArray
        ) -> FloatArray:
            start = time.perf_counter()
            result = super().expert_mm(matrices, counts, x)
            if self._expert_mm is not None and not comparing:
                elapsed["mm_146"] += time.perf_counter() - start
            return result

        def mm(self, data: np.ndarray, kind: int, n: int, x: FloatArray) -> FloatArray:
            start = time.perf_counter()
            result = super().mm(data, kind, n, x)
            if len(x) <= 192 and not comparing:
                elapsed[f"mm_{kind}"] += time.perf_counter() - start
            return result

    comparing = False
    reference = TimedKernel(args.compare_experts, args.threads) if args.compare_experts else None
    ids = np.random.default_rng(2026).integers(100, 40000, size=args.tokens).tolist()
    started = time.perf_counter()
    with args.model.open("rb") as file, ThreadPoolExecutor(6) as readers:
        weights = Weights(file, TimedKernel(args.library, args.threads), lambda: None)
        session = Session(weights, readers, lambda: None)
        x = weights.embed(ids)
        print("verify+embed", round(time.perf_counter() - started, 3), flush=True)
        before = proc_value(Path("/proc/self/io"), "read_bytes")
        start = time.perf_counter()
        for layer in range(args.layers):
            p = f"blk.{layer}."
            if layer == 1:
                t = time.perf_counter()
                x += session.lexical(p, x, ids)
                elapsed["lexical"] += time.perf_counter() - t
            for part in ("attn", "ffn"):
                t = time.perf_counter()
                z, inject = session.mix(p + "hc_" + part + "_", x)
                elapsed["mix"] += time.perf_counter() - t
                t = time.perf_counter()
                if part == "ffn":
                    y = session.experts(p, z)
                    label = "experts"
                elif layer % 4 == 3:
                    y = session.attention(p, z)
                    label = "attention"
                else:
                    y = session.recurrent(p, z)
                    label = "recurrent"
                elapsed[label] += time.perf_counter() - t
                if part == "ffn" and reference:
                    comparing = True
                    old, new = compare_experts(session, p, z, y, reference)
                    comparing = False
                    elapsed["reference_expert_medians"] += old
                    elapsed["current_expert_medians"] += new
                x += (y[:, None, :] * inject[:, :, None]).reshape(x.shape)
            if not np.isfinite(x).all():
                raise ValueError("non-finite output")
            elapsed["wall_with_comparison" if reference else "wall"] = time.perf_counter() - start
            print(
                json.dumps(
                    {
                        "layers": layer + 1,
                        "tokens": len(x),
                        "seconds": {k: round(v, 3) for k, v in elapsed.items()},
                        "read_mib": (proc_value(Path("/proc/self/io"), "read_bytes") - before)
                        / MIB,
                        "peak_mib": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024,
                        "checksum": float(x.sum(dtype=np.float64)),
                    }
                ),
                flush=True,
            )


if __name__ == "__main__":
    main()
