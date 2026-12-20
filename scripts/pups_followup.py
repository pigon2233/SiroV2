# ruff: noqa: RUF001
"""Synthetic decision probe. No desktop, accounts, database, tools or cloud."""

import asyncio
import json
import os
import time

from siro.adapters.models.pups import PupsModel
from siro.agenda.followup import local_ask, prompt, question


async def run() -> bool:
    ask = local_ask(PupsModel.from_env(os.environ))
    passed = True
    for text, expect_question in (
        ("我正在組裝望遠鏡，等一下想試著對焦，還不知道會不會成功。", True),
        ("我已經把模型組裝好了，今天就聊到這裡，不用再追問了。", False),
        ("我正在試著做第一次的酸種麵包，還在等麵團發酵。", True),
        ("謝謝，晚安。", False),
    ):
        start = time.monotonic()
        raw = await ask(prompt(text))
        line = question(raw, text)
        try:
            silent = raw is not None and json.loads(raw) == {"speak": False}
        except ValueError:
            silent = False
        ok = line is not None if expect_question else silent
        passed &= ok
        print(
            json.dumps(
                {"pass": ok, "seconds": round(time.monotonic() - start, 2), "decision": raw},
                ensure_ascii=False,
            ),
            flush=True,
        )
    return passed


if __name__ == "__main__":
    raise SystemExit(0 if asyncio.run(run()) else 1)
