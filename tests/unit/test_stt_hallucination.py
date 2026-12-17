# ruff: noqa: RUF001
from __future__ import annotations

import pytest

from siro.services.audio.hallucination import is_hallucinated
from siro.services.audio.stt import _trusted_text


@pytest.mark.parametrize(
    "text",
    [
        "請不吝點贊 訂閱 轉發 打賞支持明鏡與點點欄目",
        "请不吝点赞 订阅 转发 打赏支持明镜与点点栏目",
        "字幕由Amara.org社群提供",
        "字幕by索兰娅",
        "中文字幕志願者 李宗盛",
        "優優獨播劇場——YoYo Television Series Exclusive",
        "謝謝大家收看!",
        "感谢观看",
        "請點贊訂閱我的頻道",
        "記得訂閱、點讚、分享",
    ],
)
def test_subtitle_credits_and_outros_are_dropped(text: str) -> None:
    assert is_hallucinated(text)


@pytest.mark.parametrize(
    "text",
    [
        "幫我看一下磁碟還剩多少空間",
        "謝謝你",
        "分享",
        "我想訂閱這個 YouTube 頻道的通知要怎麼設定",
        "和",
        "明鏡高懸是什麼意思",
        "幫我把字幕檔轉成 srt",
    ],
)
def test_ordinary_speech_is_kept(text: str) -> None:
    assert not is_hallucinated(text)


def _segment(text: str, no_speech: float = 0.05, logprob: float = -0.2) -> dict[str, object]:
    return {"text": text, "no_speech_prob": no_speech, "avg_logprob": logprob}


def test_groq_payload_keeps_only_trusted_segments() -> None:
    payload = {
        "text": "打開瀏覽器請不吝點贊 訂閱 轉發 打賞支持明鏡與點點欄目",
        "segments": [
            _segment("打開瀏覽器"),
            _segment("請不吝點贊 訂閱 轉發 打賞支持明鏡與點點欄目"),
            _segment("嗯", no_speech=0.9),
            _segment("啊啊", logprob=-1.4),
        ],
    }
    assert _trusted_text(payload) == "打開瀏覽器"


def test_groq_payload_without_segments_falls_back_to_text_filter() -> None:
    assert _trusted_text({"text": " 字幕由Amara.org社群提供 "}) == ""
    assert _trusted_text({"text": " 你好 "}) == "你好"


def test_song_credits_and_prompt_echo_are_invented_but_talk_about_songs_is_not() -> None:
    for text in (
        "詞曲 李宗盛",
        "詞曲李宗盛",
        "作詞：李宗盛 作曲：李宗盛",
        "以下是繁體中文的句子。",
    ):
        assert is_hallucinated(text), text
    for text in ("我喜歡李宗盛", "幫我放李宗盛的歌", "編曲很難", "這首詞曲都很好聽"):
        assert not is_hallucinated(text), text
