#!/usr/bin/env python3
"""One-time export of a frozen frame encoder to TorchScript for siro-jepa.

Python is used only for this export step. If a V-JEPA 2 / 2.1 checkpoint is
available, it is traced. Otherwise a tiny stand-in encoder is exported so the
C++ trainer can still run.
"""

from __future__ import annotations

import argparse
from pathlib import Path


def _tiny(path: Path, image_size: int) -> None:
    import torch
    from torch import nn

    class Tiny(nn.Module):
        def __init__(self) -> None:
            super().__init__()
            self.conv1 = nn.Conv2d(3, 16, 5, stride=2)
            self.conv2 = nn.Conv2d(16, 32, 3, stride=2)
            side = ((image_size - 5) // 2 + 1)
            side = (side - 3) // 2 + 1
            self.fc = nn.Linear(32 * side * side, 128)

        def forward(self, x: torch.Tensor) -> torch.Tensor:
            x = torch.relu(self.conv1(x))
            x = torch.relu(self.conv2(x))
            return self.fc(x.flatten(1))

    model = Tiny().eval()
    traced = torch.jit.trace(model, torch.zeros(1, 3, image_size, image_size))
    traced.save(str(path))


def _vjepa(path: Path, image_size: int, model_id: str) -> bool:
    try:
        import torch
        from transformers import AutoModel
    except ImportError:
        return False
    try:
        model = AutoModel.from_pretrained(model_id, trust_remote_code=True)
    except Exception:
        return False
    model.eval()

    class Wrap(torch.nn.Module):
        def __init__(self) -> None:
            super().__init__()
            self.model = model

        def forward(self, pixel_values: torch.Tensor) -> torch.Tensor:
            # Single frame duplicated to satisfy tubelet size 2.
            video = pixel_values.unsqueeze(1).repeat(1, 2, 1, 1, 1)
            out = self.model(pixel_values_videos=video, skip_predictor=True)
            hidden = out.last_hidden_state
            return hidden.mean(dim=1)

    wrap = Wrap().eval()
    example = torch.zeros(1, 3, image_size, image_size)
    traced = torch.jit.trace(wrap, example, strict=False)
    traced.save(str(path))
    return True


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--image-size", type=int, default=32)
    parser.add_argument("--model-id", default="facebook/vjepa2-vitb-fpc64-256")
    args = parser.parse_args()
    args.out.parent.mkdir(parents=True, exist_ok=True)
    if _vjepa(args.out, args.image_size, args.model_id):
        print(f"exported V-JEPA encoder to {args.out}")
        return 0
    _tiny(args.out, args.image_size)
    print(f"V-JEPA weights unavailable; exported tiny stand-in encoder to {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
