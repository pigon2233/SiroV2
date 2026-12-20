"""Time a fixed synthetic prefill through the real, verified 35B weights."""

import argparse
import json
import resource
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
from numpy.typing import NDArray

from scripts.probe_qwen4_pups import MIB, proc_value
from siro.adapters.models.pups_runtime import PREFILL, FloatArray, Kernel, Session, Weights


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("model", type=Path)
    parser.add_argument("--library", type=Path, required=True)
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
            if self._expert_mm is not None:
                elapsed["mm_146"] += time.perf_counter() - start
            return result

        def mm(self, data: np.ndarray, kind: int, n: int, x: FloatArray) -> FloatArray:
            start = time.perf_counter()
            result = super().mm(data, kind, n, x)
            if len(x) <= 192:
                elapsed[f"mm_{kind}"] += time.perf_counter() - start
            return result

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
                x += (y[:, None, :] * inject[:, :, None]).reshape(x.shape)
            if not np.isfinite(x).all():
                raise ValueError("non-finite output")
            elapsed["wall"] = time.perf_counter() - start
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
