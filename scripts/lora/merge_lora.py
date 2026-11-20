"""Merge a PEFT LoRA adapter into the base safetensors without loading the model (low RAM).

python merge_lora.py BASE_DIR ADAPTER_DIR OUT_DIR
Every base file is copied; weights with a lora_A/lora_B pair get W += (alpha/r) * B @ A.
"""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

import torch
from safetensors import safe_open
from safetensors.torch import load_file, save_file


def main() -> None:
    base, adapter, out = (Path(a) for a in sys.argv[1:4])
    config = json.loads((adapter / "adapter_config.json").read_text(encoding="utf-8"))
    scale = config["lora_alpha"] / config["r"]
    lora = load_file(adapter / "adapter_model.safetensors")
    pairs: dict[str, dict[str, torch.Tensor]] = {}
    for key, value in lora.items():
        name = key.removeprefix("base_model.model.")
        for part in ("lora_A", "lora_B"):
            marker = f".{part}.weight"
            if name.endswith(marker):
                pairs.setdefault(name[: -len(marker)] + ".weight", {})[part] = value
    out.mkdir(parents=True, exist_ok=True)
    merged = 0
    for path in base.iterdir():
        if path.suffix != ".safetensors":
            if path.is_file():
                shutil.copy2(path, out / path.name)
            continue
        tensors = {}
        with safe_open(path, framework="pt") as handle:
            metadata = handle.metadata()
            for key in handle.keys():  # noqa: SIM118
                tensor = handle.get_tensor(key)
                if key in pairs:
                    delta = pairs[key]["lora_B"].float() @ pairs[key]["lora_A"].float()
                    tensor = (tensor.float() + scale * delta).to(tensor.dtype)
                    merged += 1
                tensors[key] = tensor
        save_file(tensors, out / path.name, metadata=metadata)
    print(f"merged {merged} of {len(pairs)} adapted weights")
    if merged != len(pairs):
        raise SystemExit("some adapter weights did not match a base weight")


if __name__ == "__main__":
    main()
