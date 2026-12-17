# ruff: noqa: RUF001, RUF003
"""Whisper hallucination filter shared by the local worker and the cloud recognizer.

Whisper was trained on subtitled video, so silence, breath or room noise often comes back
as subtitle credits or channel outros ("請不吝點贊 訂閱 轉發 打賞支持明鏡與點點欄目",
"字幕由Amara.org社群提供"). Those must never reach the conversation as the owner's words.
Pure stdlib: the worker runs it under ``python -I``.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

# Whisper otherwise drifts between scripts; the owner writes Traditional Chinese.
LANGUAGE_PROMPTS = {"zh": "以下是繁體中文的句子。"}
MIN_SPEECH_SECONDS = 0.4
NO_SPEECH_PROBABILITY = 0.5
MIN_AVG_LOGPROB = -1.0

# Phrases nobody says to SIRO by accident: one hit marks the whole segment as invented.
_CREDIT = re.compile(
    r"明[鏡镜][與与和及]?[點点]{2}|[點点]{2}[欄栏]目|不吝[點点][贊赞讚]|amara\.org"
    r"|字幕(由|by|製作|制作|提供|志[願愿]|翻[譯译]|組|组|君)|[獨独]播[劇剧][場场]"
    r"|以下是繁[體体]中文的句子"
    r"|yoyo television|打[賞赏]支持|[訂订][閱阅][轉转][發发]",
    re.IGNORECASE,
)
# Song credits ("詞曲 李宗盛", "作詞：某某 作曲：某某"), again only as the entire segment.
_SONG_CREDIT = re.compile(
    r"((作詞|作词|填詞|填词|作曲|編曲|编曲|詞曲|词曲|詞|词|曲)"
    r"\s*([:：]\s*\S{2,4}|李宗盛)[\s,，、。]*)+"
)
# Outros that are ordinary words, so they count only when they are the entire segment.
_ACTION = (
    r"(點[贊赞讚]|点[赞讚]|訂閱|订阅|按[讚赞]|分享|轉發|转发|收藏|開啟小鈴鐺|开启小铃铛)"
    r"[和與与並并及]?"
)
_OUTRO = re.compile(
    r"(請|请|記得|记得|歡迎|欢迎)?(大家)?"
    rf"((?:{_ACTION}){{2,}}(我的|本)?(頻道|频道)?|(?:{_ACTION})+(我的|本)(頻道|频道))"
    r"|(謝謝|谢谢|感謝|感谢)(大家|各位|您|你)?的?(收看|觀看|观看|收聽|收听|觀賞|观赏)"
    r"|(下[期集]|下次)(再見|再见|見|见)"
    r"|(本期|本集)?(節目|节目|影片|視頻|视频)(到此)?(結束|结束)"
)
_PUNCTUATION = re.compile(r"[\s\W_]+", re.UNICODE)


def is_hallucinated(text: str) -> bool:
    if _CREDIT.search(text) or _SONG_CREDIT.fullmatch(text.strip()):
        return True
    bare = _PUNCTUATION.sub("", text)
    return bool(bare) and _OUTRO.fullmatch(bare) is not None


def segment_kept(text: str, no_speech_prob: float, avg_logprob: float) -> bool:
    return not (
        no_speech_prob > NO_SPEECH_PROBABILITY
        or avg_logprob < MIN_AVG_LOGPROB
        or is_hallucinated(text)
    )


def recognized_text(segments: Iterable[Any], speech_seconds: float) -> str:
    """Text of confident segments; empty when VAD found too little speech to trust."""
    if speech_seconds < MIN_SPEECH_SECONDS:
        return ""
    return "".join(
        segment.text
        for segment in segments
        if segment_kept(segment.text, segment.no_speech_prob, segment.avg_logprob)
    ).strip()
