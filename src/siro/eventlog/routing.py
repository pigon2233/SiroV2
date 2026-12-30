"""Log model-routing decisions and consult the shadow decision head."""

from __future__ import annotations

import hashlib
import math
import os
import struct
import time
from pathlib import Path

from siro.eventlog.client import emit

_HANDLERS = ("local", "claude")
_FEATURE_DIM = 16
_LATENT = 256
_INPUT = _LATENT + 1 + _FEATURE_DIM
_HIDDEN = 64


def utterance_features(text: str) -> list[float]:
    stripped = text.strip()
    digest = hashlib.sha256(stripped.encode("utf-8")).digest()
    feats = [0.0] * _FEATURE_DIM
    feats[0] = min(len(stripped) / 480.0, 2.0)
    feats[1] = (
        1.0
        if any(token in stripped.lower() for token in ("python", "debug", "refactor", "```"))
        else 0.0
    )
    feats[2] = (
        1.0 if any(token in stripped for token in ("寫程式", "規劃", "實作", "除錯")) else 0.0
    )
    feats[3] = 1.0 if "?" in stripped or "？" in stripped else 0.0  # noqa: RUF001
    for i in range(12):
        feats[4 + i] = digest[i] / 255.0
    return feats


def classify_followup(text: str) -> str:
    stripped = text.strip()
    if not stripped:
        return "silence"
    lowered = stripped.lower()
    if any(token in stripped for token in ("不對", "不是", "錯了", "更正")) or "wrong" in lowered:
        return "correction"
    if any(token in stripped for token in ("再說一次", "重複", "再講")) or "again" in lowered:
        return "repeat"
    if any(token in stripped for token in ("謝謝", "感謝")) or "thank" in lowered:
        return "thanks"
    return "other"


def log_decision(
    *,
    utterance: str,
    handler: str,
    decision: str,
    latency_ms: float,
    quota_cost: float,
    skip_reason: str = "",
    shadow_handler: str | None = None,
) -> None:
    emit(
        "route.decision.v1",
        "models.router",
        {
            "utterance": utterance[:500],
            "features": utterance_features(utterance),
            "handler": handler,
            "decision": decision,
            "latency_ms": round(latency_ms, 3),
            "quota_cost": quota_cost,
            "skip_reason": skip_reason,
            "shadow_handler": shadow_handler,
        },
    )


def log_outcome(
    *,
    handler: str,
    success: bool,
    tool_error: bool = False,
    followup: str = "",
    latency_ms: float = 0.0,
) -> None:
    emit(
        "route.outcome.v1",
        "models.router",
        {
            "handler": handler,
            "success": success,
            "tool_error": tool_error,
            "followup": followup,
            "latency_ms": round(latency_ms, 3),
        },
    )


def log_followup(text: str) -> None:
    emit(
        "route.followup.v1",
        "persistence.conversation",
        {"followup": classify_followup(text), "text": text[:300]},
    )


def _decision_path() -> Path | None:
    explicit = os.environ.get("SIRO_ROUTE_MODEL")
    if explicit:
        path = Path(explicit)
        return path if path.is_file() else None
    candidate = Path("native/siro-jepa-out/decision.sjep")
    return candidate if candidate.is_file() else None


def _load_tensors(path: Path) -> list[list[float]]:
    raw = path.read_bytes()
    magic, count = struct.unpack_from("<II", raw, 0)
    if magic != 0x534A4550:
        raise ValueError("bad decision model magic")
    offset = 8
    tensors: list[list[float]] = []
    for _ in range(count):
        (n,) = struct.unpack_from("<I", raw, offset)
        offset += 4
        values = list(struct.unpack_from("<" + "f" * n, raw, offset))
        offset += 4 * n
        tensors.append(values)
    return tensors


def _linear(
    x: list[float], weight: list[float], bias: list[float], out: int, inn: int
) -> list[float]:
    y = []
    for o in range(out):
        s = bias[o]
        row = o * inn
        for i in range(inn):
            s += weight[row + i] * x[i]
        y.append(s)
    return y


def _gelu(values: list[float]) -> list[float]:
    out = []
    for x in values:
        u = 0.79788456 * (x + 0.044715 * x * x * x)
        out.append(0.5 * x * (1.0 + math.tanh(u)))
    return out


def shadow_scores(
    *,
    utterance: str,
    surprise: float = 0.0,
    latent: list[float] | None = None,
) -> dict[str, float] | None:
    path = _decision_path()
    if path is None:
        return None
    try:
        w1, b1, w2, b2 = _load_tensors(path)
    except (OSError, ValueError, struct.error):
        return None
    z = list(latent) if latent is not None else [0.0] * _LATENT
    if len(z) < _LATENT:
        z.extend([0.0] * (_LATENT - len(z)))
    x = [*z[:_LATENT], surprise, *utterance_features(utterance)]
    hidden = _gelu(_linear(x, w1, b1, _HIDDEN, _INPUT))
    logits = _linear(hidden, w2, b2, 2, _HIDDEN)
    peak = max(logits)
    exps = [math.exp(v - peak) for v in logits]
    total = sum(exps) or 1.0
    probs = [v / total for v in exps]
    return {_HANDLERS[i]: probs[i] for i in range(2)}


def shadow_consult(utterance: str, chosen: str, *, surprise: float = 0.0) -> str | None:
    if os.environ.get("SIRO_ROUTE_SHADOW", "0") != "1":
        return None
    scores = shadow_scores(utterance=utterance, surprise=surprise)
    if not scores:
        return None
    pick = max(scores, key=lambda name: scores[name])
    emit(
        "route.shadow.v1",
        "models.router",
        {"utterance": utterance[:300], "chosen": chosen, "shadow": pick, "scores": scores},
    )
    return pick


class RouteTimer:
    def __init__(self) -> None:
        self.started = time.monotonic()

    def ms(self) -> float:
        return (time.monotonic() - self.started) * 1000.0
