from __future__ import annotations

import asyncio

from qq_bridge.relay import Relay

from test_relay import (
    FakeMatrix,
    FakeQQ,
    ROOM,
    make_relay,
    text_event,
)


class EventLookupMatrix(FakeMatrix):
    def __init__(self) -> None:
        super().__init__()
        self.full_events: dict[str, dict] = {}

    async def event(self, room_id: str, event_id: str) -> dict:
        if event_id in self.full_events:
            return self.full_events[event_id]
        raise KeyError(event_id)


def _qq_multi_event(
    qq_id: str = "Q_MULTI",
    ref_idx: str = "REF_MULTI",
    group: str = "G",
) -> dict:
    return {
        "id": qq_id,
        "group_openid": group,
        "author": {"member_openid": "OID_1", "username": "千千结"},
        "content": "用例一枚",
        "attachments": [
            {
                "content_type": "image/png",
                "filename": "img1.png",
                "url": "https://cdn.example/img1.png",
            },
            {
                "content_type": "image/png",
                "filename": "img2.png",
                "url": "https://cdn.example/img2.png",
            },
        ],
        "message_scene": {"ext": [f"msg_idx={ref_idx}"]},
    }


def test_reply_to_secondary_event_of_multipart_qq_message_uses_native_reference(
    tmp_path, monkeypatch
):
    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    relay._incoming = ROOM
    sent_events: list[str] = []

    async def fake_send_attachment(room_id, ghost, attachment, *, reply_to=None, timeout=None):
        ev_id = f"$att_{len(sent_events)}"
        sent_events.append(ev_id)
        return ev_id

    monkeypatch.setattr(relay, "_send_attachment", fake_send_attachment)

    async def go():
        await relay.on_qq_event("GROUP_MESSAGE_CREATE", _qq_multi_event())
        assert len(sent_events) == 2
        second_image_event = sent_events[1]

        # Discord user replies to the second image (sent[2]) of the QQ message.
        reply_ev = {
            "room_id": ROOM,
            "sender": "@discord_800648:example.org",
            "type": "m.room.message",
            "event_id": "$disc_reply_img2",
            "content": {
                "msgtype": "m.text",
                "body": "！就是這本了！嘉靖的四聲篇海五音集韻合訂本",
                "m.relates_to": {"m.in_reply_to": {"event_id": second_image_event}},
            },
        }
        await relay.handle_matrix_event(reply_ev)
        job = relay._queue.get_nowait()
        assert job["reference"] == "REF_MULTI"
        assert await relay._send_text(job) is True

    asyncio.run(go())
    assert qq.sent == [
        ("G", "[D] Alice: ！就是這本了！嘉靖的四聲篇海五音集韻合訂本", "REF_MULTI")
    ]
    store.close()


def test_non_persona_reply_to_untracked_event_falls_back_to_quote_line(tmp_path):
    qq = FakeQQ()
    matrix = EventLookupMatrix()
    matrix.full_events["$old_img"] = {
        "event_id": "$old_img",
        "sender": "@qq_eaf81fd9:example.org",
        "content": {"msgtype": "m.text", "body": "用例一枚"},
    }
    matrix.names["@qq_eaf81fd9:example.org"] = "千千结"
    matrix.names["@discord_800648:example.org"] = "林氏"
    relay, store = make_relay(tmp_path, qq)
    relay.matrix = matrix

    async def go():
        reply_ev = {
            "room_id": ROOM,
            "sender": "@discord_800648:example.org",
            "type": "m.room.message",
            "event_id": "$disc_reply_old",
            "content": {
                "msgtype": "m.text",
                "body": "！就是這本了！",
                "m.relates_to": {"m.in_reply_to": {"event_id": "$old_img"}},
            },
        }
        await relay.handle_matrix_event(reply_ev)
        job = relay._queue.get_nowait()
        assert job["reference"] is None
        assert job["text"] == "> 千千结: 用例一枚\n[D] 林氏: ！就是這本了！"
        assert await relay._send_text(job) is True

    asyncio.run(go())
    assert qq.sent == [("G", "> 千千结: 用例一枚\n[D] 林氏: ！就是這本了！", None)]
    store.close()


def test_non_persona_reply_to_redacted_or_inflight_event_does_not_add_quote_line(tmp_path):
    qq = FakeQQ()
    matrix = EventLookupMatrix()
    matrix.full_events["$redacted_ev"] = {
        "event_id": "$redacted_ev",
        "sender": "@alice:example.org",
        "content": {"msgtype": "m.text", "body": "secret"},
    }
    matrix.full_events["$inflight_ev"] = {
        "event_id": "$inflight_ev",
        "sender": "@alice:example.org",
        "content": {"msgtype": "m.text", "body": "just sent"},
    }
    matrix.names["@alice:example.org"] = "Alice"
    matrix.names["@discord_800648:example.org"] = "林氏"
    relay, store = make_relay(tmp_path, qq)
    relay.matrix = matrix
    store.supersede("$redacted_ev", "redacted")
    relay._inflight_events["$inflight_ev"] = 1

    async def go():
        ev1 = text_event(
            sender="@discord_800648:example.org",
            body="reply to redacted",
            **{"m.relates_to": {"m.in_reply_to": {"event_id": "$redacted_ev"}}},
        ) | {"event_id": "$r1"}
        await relay.handle_matrix_event(ev1)
        job1 = relay._queue.get_nowait()
        assert job1["text"] == "[D] 林氏: reply to redacted"

        ev2 = text_event(
            sender="@discord_800648:example.org",
            body="reply to inflight",
            **{"m.relates_to": {"m.in_reply_to": {"event_id": "$inflight_ev"}}},
        ) | {"event_id": "$r2"}
        await relay.handle_matrix_event(ev2)
        job2 = relay._queue.get_nowait()
        assert job2["text"] == "[D] 林氏: reply to inflight"

    asyncio.run(go())
    store.close()


def test_forget_messages_also_clears_secondary_message_events(tmp_path):
    _, store = make_relay(tmp_path, FakeQQ())
    store.add_message("Q1", "G", ROOM, "$e0", "REF1", "qq")
    store.add_message_events("Q1", "G", ["$e1", "$e2"], "REF1", "qq")
    assert store.message_reference("$e1", "G") == "REF1"
    assert store.message_reference("$e2", "G") == "REF1"
    store.forget_messages(["Q1"])
    assert store.message_reference("$e0", "G") is None
    assert store.message_reference("$e1", "G") is None
    assert store.message_reference("$e2", "G") is None
    store.close()
