"""Tiny QLoRA run for the hands decider (E8a feasibility). Runs in ~/.venvs/siro-lora, not SIRO's.

python train_qlora.py MODEL_DIR DATA_DIR OUT_DIR [--epochs 2] [--rank 16] [--max-len 3072]
Loss is on the assistant answer only. Prints eval loss before/after, peak VRAM, tokens/s.
"""

from __future__ import annotations

import argparse
import json
import random
import time
from pathlib import Path

import torch
from peft import LoraConfig, get_peft_model
from transformers import AutoModelForCausalLM, AutoTokenizer, BitsAndBytesConfig

TARGETS = r".*language_model.*\.(q_proj|k_proj|v_proj|o_proj|gate_proj|up_proj|down_proj)"


def load_rows(path: Path) -> list[list[dict[str, str]]]:
    return [json.loads(x)["messages"] for x in path.read_text(encoding="utf-8").splitlines() if x]


def encode(tok, messages, max_len):  # type: ignore[no-untyped-def]
    prompt = tok.apply_chat_template(messages[:2], add_generation_prompt=True, tokenize=False)
    full = prompt + messages[2]["content"] + "<turn|>"
    p_ids = tok(prompt, add_special_tokens=False)["input_ids"]
    f_ids = tok(full, add_special_tokens=False)["input_ids"]
    if len(f_ids) > max_len:
        return None
    labels = [-100] * len(p_ids) + f_ids[len(p_ids) :]
    return torch.tensor([f_ids]), torch.tensor([labels])


@torch.no_grad()
def mean_loss(model, batches):  # type: ignore[no-untyped-def]
    model.eval()
    total, count = 0.0, 0
    for ids, labels in batches:
        out = model(input_ids=ids.cuda(), labels=labels.cuda())
        total += out.loss.item()
        count += 1
    model.train()
    return total / max(count, 1)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("model")
    parser.add_argument("data")
    parser.add_argument("out")
    parser.add_argument("--epochs", type=int, default=2)
    parser.add_argument("--rank", type=int, default=16)
    parser.add_argument("--lr", type=float, default=2e-4)
    parser.add_argument("--accum", type=int, default=4)
    parser.add_argument("--max-len", type=int, default=3072)
    parser.add_argument("--gpu-gib", type=int, default=6)
    args = parser.parse_args()

    tok = AutoTokenizer.from_pretrained(args.model)
    quant = BitsAndBytesConfig(
        load_in_4bit=True,
        bnb_4bit_quant_type="nf4",
        bnb_4bit_use_double_quant=True,
        bnb_4bit_compute_dtype=torch.bfloat16,
    )
    started = time.time()
    model = AutoModelForCausalLM.from_pretrained(
        args.model,
        quantization_config=quant,
        dtype=torch.bfloat16,
        device_map="auto",
        max_memory={0: f"{args.gpu_gib}GiB", "cpu": "14GiB"},
    )
    vram_gib = torch.cuda.memory_allocated() / 2**30
    print(f"loaded in {time.time() - started:.0f}s; vram={vram_gib:.2f}GiB")
    # not prepare_model_for_kbit_training: it upcasts the huge embedding tables to fp32 on CPU
    model.gradient_checkpointing_enable(gradient_checkpointing_kwargs={"use_reentrant": False})
    model.enable_input_require_grads()
    model = get_peft_model(
        model,
        LoraConfig(r=args.rank, lora_alpha=2 * args.rank, lora_dropout=0.0, target_modules=TARGETS),
    )
    model.print_trainable_parameters()

    train = [
        e
        for r in load_rows(Path(args.data) / "dataset-train.jsonl")
        if (e := encode(tok, r, args.max_len))
    ]
    held = [
        e
        for r in load_rows(Path(args.data) / "dataset-eval.jsonl")
        if (e := encode(tok, r, args.max_len))
    ]
    tokens_per_example = sum(ids.numel() for ids, _ in train) / max(len(train), 1)
    print(f"train={len(train)} eval={len(held)} avg_tokens={tokens_per_example:.0f}")
    before = mean_loss(model, held)
    print(f"eval loss before: {before:.4f}")

    params = [p for p in model.parameters() if p.requires_grad]
    optimizer = torch.optim.AdamW(params, lr=args.lr, weight_decay=0.0)
    torch.cuda.reset_peak_memory_stats()
    rng = random.Random(1)
    seen_tokens, step, begin = 0, 0, time.time()
    model.train()
    for epoch in range(args.epochs):
        rng.shuffle(train)
        for index, (ids, labels) in enumerate(train, start=1):
            loss = model(input_ids=ids.cuda(), labels=labels.cuda()).loss / args.accum
            loss.backward()
            seen_tokens += ids.numel()
            if index % args.accum == 0 or index == len(train):
                optimizer.step()
                optimizer.zero_grad(set_to_none=True)
                step += 1
                print(f"epoch {epoch} step {step} loss {loss.item() * args.accum:.4f}", flush=True)
    seconds = time.time() - begin
    after = mean_loss(model, held)
    print(f"eval loss after: {after:.4f}")
    model.save_pretrained(args.out)
    print(
        json.dumps(
            {
                "train_minutes": round(seconds / 60, 2),
                "tokens_per_s": round(seen_tokens / seconds, 1),
                "peak_vram_gib": round(torch.cuda.max_memory_allocated() / 2**30, 2),
                "eval_before": round(before, 4),
                "eval_after": round(after, 4),
            }
        )
    )


if __name__ == "__main__":
    main()
