"""Routing decision logs and follow-up labels."""

from __future__ import annotations

from siro.eventlog.routing import classify_followup, utterance_features


def test_followup_labels() -> None:
    assert classify_followup("") == "silence"
    assert classify_followup("不對，不是這樣") == "correction"  # noqa: RUF001
    assert classify_followup("請再說一次") == "repeat"
    assert classify_followup("謝謝") == "thanks"
    assert classify_followup("今天天氣如何") == "other"


def test_utterance_features_mark_reason_and_length() -> None:
    chat = utterance_features("你好")
    reason = utterance_features("請幫我 debug 這段 python")
    assert len(chat) == 16
    assert reason[1] == 1.0
    assert chat[1] == 0.0
