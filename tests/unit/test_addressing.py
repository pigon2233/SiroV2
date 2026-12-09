# ruff: noqa: RUF001
from __future__ import annotations

import pytest

from siro.core.addressing import address_as, address_rule, owner_name


def test_unset_name_keeps_historical_wording() -> None:
    assert owner_name({}) == ""
    assert address_as({}) == "主人"
    assert address_rule({}) == ""


@pytest.mark.parametrize("bad", ["", "   ", "a" * 21, "庫洛\n米"])
def test_unusable_names_are_ignored(bad: str) -> None:
    assert owner_name({"SIRO_OWNER_NAME": bad}) == ""


def test_name_becomes_the_only_form_of_address() -> None:
    env = {"SIRO_OWNER_NAME": " 庫洛米 "}
    assert owner_name(env) == "庫洛米"
    assert address_as(env) == "庫洛米"
    rule = address_rule(env)
    assert "叫「庫洛米」" in rule and "不要叫「主人」" in rule


def test_shared_persona_and_telegram_refusal_use_the_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from siro.core.memory import _address_line
    from siro.services.remote.telegram import REFUSAL, refusal

    monkeypatch.delenv("SIRO_OWNER_NAME", raising=False)
    assert _address_line() == ""
    assert refusal() == REFUSAL
    monkeypatch.setenv("SIRO_OWNER_NAME", "庫洛米")
    assert "庫洛米" in _address_line()
    assert refusal() == "抱歉，我只跟庫洛米聊天。"
