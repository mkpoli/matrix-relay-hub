"""WeCom gets a bot's welcome once and in Chinese."""

import asyncio
from types import SimpleNamespace

import pytest

from wecom_bridge import relay as relay_module

MARK = "io.github.mkpoli.fish_bot.welcome"


@pytest.mark.parametrize(("chinese", "arrives"), [("歡迎楊文錦老師！", ["歡迎楊文錦老師！"]), ("", [])])
def test_a_marked_welcome(monkeypatch, chinese, arrives):
    seen = []

    def noted(content):
        seen.append(content["body"])
        raise asyncio.CancelledError

    monkeypatch.setattr(relay_module, "strip_reply_fallback", lambda body: noted({"body": body}))
    fake = SimpleNamespace(
        cfg=SimpleNamespace(relay_reactions=True, rooms=(1,), can_send_to=lambda chat: True, ignore_notices=True),
        _ignored=lambda sender: False, _labels={"!r": "zh"}, _rooms={"!r": "zh"}, _room_chat_ids={"!r": "c"},
        store=SimpleNamespace(sent_count=lambda *a: 0, superseded=lambda *a: None),
    )
    event = {"type": "m.room.message", "room_id": "!r", "sender": "@fish:x", "event_id": "$1",
             "content": {"msgtype": "m.text", "body": "歡迎楊文錦老師！\nWelcome!", MARK: {"zh": chinese}}}
    try:
        asyncio.run(relay_module.Relay.handle_matrix_event(fake, event))
    except asyncio.CancelledError:
        pass
    assert seen == arrives
