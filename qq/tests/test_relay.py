import asyncio
import dataclasses
from pathlib import Path

import pytest

from qq_bridge.config import Config, MatrixConfig, OGConfig, QQConfig, RoomConfig
from qq_bridge.formatting import chunk
from qq_bridge.qq import QQError
from qq_bridge.relay import Relay
from qq_bridge.store import Store

ROOM = "!room:example.org"
OTHER = "!other:example.org"


class FakeQQ:
    def __init__(self):
        self.sent = []
        self.media = []
        self.uploads = []
        self.media_contents = []
        self.media_references = []
        self.order = []
        self.text_replies = []
        self.media_replies = []
        self.deleted = []
        self.delete_error = None

    async def send_group_text(
        self, group, content, *, reference=None, msg_id=None, msg_seq=1
    ):
        self.sent.append((group, content, reference))
        self.order.append(("text", content, reference))
        self.text_replies.append((msg_id, msg_seq))
        return {
            "id": f"Q{len(self.sent)}",
            "ext_info": {"ref_idx": f"REF{len(self.sent)}"},
        }

    async def upload_group_media(self, group, data, filename, file_type):
        self.uploads.append((group, filename, file_type))
        return "FILEINFO"

    async def send_group_media(
        self, group, file_info, *, content=None, reference=None, msg_id=None, msg_seq=1
    ):
        self.media.append((group, file_info))
        self.media_contents.append(content)
        self.media_references.append(reference)
        self.order.append(("media", file_info, content, reference))
        self.media_replies.append((msg_id, msg_seq))
        return {"id": "QM"}

    async def delete_group_message(self, group, message_id):
        if self.delete_error:
            raise self.delete_error
        self.deleted.append(message_id)


class FakeResponse:
    headers = {"content-type": "image/png"}

    def __init__(self, status=200):
        self.status = status

    async def read(self):
        return b"image"

    async def text(self):
        return ""

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class FakeSession:
    def __init__(self, status=200):
        self.status = status

    def get(self, url, **kwargs):
        return FakeResponse(self.status)


class FakeMatrix:
    session = object()

    def __init__(self):
        self.sent = []
        self.stickers = []
        self.uploaded = []
        self.session = FakeSession()
        self.authors = dict(self.authors)
        self.names = {}
        self.members_joined = {}
        self.joined_members_calls = 0

    authors = {"$orig": "@alice:example.org", "$pic": "@alice:example.org", "$long": "@alice:example.org"}

    async def event(self, room_id, event_id, user_id=None):
        author = self.authors.get(event_id)
        return {"event_id": event_id, "sender": author} if author else None

    async def member(self, room_id, user_id):
        return {"displayname": self.names.get(user_id, "Alice")}

    async def joined_members(self, room_id):
        self.joined_members_calls += 1
        return dict(self.members_joined)

    async def register_user(self, localpart, displayname):
        return f"@{localpart}:example.org"

    async def set_displayname(self, user_id, displayname):
        return None

    async def send_message(self, room_id, user_id, content):
        self.sent.append((room_id, user_id, content))
        return f"$m{len(self.sent)}"

    async def send_sticker(self, room_id, user_id, content):
        self.stickers.append((room_id, user_id, content))
        return f"$s{len(self.stickers)}"

    async def join(self, room_id, user_id):
        pass

    async def download(self, url, max_bytes=None):
        return b"image"

    async def register_user(self, localpart, displayname):
        return f"@{localpart}:example.org"

    async def set_displayname(self, user_id, displayname):
        pass

    async def set_avatar(self, user_id, avatar_url):
        pass

    async def upload(self, data, content_type, filename, user_id, *, content_length=None):
        self.uploaded.append((data, content_type, filename, user_id))
        return "mxc://example.org/upload"


def make_relay(
    tmp_path, qq, rooms=None, *, relay_reactions=True, twitter=True, og_cfg=None
):
    rooms = rooms or (RoomConfig(alias="#in:example.org", label="in"),)
    cfg = Config(
        matrix=MatrixConfig(
            homeserver="http://hs",
            domain="example.org",
            as_token="as",
            hs_token="hs",
            bot_mxid="@qqbot:example.org",
        ),
        qq=QQConfig(app_id="", app_secret="", group="G", incoming="#in:example.org"),
        rooms=rooms,
        ignore_senders=(),
        ignore_notices=True,
        state_path=tmp_path / "state.sqlite3",
        relay_reactions=relay_reactions,
        twitter=twitter,
        og=og_cfg if og_cfg is not None else OGConfig(),
    )
    store = Store(cfg.state_path)
    relay = Relay(cfg, store, FakeMatrix(), qq)
    relay._labels = {ROOM: rooms[0].label}
    if len(rooms) > 1:
        relay._labels[OTHER] = rooms[-1].label
    return relay, store


def text_event(body="hello", sender="@alice:example.org", **extra):
    content = {"msgtype": "m.text", "body": body, **extra}
    return {
        "room_id": ROOM,
        "sender": sender,
        "type": "m.room.message",
        "event_id": "$e",
        "content": content,
    }


def reaction_event(
    target="$orig",
    key="👍",
    *,
    event_id="$react",
    sender="@alice:example.org",
    room_id=ROOM,
    **extra_content,
):
    return {
        "room_id": room_id,
        "sender": sender,
        "type": "m.reaction",
        "event_id": event_id,
        "content": {
            "m.relates_to": {
                "rel_type": "m.annotation",
                "event_id": target,
                "key": key,
            },
            **extra_content,
        },
    }


def test_text_is_queued_with_label(tmp_path):
    relay, store = make_relay(
        tmp_path,
        FakeQQ(),
        rooms=(
            RoomConfig(alias="#in:example.org", label="in"),
            RoomConfig(alias="#two:example.org", label="two"),
        ),
    )
    asyncio.run(relay.handle_matrix_event(text_event()))
    job = relay._queue.get_nowait()
    assert job["text"] == "[M] [in] Alice: hello"
    assert job["group"] == "G"
    assert job["event_id"] == "$e"
    store.close()


def test_a_message_that_is_all_quote_reaches_qq(tmp_path):
    relay, store = make_relay(tmp_path, FakeQQ())
    body = "> 자음\n> \n> ㄱ  1획\n> ㅋ  2획  *ㄱ에 1획을 더한 글자\n"
    asyncio.run(relay.handle_matrix_event(text_event(body, format="org.matrix.custom.html",
                                                     formatted_body="<blockquote><p>자음</p></blockquote>")))
    assert relay._queue.get_nowait()["text"].startswith("[M] Alice: > 자음")
    store.close()


def test_single_room_has_no_label(tmp_path):
    relay, store = make_relay(tmp_path, FakeQQ())
    asyncio.run(relay.handle_matrix_event(text_event()))
    assert relay._queue.get_nowait()["text"] == "[M] Alice: hello"
    store.close()


def test_each_network_gets_its_tag(tmp_path):
    relay, store = make_relay(
        tmp_path,
        FakeQQ(),
        rooms=(
            RoomConfig(alias="#in:example.org", label="in"),
            RoomConfig(alias="#two:example.org", label="two"),
        ),
    )
    for sender, tag in (
        ("@discord_123:example.org", "D"),
        ("@telegram_123:example.org", "T"),
        ("@irc_alice:example.org", "I"),
        ("@alice:example.org", "M"),
    ):
        asyncio.run(relay.handle_matrix_event(text_event(sender=sender)))
        assert relay._queue.get_nowait()["text"] == f"[{tag}] [in] Alice: hello"
    store.close()


def test_join_emote_says_which_network(tmp_path):
    relay, store = make_relay(tmp_path, FakeQQ())
    asyncio.run(
        relay.handle_matrix_event(
            text_event(
                body="joined the server",
                sender="@discord_9:example.org",
                msgtype="m.emote",
            )
        )
    )
    assert relay._queue.get_nowait()["text"] == "[D] * Alice joined the server"
    store.close()


def edit_event(body="fixed", target="$orig", msgtype="m.text", event_id="$edit"):
    event = text_event(
        body=f"* {body}",
        **{
            "m.new_content": {"body": body, "msgtype": msgtype},
            "m.relates_to": {"rel_type": "m.replace", "event_id": target},
        },
    )
    event["event_id"] = event_id
    return event


def run_edit(relay):
    job = relay._queue.get_nowait()
    assert job["kind"] == "edit"
    asyncio.run(relay._send_edit(job))
    return job


def test_an_edit_recalls_the_qq_copy_and_sends_the_new_text(tmp_path):
    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    store.add_message("Q1", "G", ROOM, "$orig", "REF1", "matrix")
    store.add_message("Q2", "G", ROOM, "$orig", "REF2", "matrix")
    asyncio.run(relay.handle_matrix_event(edit_event()))
    run_edit(relay)
    assert qq.deleted == ["Q1", "Q2"]
    assert qq.sent[-1][1] == "[M] Alice: fixed"
    assert [row["qq_id"] for row in store.qq_messages_for_event("$orig")] == ["Q1"]
    asyncio.run(relay.handle_matrix_event(edit_event()))
    assert relay._queue.empty(), "a redelivered edit is not sent twice"
    asyncio.run(relay.handle_matrix_event(text_event("old text") | {"event_id": "$orig"}))
    assert relay._queue.empty(), "the original's old text is never sent again"
    store.close()


def test_a_quiet_edit_by_our_own_bot_leaves_qq_alone(tmp_path):
    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    store.add_message("Q1", "G", ROOM, "$orig", "REF1", "matrix")
    event = edit_event()
    event["content"]["org.glyphatlas.quiet_edit"] = True
    relay.cfg = dataclasses.replace(relay.cfg, bots=(event["sender"],))
    asyncio.run(relay.handle_matrix_event(event))
    assert relay._queue.empty() and qq.deleted == [] and qq.sent == []
    assert [row["qq_id"] for row in store.qq_messages_for_event("$orig")] == ["Q1"], "an answer on QQ still finds the post"
    asyncio.run(relay.handle_matrix_event(edit_event("v2", event_id="$edit2")))
    run_edit(relay)
    assert qq.deleted == ["Q1"] and qq.sent[-1][1] == "[M] Alice: v2", "a later edit without the mark goes to QQ"
    store.close()


def test_the_quiet_mark_of_anybody_else_changes_nothing(tmp_path):
    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    store.add_message("Q1", "G", ROOM, "$orig", "REF1", "matrix")
    event = edit_event()
    event["content"]["org.glyphatlas.quiet_edit"] = True
    asyncio.run(relay.handle_matrix_event(event))
    run_edit(relay)
    assert qq.deleted == ["Q1"] and qq.sent[-1][1] == "[M] Alice: fixed"
    store.close()


def test_a_second_edit_replaces_the_first(tmp_path):
    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    store.add_message("Q0", "G", ROOM, "$orig", "REF0", "matrix")
    asyncio.run(relay.handle_matrix_event(edit_event("v1")))
    asyncio.run(relay.handle_matrix_event(edit_event("v2", event_id="$edit2")))
    run_edit(relay)
    run_edit(relay)
    assert qq.deleted == ["Q0", "Q1"] and qq.sent[-1][1] == "[M] Alice: v2"
    store.close()


def test_an_edit_qq_will_not_recall_is_marked(tmp_path):
    qq = FakeQQ()
    qq.delete_error = QQError(40054005, "too old")
    relay, store = make_relay(tmp_path, qq)
    store.add_message("QOLD", "G", ROOM, "$orig", "REFOLD", "matrix")
    asyncio.run(relay.handle_matrix_event(edit_event()))
    run_edit(relay)
    assert qq.sent[-1][1] == "[M] Alice ✎: fixed"
    assert {row["qq_id"] for row in store.qq_messages_for_event("$orig")} == {"QOLD", "Q1"}, "the old copy is still on QQ"
    store.close()


def test_a_recall_that_may_pass_later_keeps_the_edit(tmp_path):
    qq = FakeQQ()
    qq.delete_error = QQError(429, "slow down", status=429)
    relay, store = make_relay(tmp_path, qq)
    store.add_message("Q1", "G", ROOM, "$orig", "REF1", "matrix")
    asyncio.run(relay.handle_matrix_event(edit_event()))
    job = run_edit(relay)
    assert qq.sent == [] and not store.edit_done("$edit")
    store.close()


def test_an_edit_by_someone_else_is_ignored(tmp_path):
    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    store.add_message("Q1", "G", ROOM, "$orig", "REF1", "matrix")
    event = edit_event()
    event["sender"] = "@mallory:example.org"
    asyncio.run(relay.handle_matrix_event(event))
    assert relay._queue.empty() and qq.deleted == []
    store.close()


def test_an_edit_of_something_qq_never_got_is_ignored(tmp_path):
    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    asyncio.run(relay.handle_matrix_event(edit_event()))
    store.add_message("Q1", "G", ROOM, "$pic", "REF1", "matrix")
    asyncio.run(relay.handle_matrix_event(edit_event(target="$pic", msgtype="m.image", event_id="$e2")))
    assert relay._queue.empty() and qq.deleted == []
    store.close()


def test_own_and_ghost_senders_are_ignored(tmp_path):
    relay, store = make_relay(tmp_path, FakeQQ())
    for sender in ("@qqbot:example.org", "@qq_abc:example.org"):
        event = text_event()
        event["sender"] = sender
        asyncio.run(relay.handle_matrix_event(event))
    assert relay._queue.empty()
    store.close()


def test_unmirrored_room_is_ignored(tmp_path):
    relay, store = make_relay(tmp_path, FakeQQ())
    event = text_event()
    event["room_id"] = OTHER
    asyncio.run(relay.handle_matrix_event(event))
    assert relay._queue.empty()
    store.close()


def test_reply_uses_the_stored_reference(tmp_path):
    relay, store = make_relay(tmp_path, FakeQQ())
    store.add_message("Q9", "G", ROOM, "$orig", "REF9", "matrix")
    event = text_event(**{"m.relates_to": {"m.in_reply_to": {"event_id": "$orig"}}})
    asyncio.run(relay.handle_matrix_event(event))
    assert relay._queue.get_nowait()["reference"] == "REF9"
    store.close()


def test_media_is_queued(tmp_path):
    relay, store = make_relay(tmp_path, FakeQQ())
    event = {
        "room_id": ROOM,
        "sender": "@alice:example.org",
        "type": "m.room.message",
        "event_id": "$img",
        "content": {
            "msgtype": "m.image",
            "body": "photo.png",
            "url": "mxc://example.org/photo",
        },
    }
    asyncio.run(relay.handle_matrix_event(event))
    job = relay._queue.get_nowait()
    assert job["kind"] == "media"
    assert relay._images.get_nowait() is job
    assert relay._videos.empty()
    assert job["content"]["url"] == "mxc://example.org/photo"
    store.close()


def test_matrix_sticker_is_sent_as_an_image(tmp_path):
    relay, store = make_relay(tmp_path, FakeQQ())
    event = {
        "room_id": ROOM,
        "sender": "@alice:example.org",
        "type": "m.sticker",
        "event_id": "$sticker",
        "content": {
            "body": "开心",
            "url": "mxc://example.org/sticker",
            "info": {"mimetype": "image/png", "w": 128, "h": 128},
        },
    }
    asyncio.run(relay.handle_matrix_event(event))
    job = relay._queue.get_nowait()
    assert job["kind"] == "media"
    assert relay._images.get_nowait() is job
    assert job["content"]["msgtype"] == "m.image"
    assert job["content"]["url"] == "mxc://example.org/sticker"
    store.close()


def test_video_sticker_takes_the_video_lane(tmp_path):
    relay, store = make_relay(tmp_path, FakeQQ())
    event = {
        "room_id": ROOM,
        "sender": "@telegram_99:example.org",
        "type": "m.sticker",
        "event_id": "$vsticker",
        "content": {
            "body": "wave",
            "url": "mxc://example.org/wave",
            "info": {"mimetype": "video/webm"},
        },
    }
    asyncio.run(relay.handle_matrix_event(event))
    job = relay._queue.get_nowait()
    assert relay._videos.get_nowait() is job
    assert job["content"]["msgtype"] == "m.video"
    store.close()


def test_sticker_without_url_becomes_a_label(tmp_path):
    relay, store = make_relay(tmp_path, FakeQQ())
    event = {
        "room_id": ROOM,
        "sender": "@discord_9:example.org",
        "type": "m.sticker",
        "event_id": "$lottie_missing",
        "content": {
            "body": "👋",
            "info": {"mimetype": "application/json", "w": 160, "h": 160},
        },
    }
    asyncio.run(relay.handle_matrix_event(event))
    job = relay._queue.get_nowait()
    assert job["kind"] == "text"
    assert job["text"] == "[D] Alice: 👋"
    assert relay._images.empty() and relay._videos.empty()
    store.close()


def test_lottie_json_sticker_becomes_a_label(tmp_path):
    relay, store = make_relay(tmp_path, FakeQQ())
    event = {
        "room_id": ROOM,
        "sender": "@discord_9:example.org",
        "type": "m.sticker",
        "event_id": "$lottie_json",
        "content": {
            "body": "👋",
            "url": "mxc://example.org/wave.json",
            "info": {"mimetype": "application/json", "w": 160, "h": 160},
        },
    }
    asyncio.run(relay.handle_matrix_event(event))
    job = relay._queue.get_nowait()
    assert job["kind"] == "text"
    assert job["text"] == "[D] Alice: 👋"
    assert relay._images.empty() and relay._videos.empty()
    store.close()


def test_unreadable_sticker_falls_back_to_its_name(tmp_path):
    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)

    async def go():
        relay._enqueue_media(
            {
                "kind": "media",
                "group": "G",
                "room": ROOM,
                "event_id": "$bad_sticker",
                "sender": "@discord_9:example.org",
                "content": {"msgtype": "m.image", "body": "👋", "url": "mxc://x/y"},
                "sticker": True,
            }
        )
        job = relay._queue.get_nowait()
        relay._images.get_nowait()
        job["ready"].set_result("not accepted by QQ")
        await relay._send_media(job)

    asyncio.run(go())
    assert qq.sent[-1][1] == "[D] Alice: 👋"
    store.close()


@pytest.mark.parametrize("name", ["shocked, two exclamation marks", "Wave", "", "x" * 3000])
def test_a_lost_sticker_never_becomes_a_description(tmp_path, caplog, name):
    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)

    async def go():
        relay._enqueue_media(
            {
                "kind": "media", "group": "G", "room": ROOM, "event_id": "$lost", "sender": "@discord_9:example.org",
                "content": {"msgtype": "m.image", "body": name, "url": "mxc://x/y"}, "sticker": True,
            }
        )
        job = relay._queue.get_nowait()
        relay._images.get_nowait()
        job["ready"].set_result("not accepted by QQ")
        await relay._send_media(job)

    asyncio.run(go())
    assert qq.sent == [] and "$lost was not sent to QQ: not accepted by QQ" in caplog.text
    store.close()


def test_redaction_deletes_the_qq_copy(tmp_path):
    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    store.add_message("Q9", "G", ROOM, "$orig", "REF9", "matrix")
    event = {
        "room_id": ROOM,
        "sender": "@alice:example.org",
        "type": "m.room.redaction",
        "redacts": "$orig",
        "content": {},
    }
    asyncio.run(relay.handle_matrix_event(event))
    assert qq.deleted == ["Q9"]
    store.close()


def test_redaction_recalls_every_part_of_a_long_text(tmp_path):
    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    for part in ("Q1", "Q2", "Q3"):
        store.add_message(part, "G", ROOM, "$long", None, "matrix")
    event = {"room_id": ROOM, "sender": "@alice:example.org", "type": "m.room.redaction",
             "redacts": "$long", "content": {}}
    asyncio.run(relay.handle_matrix_event(event))
    assert qq.deleted == ["Q1", "Q2", "Q3"]
    asyncio.run(relay.handle_matrix_event(text_event("redacted text") | {"event_id": "$long"}))
    assert relay._queue.empty(), "a retry of the redacted original sends nothing"
    store.close()


def test_send_records_the_message_and_skips_repeats(tmp_path):
    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    job = {
        "kind": "text",
        "group": "G",
        "room": ROOM,
        "event_id": "$e",
        "text": "Alice: hello",
        "reference": None,
    }
    asyncio.run(relay._send_text(job))
    assert qq.sent == [("G", "Alice: hello", None)]
    assert store.qq_for_event("$e")["qq_id"] == "Q1"
    asyncio.run(relay.handle_matrix_event(text_event()))
    assert relay._queue.empty()
    store.close()



def _run_media(relay, content, prepared, qq=None):
    """Queue one media event, settle its preparation, and send it."""

    async def go():
        relay._enqueue_media(
            {
                "kind": "media",
                "group": "G",
                "room": ROOM,
                "event_id": "$img",
                "sender": "@alice:example.org",
                "content": content,
            }
        )
        job = relay._queue.get_nowait()
        lane = relay._videos if content.get("msgtype") == "m.video" else relay._images
        lane.get_nowait()
        job["ready"].set_result(prepared)
        await relay._send_media(job)
        assert job["sent"].is_set()

    asyncio.run(go())


def test_media_that_cannot_fit_becomes_a_notice(tmp_path):
    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    relay.matrix = FakeMatrix()
    _run_media(relay, {"msgtype": "m.video", "url": "mxc://x/y"}, "too long for QQ")
    assert qq.sent[-1][1] == "[M] Alice: [video too long for QQ]"
    store.close()


def test_media_carries_its_sender_in_content(tmp_path):
    from qq_bridge.fit import QQ_AUDIO, QQ_IMAGE, Prepared

    qq = FakeQQ()
    relay, store = make_relay(
        tmp_path,
        qq,
        rooms=(
            RoomConfig(alias="#in:example.org", label="in"),
            RoomConfig(alias="#two:example.org", label="two"),
        ),
    )

    async def go():
        for sender, prepared in (
            ("@discord_9:example.org", Prepared(b"img", "a.png", QQ_IMAGE)),
            ("@alice:example.org", Prepared(b"aud", "a.silk", QQ_AUDIO)),
        ):
            relay._enqueue_media(
                {
                    "kind": "media",
                    "group": "G",
                    "room": ROOM,
                    "event_id": "$m",
                    "sender": sender,
                    "content": {"msgtype": "m.image", "url": "mxc://x/y"},
                }
            )
            job = relay._queue.get_nowait()
            relay._images.get_nowait()
            job["ready"].set_result(prepared)
            await relay._send_media(job)

    asyncio.run(go())
    assert qq.order == [
        ("text", "[D] [in] Alice:", None),
        ("media", "FILEINFO", None, None),
        ("text", "[M] [in] Alice:", None),
        ("media", "FILEINFO", None, None),
    ]
    store.close()


def test_media_still_sends_when_label_text_is_refused(tmp_path):
    from qq_bridge.fit import QQ_IMAGE, Prepared

    class LabelRefusingQQ(FakeQQ):
        async def send_group_text(
            self, group, content, *, reference=None, msg_id=None, msg_seq=1
        ):
            raise QQError(304003, "URL not allowed", status=400)

    qq = LabelRefusingQQ()
    relay, store = make_relay(tmp_path, qq)
    _run_media(
        relay,
        {"msgtype": "m.image", "url": "mxc://x/y"},
        Prepared(b"img", "a.png", QQ_IMAGE),
    )
    assert qq.media == [("G", "FILEINFO")]
    assert qq.media_contents == [None]
    assert store.qq_for_event("$img")["qq_id"] == "QM"
    store.close()


def test_format_refusal_after_label_reencodes_without_repeating_label(tmp_path):
    from qq_bridge.fit import QQ_IMAGE, Prepared

    class FormatRefusingMediaQQ(FakeQQ):
        def __init__(self):
            super().__init__()
            self.send_attempts = 0

        async def upload_group_media(self, group, data, filename, file_type):
            self.uploads.append((group, filename, file_type))
            return f"FILE:{filename}"

        async def send_group_media(
            self, group, file_info, *, content=None, reference=None, msg_id=None, msg_seq=1
        ):
            self.send_attempts += 1
            if self.send_attempts == 1:
                raise QQError(40034002, "富媒体文件格式不支持", status=400)
            return await super().send_group_media(
                group, file_info, content=content, reference=reference, msg_id=msg_id, msg_seq=msg_seq
            )

    qq = FormatRefusingMediaQQ()
    relay, store = make_relay(tmp_path, qq)
    reencoded: list[bool] = []

    async def fake_prepare(job):
        reencoded.append(bool(job.get("force")))
        return Prepared(b"jpg", "a.jpg", QQ_IMAGE)

    relay._prepare_media = fake_prepare

    async def go():
        relay._enqueue_media(
            {
                "kind": "media",
                "group": "G",
                "room": ROOM,
                "event_id": "$img",
                "sender": "@alice:example.org",
                "content": {"msgtype": "m.image", "url": "mxc://x/y"},
            }
        )
        job = relay._queue.get_nowait()
        relay._images.get_nowait()
        job["ready"].set_result(Prepared(b"img", "a.webp", QQ_IMAGE))
        await relay._send_media(job)
        assert relay._queue.empty()

    asyncio.run(go())
    assert reencoded == [True]
    assert qq.order == [
        ("text", "[M] Alice:", None),
        ("media", "FILE:a.jpg", None, None),
    ]
    store.close()


def test_welcome_sticker_reply_names_greeted_user_and_quotes_join(tmp_path):
    from qq_bridge.fit import QQ_IMAGE, Prepared

    qq = FakeQQ()
    relay, store = make_relay(
        tmp_path,
        qq,
        rooms=(
            RoomConfig(alias="#welcome:example.org", label="歡迎"),
            RoomConfig(alias="#two:example.org", label="two"),
        ),
    )
    relay.matrix.authors["$join"] = "@discord_2:example.org"
    relay.matrix.names = {
        "@discord_1:example.org": "mkpoli",
        "@discord_2:example.org": "ItMarki",
    }
    store.add_message("QJ", "G", ROOM, "$join", "REFJOIN", "matrix")

    event = {
        "room_id": ROOM,
        "sender": "@discord_1:example.org",
        "type": "m.sticker",
        "event_id": "$wave",
        "content": {
            "body": "👋",
            "url": "mxc://example.org/wave",
            "info": {"mimetype": "image/webp"},
            "m.relates_to": {"m.in_reply_to": {"event_id": "$join"}},
        },
    }

    async def go():
        await relay.handle_matrix_event(event)
        job = relay._queue.get_nowait()
        relay._images.get_nowait()
        job["ready"].set_result(Prepared(b"gif", "wave.gif", QQ_IMAGE))
        await relay._send_media(job)

    asyncio.run(go())
    assert qq.order == [
        ("text", "[D] [歡迎] mkpoli → ItMarki:", "REFJOIN"),
        ("media", "FILEINFO", None, None),
    ]
    store.close()


def test_sticker_reply_still_names_target_without_stored_qq_reference(tmp_path):
    from qq_bridge.fit import QQ_IMAGE, Prepared

    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    relay.matrix.authors["$join"] = "@discord_2:example.org"
    relay.matrix.names = {
        "@discord_1:example.org": "mkpoli",
        "@discord_2:example.org": "ItMarki",
    }

    event = {
        "room_id": ROOM,
        "sender": "@discord_1:example.org",
        "type": "m.sticker",
        "event_id": "$wave",
        "content": {
            "body": "👋",
            "url": "mxc://example.org/wave",
            "info": {"mimetype": "image/webp"},
            "m.relates_to": {"m.in_reply_to": {"event_id": "$join"}},
        },
    }

    async def go():
        await relay.handle_matrix_event(event)
        job = relay._queue.get_nowait()
        relay._images.get_nowait()
        job["ready"].set_result(Prepared(b"gif", "wave.gif", QQ_IMAGE))
        await relay._send_media(job)

    asyncio.run(go())
    assert qq.order == [
        ("text", "[D] mkpoli → ItMarki:", None),
        ("media", "FILEINFO", None, None),
    ]
    store.close()


def test_sticker_reply_resolves_reference_after_target_is_sent(tmp_path):
    from qq_bridge.fit import QQ_IMAGE, Prepared

    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    relay.matrix.authors["$join"] = "@discord_2:example.org"
    relay.matrix.names = {
        "@discord_1:example.org": "mkpoli",
        "@discord_2:example.org": "ItMarki",
    }

    event = {
        "room_id": ROOM,
        "sender": "@discord_1:example.org",
        "type": "m.sticker",
        "event_id": "$wave",
        "content": {
            "body": "👋",
            "url": "mxc://example.org/wave",
            "info": {"mimetype": "image/webp"},
            "m.relates_to": {"m.in_reply_to": {"event_id": "$join"}},
        },
    }

    async def go():
        await relay.handle_matrix_event(event)
        job = relay._queue.get_nowait()
        relay._images.get_nowait()
        # Simulate the preceding join message finishing delivery before the sticker sends.
        store.add_message("QJ", "G", ROOM, "$join", "REFJOIN", "matrix")
        job["ready"].set_result(Prepared(b"gif", "wave.gif", QQ_IMAGE))
        await relay._send_media(job)

    asyncio.run(go())
    assert qq.order == [
        ("text", "[D] mkpoli → ItMarki:", "REFJOIN"),
        ("media", "FILEINFO", None, None),
    ]
    store.close()


def test_sticker_falls_back_to_single_mention_when_reply_target_unavailable(tmp_path):
    from qq_bridge.fit import QQ_IMAGE, Prepared

    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    relay.matrix.names = {
        "@discord_1:example.org": "mkpoli",
        "@discord_2:example.org": "ItMarki",
    }

    event = {
        "room_id": ROOM,
        "sender": "@discord_1:example.org",
        "type": "m.sticker",
        "event_id": "$wave",
        "content": {
            "body": "👋",
            "url": "mxc://example.org/wave",
            "info": {"mimetype": "image/webp"},
            "m.mentions": {"user_ids": ["@discord_2:example.org"]},
        },
    }

    async def go():
        await relay.handle_matrix_event(event)
        job = relay._queue.get_nowait()
        relay._images.get_nowait()
        job["ready"].set_result(Prepared(b"gif", "wave.gif", QQ_IMAGE))
        await relay._send_media(job)

    asyncio.run(go())
    assert qq.order == [
        ("text", "[D] mkpoli → ItMarki:", None),
        ("media", "FILEINFO", None, None),
    ]
    store.close()


def test_media_self_reply_keeps_reference_without_duplicating_sender_name(tmp_path):
    from qq_bridge.fit import QQ_IMAGE, Prepared

    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    relay.matrix.authors["$self"] = "@discord_1:example.org"
    relay.matrix.names = {"@discord_1:example.org": "mkpoli"}
    store.add_message("QS", "G", ROOM, "$self", "REFSELF", "matrix")

    event = {
        "room_id": ROOM,
        "sender": "@discord_1:example.org",
        "type": "m.sticker",
        "event_id": "$wave_self",
        "content": {
            "body": "👋",
            "url": "mxc://example.org/wave",
            "info": {"mimetype": "image/webp"},
            "m.relates_to": {"m.in_reply_to": {"event_id": "$self"}},
            "m.mentions": {"user_ids": ["@discord_2:example.org"]},
        },
    }

    async def go():
        await relay.handle_matrix_event(event)
        job = relay._queue.get_nowait()
        relay._images.get_nowait()
        job["ready"].set_result(Prepared(b"gif", "wave.gif", QQ_IMAGE))
        await relay._send_media(job)

    asyncio.run(go())
    assert qq.order == [
        ("text", "[D] mkpoli:", "REFSELF"),
        ("media", "FILEINFO", None, None),
    ]
    store.close()


def test_sticker_text_and_unfit_fallbacks_preserve_reply_target_and_reference(tmp_path):
    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    relay.matrix.authors["$join"] = "@discord_2:example.org"
    relay.matrix.names = {
        "@discord_1:example.org": "mkpoli",
        "@discord_2:example.org": "ItMarki",
    }
    store.add_message("QJ", "G", ROOM, "$join", "REFJOIN", "matrix")

    unconverted = {
        "room_id": ROOM,
        "sender": "@discord_1:example.org",
        "type": "m.sticker",
        "event_id": "$lottie",
        "content": {
            "body": "👋",
            "info": {"mimetype": "application/json"},
            "m.relates_to": {"m.in_reply_to": {"event_id": "$join"}},
        },
    }
    asyncio.run(relay.handle_matrix_event(unconverted))
    job = relay._queue.get_nowait()
    assert job["text"] == "[D] mkpoli → ItMarki: 👋"
    assert job["reference"] == "REFJOIN"

    unfit = {
        "room_id": ROOM,
        "sender": "@discord_1:example.org",
        "type": "m.sticker",
        "event_id": "$unfit",
        "content": {
            "body": "👋",
            "url": "mxc://example.org/wave",
            "info": {"mimetype": "image/webp"},
            "m.relates_to": {"m.in_reply_to": {"event_id": "$join"}},
        },
    }

    async def go():
        await relay.handle_matrix_event(unfit)
        media_job = relay._queue.get_nowait()
        relay._images.get_nowait()
        media_job["ready"].set_result("not accepted by QQ")
        await relay._send_media(media_job)

    asyncio.run(go())
    assert qq.sent[-1] == ("G", "[D] mkpoli → ItMarki: 👋", "REFJOIN")
    store.close()


def test_media_label_retries_unquoted_when_qq_refuses_reference(
    tmp_path,
):
    from qq_bridge.fit import QQ_IMAGE, Prepared

    class ReferenceRefusingQQ(FakeQQ):
        def __init__(self):
            super().__init__()
            self.attempts = []

        async def send_group_text(
            self, group, content, *, reference=None, msg_id=None, msg_seq=1
        ):
            self.attempts.append((content, reference))
            if reference:
                raise QQError(400, "message_reference not supported", status=400)
            return await super().send_group_text(
                group,
                content,
                reference=reference,
                msg_id=msg_id,
                msg_seq=msg_seq,
            )

    qq = ReferenceRefusingQQ()
    relay, store = make_relay(tmp_path, qq)
    relay.matrix.authors["$join"] = "@discord_2:example.org"
    relay.matrix.names = {
        "@discord_1:example.org": "mkpoli",
        "@discord_2:example.org": "ItMarki",
    }
    store.add_message("QJ", "G", ROOM, "$join", "REFJOIN", "matrix")

    event = {
        "room_id": ROOM,
        "sender": "@discord_1:example.org",
        "type": "m.sticker",
        "event_id": "$wave",
        "content": {
            "body": "👋",
            "url": "mxc://example.org/wave",
            "info": {"mimetype": "image/webp"},
            "m.relates_to": {"m.in_reply_to": {"event_id": "$join"}},
        },
    }

    async def go():
        await relay.handle_matrix_event(event)
        job = relay._queue.get_nowait()
        relay._images.get_nowait()
        job["ready"].set_result(Prepared(b"gif", "wave.gif", QQ_IMAGE))
        await relay._send_media(job)

    asyncio.run(go())
    assert qq.attempts == [
        ("[D] mkpoli → ItMarki:", "REFJOIN"),
        ("[D] mkpoli → ItMarki:", None),
    ]
    assert qq.order == [
        ("text", "[D] mkpoli → ItMarki:", None),
        ("media", "FILEINFO", None, None),
    ]
    store.close()


def test_audio_reply_sends_label_with_reference_before_voice(tmp_path):
    from qq_bridge.fit import QQ_AUDIO, Prepared

    class ReferenceRefusingQQ(FakeQQ):
        def __init__(self):
            super().__init__()
            self.attempts = []

        async def send_group_text(
            self, group, content, *, reference=None, msg_id=None, msg_seq=1
        ):
            self.attempts.append((content, reference))
            if reference:
                raise QQError(400, "message_reference not supported", status=400)
            return await super().send_group_text(
                group,
                content,
                reference=reference,
                msg_id=msg_id,
                msg_seq=msg_seq,
            )

    qq = ReferenceRefusingQQ()
    relay, store = make_relay(tmp_path, qq)
    relay.matrix.authors["$join"] = "@discord_2:example.org"
    relay.matrix.names = {
        "@discord_1:example.org": "mkpoli",
        "@discord_2:example.org": "ItMarki",
    }
    store.add_message("QJ", "G", ROOM, "$join", "REFJOIN", "matrix")

    event = {
        "room_id": ROOM,
        "sender": "@discord_1:example.org",
        "type": "m.room.message",
        "event_id": "$aud",
        "content": {
            "msgtype": "m.audio",
            "body": "voice.ogg",
            "url": "mxc://example.org/voice",
            "m.relates_to": {"m.in_reply_to": {"event_id": "$join"}},
        },
    }

    async def go():
        await relay.handle_matrix_event(event)
        job = relay._queue.get_nowait()
        relay._images.get_nowait()
        job["ready"].set_result(Prepared(b"aud", "voice.silk", QQ_AUDIO))
        await relay._send_media(job)

    asyncio.run(go())
    assert qq.attempts == [
        ("[D] mkpoli → ItMarki:", "REFJOIN"),
        ("[D] mkpoli → ItMarki:", None),
    ]
    assert qq.order == [
        ("text", "[D] mkpoli → ItMarki:", None),
        ("media", "FILEINFO", None, None),
    ]
    store.close()


def test_media_reply_to_redacted_event_omits_reference(tmp_path):
    from qq_bridge.fit import QQ_IMAGE, Prepared

    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    relay.matrix.authors["$join"] = "@discord_2:example.org"
    relay.matrix.names = {
        "@discord_1:example.org": "mkpoli",
        "@discord_2:example.org": "ItMarki",
    }
    store.add_message("QJ", "G", ROOM, "$join", "REFJOIN", "matrix")
    store.supersede("$join", "redacted")

    event = {
        "room_id": ROOM,
        "sender": "@discord_1:example.org",
        "type": "m.sticker",
        "event_id": "$wave",
        "content": {
            "body": "👋",
            "url": "mxc://example.org/wave",
            "info": {"mimetype": "image/webp"},
            "m.relates_to": {"m.in_reply_to": {"event_id": "$join"}},
        },
    }

    async def go():
        await relay.handle_matrix_event(event)
        job = relay._queue.get_nowait()
        relay._images.get_nowait()
        job["ready"].set_result(Prepared(b"gif", "wave.gif", QQ_IMAGE))
        await relay._send_media(job)

    asyncio.run(go())
    assert qq.order == [
        ("text", "[D] mkpoli → ItMarki:", None),
        ("media", "FILEINFO", None, None),
    ]
    store.close()


def test_media_still_delivers_when_label_with_domain_name_is_refused(tmp_path):
    from qq_bridge.fit import QQ_IMAGE, Prepared

    class LabelRefusingQQ(FakeQQ):
        async def send_group_text(
            self, group, content, *, reference=None, msg_id=None, msg_seq=1
        ):
            raise QQError(304003, "URL not allowed", status=400)

    qq = LabelRefusingQQ()
    relay, store = make_relay(tmp_path, qq)
    relay.matrix.authors["$join"] = "@discord_2:example.org"
    relay.matrix.names = {
        "@discord_1:example.org": "mkpoli",
        "@discord_2:example.org": "foo.example",
    }
    store.add_message("QJ", "G", ROOM, "$join", "REFJOIN", "matrix")

    event = {
        "room_id": ROOM,
        "sender": "@discord_1:example.org",
        "type": "m.sticker",
        "event_id": "$wave",
        "content": {
            "body": "👋",
            "url": "mxc://example.org/wave",
            "info": {"mimetype": "image/webp"},
            "m.relates_to": {"m.in_reply_to": {"event_id": "$join"}},
        },
    }

    async def go():
        await relay.handle_matrix_event(event)
        job = relay._queue.get_nowait()
        relay._images.get_nowait()
        job["ready"].set_result(Prepared(b"gif", "wave.gif", QQ_IMAGE))
        await relay._send_media(job)

    asyncio.run(go())
    assert qq.media == [("G", "FILEINFO")]
    assert qq.media_contents == [None]
    store.close()


def test_media_fallback_notice_retries_unquoted_when_reference_is_refused(tmp_path):
    class ReferenceRefusingTextQQ(FakeQQ):
        async def send_group_text(
            self, group, content, *, reference=None, msg_id=None, msg_seq=1
        ):
            if reference:
                raise QQError(400, "invalid reference", status=400)
            return await super().send_group_text(
                group, content, reference=reference, msg_id=msg_id, msg_seq=msg_seq
            )

    qq = ReferenceRefusingTextQQ()
    relay, store = make_relay(tmp_path, qq)
    relay.matrix.authors["$join"] = "@discord_2:example.org"
    relay.matrix.names = {
        "@discord_1:example.org": "mkpoli",
        "@discord_2:example.org": "ItMarki",
    }
    store.add_message("QJ", "G", ROOM, "$join", "REFJOIN", "matrix")

    event = {
        "room_id": ROOM,
        "sender": "@discord_1:example.org",
        "type": "m.sticker",
        "event_id": "$unfit_ref",
        "content": {
            "body": "👋",
            "url": "mxc://example.org/wave",
            "info": {"mimetype": "image/webp"},
            "m.relates_to": {"m.in_reply_to": {"event_id": "$join"}},
        },
    }

    async def go():
        await relay.handle_matrix_event(event)
        job = relay._queue.get_nowait()
        relay._images.get_nowait()
        job["ready"].set_result("not accepted by QQ")
        await relay._send_media(job)

    asyncio.run(go())
    assert qq.sent == [("G", "[D] mkpoli → ItMarki: 👋", None)]
    store.close()


def test_reply_target_member_network_or_timeout_error_does_not_drop_media(tmp_path):
    import aiohttp
    from qq_bridge.fit import QQ_IMAGE, Prepared

    for idx, failure in enumerate(
        (aiohttp.ClientConnectionError("reset"), asyncio.TimeoutError())
    ):
        qq = FakeQQ()
        relay, store = make_relay(tmp_path / f"case_{idx}", qq)
        relay.matrix.authors["$join"] = "@discord_2:example.org"

        async def flaky_member(room_id, user_id, exc=failure):
            if user_id == "@discord_2:example.org":
                raise exc
            return {"displayname": "mkpoli"}

        relay.matrix.member = flaky_member
        store.add_message("QJ", "G", ROOM, "$join", "REFJOIN", "matrix")

        event = {
            "room_id": ROOM,
            "sender": "@discord_1:example.org",
            "type": "m.sticker",
            "event_id": f"$wave_flaky_{idx}",
            "content": {
                "body": "👋",
                "url": "mxc://example.org/wave",
                "info": {"mimetype": "image/webp"},
                "m.relates_to": {"m.in_reply_to": {"event_id": "$join"}},
            },
        }

        async def go():
            await relay.handle_matrix_event(event)
            job = relay._queue.get_nowait()
            relay._images.get_nowait()
            job["ready"].set_result(Prepared(b"gif", "wave.gif", QQ_IMAGE))
            await relay._send_media(job)

        asyncio.run(go())
        assert qq.order == [
            ("text", "[D] mkpoli:", "REFJOIN"),
            ("media", "FILEINFO", None, None),
        ]
        store.close()


def test_refused_format_is_reencoded_once(tmp_path):
    from qq_bridge.fit import Prepared
    from qq_bridge.qq import QQError

    class RefusingQQ(FakeQQ):
        async def upload_group_media(self, group, data, filename, file_type):
            raise QQError(40034002, "富媒体文件格式不支持")

    relay, store = make_relay(tmp_path, RefusingQQ())

    async def go():
        relay._enqueue_media(
            {"kind": "media", "group": "G", "room": ROOM, "event_id": "$img",
             "sender": "@alice:example.org", "content": {"msgtype": "m.image"}}
        )
        job = relay._queue.get_nowait()
        relay._images.get_nowait()
        job["ready"].set_result(Prepared(b"x", "a.heic", 1))
        await relay._send_media(job)
        retry = relay._queue.get_nowait()
        assert retry["force"] is True
        assert relay._images.get_nowait() is retry
        retry["ready"].set_result(Prepared(b"x", "a.jpg", 1))
        await relay._send_media(retry)
        assert relay._queue.empty()

    asyncio.run(go())
    store.close()


def test_slow_media_lets_later_messages_pass(tmp_path, monkeypatch):
    from qq_bridge.fit import Prepared

    monkeypatch.setattr("qq_bridge.relay.MEDIA_WAIT", 0.01)
    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)

    async def go():
        relay._enqueue_media(
            {"kind": "media", "group": "G", "room": ROOM, "event_id": "$v",
             "sender": "@alice:example.org", "content": {"msgtype": "m.video"}}
        )
        job = relay._queue.get_nowait()
        await relay._send_media(job)
        assert relay._queue.empty() and not job["sent"].is_set()
        job["ready"].set_result(Prepared(b"v", "v.mp4", 2))
        await asyncio.sleep(0)
        assert relay._queue.get_nowait() is job

    asyncio.run(go())
    store.close()



def _pending(store):
    return [row[0] for row in store.conn.execute("SELECT seq FROM pending ORDER BY seq")]


async def _run_loops(relay, until):
    """Run the Matrix consumer and the send loop until `until()` holds, then stop
    them the way a shutdown does."""
    tasks = [
        asyncio.create_task(relay._consume_matrix()),
        asyncio.create_task(relay._send_loop()),
    ]
    for _ in range(200):
        await asyncio.sleep(0)
        if until():
            break
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


def test_event_cut_off_by_a_restart_is_sent_afterwards(tmp_path):
    class HangingQQ(FakeQQ):
        async def send_group_text(self, *args, **kwargs):
            await asyncio.Event().wait()

    first, store = make_relay(tmp_path, HangingQQ())
    (seq,) = store.accept_transaction("t1", [text_event()])
    first.incoming.put_nowait((seq, text_event()))
    # The send is under way when the bridge stops.
    asyncio.run(_run_loops(first, lambda: first._queue.empty() and first._outstanding))
    assert _pending(store) == [seq]

    qq = FakeQQ()
    second = Relay(first.cfg, store, FakeMatrix(), qq)
    second._labels = dict(first._labels)

    async def after_restart():
        second._claim_pending(idle=0)
        await _run_loops(second, lambda: qq.sent)

    asyncio.run(after_restart())
    assert [content for _, content, _ in qq.sent] == ["[M] Alice: hello"]
    assert _pending(store) == []
    store.close()


def test_long_text_resumes_after_the_parts_already_sent(tmp_path):
    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    event = text_event("x" * 4000)
    (seq,) = store.accept_transaction("t1", [event])
    store.add_message("Q0", "G", ROOM, "$e", None, "matrix")  # part 1 went out
    relay.incoming.put_nowait((seq, event))
    asyncio.run(_run_loops(relay, lambda: not _pending(store)))
    parts = chunk("[M] Alice: " + "x" * 4000)
    assert [content for _, content, _ in qq.sent] == parts[1:]
    assert _pending(store) == []
    store.close()


def test_event_already_sent_is_not_sent_again(tmp_path):
    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    (seq,) = store.accept_transaction("t1", [text_event()])
    store.add_message("Q1", "G", ROOM, "$e", None, "matrix")
    relay.incoming.put_nowait((seq, text_event()))
    asyncio.run(_run_loops(relay, lambda: not _pending(store)))
    assert qq.sent == []
    assert _pending(store) == []
    store.close()


def _failing_qq(status):
    from qq_bridge.qq import QQError

    class FailingQQ(FakeQQ):
        async def send_group_text(self, *args, **kwargs):
            raise QQError(status, "failure", status=status)

    return FailingQQ()


def test_outage_keeps_the_event_for_retry(tmp_path):
    relay, store = make_relay(tmp_path, _failing_qq(502))
    (seq,) = store.accept_transaction("t1", [text_event()])
    relay.incoming.put_nowait((seq, text_event()))
    asyncio.run(_run_loops(relay, lambda: relay._keep and not relay._outstanding))
    asyncio.run(_run_loops(relay, lambda: False))
    assert _pending(store) == [seq]
    store.close()


def test_permanent_refusal_clears_the_event(tmp_path):
    relay, store = make_relay(tmp_path, _failing_qq(400))
    (seq,) = store.accept_transaction("t1", [text_event()])
    relay.incoming.put_nowait((seq, text_event()))
    asyncio.run(_run_loops(relay, lambda: not _pending(store)))
    assert _pending(store) == []
    store.close()


def test_long_text_is_finished_after_its_last_part(tmp_path):
    relay, store = make_relay(tmp_path, FakeQQ())
    event = text_event("x" * 4000)
    (seq,) = store.accept_transaction("t1", [event])

    async def go():
        relay.incoming.put_nowait((seq, event))
        consumer = asyncio.create_task(relay._consume_matrix())
        for _ in range(10):
            await asyncio.sleep(0)
        consumer.cancel()
        await asyncio.gather(consumer, return_exceptions=True)
        assert relay._queue.qsize() > 1
        relay._finish(relay._queue.get_nowait())
        assert _pending(store) == [seq]
        while not relay._queue.empty():
            relay._finish(relay._queue.get_nowait())
        assert _pending(store) == []

    asyncio.run(go())
    store.close()


def test_later_parts_wait_when_an_earlier_part_fails(tmp_path):
    from qq_bridge.qq import QQError

    class FirstFails(FakeQQ):
        async def send_group_text(self, group, content, **kwargs):
            if not self.sent and not getattr(self, "failed", False):
                self.failed = True
                raise QQError(502, "bad gateway", status=502)
            return await super().send_group_text(group, content, **kwargs)

    qq = FirstFails()
    relay, store = make_relay(tmp_path, qq)
    event = text_event("x" * 4000)
    (seq,) = store.accept_transaction("t1", [event])
    relay.incoming.put_nowait((seq, event))
    asyncio.run(_run_loops(relay, lambda: relay._queue.empty() and not relay._outstanding))
    assert qq.sent == [] and _pending(store) == [seq]

    async def retry():
        relay._claim_pending(idle=0)
        await _run_loops(relay, lambda: not _pending(store))

    asyncio.run(retry())
    assert [content for _, content, _ in qq.sent] == chunk("[M] Alice: " + "x" * 4000)
    store.close()


def test_failed_notice_keeps_its_event(tmp_path):
    relay, store = make_relay(tmp_path, _failing_qq(503))
    event = {**text_event(), "content": {"msgtype": "m.image", "body": "a.png"}}
    (seq,) = store.accept_transaction("t1", [event])

    async def go():
        relay._current = seq
        relay._enqueue_media({"kind": "media", "group": "G", "room": ROOM, "event_id": "$e",
                              "sender": "@alice:example.org", "content": event["content"]})
        relay._current = None
        relay._outstanding.setdefault(seq, 1)
        job = relay._queue.get_nowait()
        job["ready"].set_result("not accepted by QQ")
        await relay._send_media(job)
        relay._finish(job)

    asyncio.run(go())
    assert _pending(store) == [seq]
    store.close()


def test_claimed_event_is_not_queued_twice(tmp_path):
    relay, store = make_relay(tmp_path, FakeQQ())
    store.accept_transaction("t1", [text_event()])

    async def go():
        relay._claim_pending(idle=0)
        relay._claim_pending(idle=0)

    asyncio.run(go())
    assert relay.incoming.qsize() == 1
    store.close()


def test_matrix_reaction_becomes_a_quoted_reply(tmp_path):
    relay, store = make_relay(tmp_path, FakeQQ())
    store.add_message("Q9", "G", ROOM, "$orig", "REF9", "matrix")
    asyncio.run(relay.handle_matrix_event(reaction_event(target="$orig", key="👍")))
    job = relay._queue.get_nowait()
    assert job["text"] == "[M] Alice reacted with 👍"
    assert job["reference"] == "REF9"
    assert job["event_id"] == "$react"
    store.close()


def test_matrix_reaction_to_qq_message_uses_qq_reference(tmp_path):
    relay, store = make_relay(
        tmp_path,
        FakeQQ(),
        rooms=(
            RoomConfig(alias="#in:example.org", label="in"),
            RoomConfig(alias="#two:example.org", label="two"),
        ),
    )
    store.add_message("QQ1", "G", ROOM, "$qq_ev", "IDX1", "qq")
    asyncio.run(
        relay.handle_matrix_event(
            reaction_event(
                target="$qq_ev",
                key="❤️",
                sender="@discord_123:example.org",
            )
        )
    )
    job = relay._queue.get_nowait()
    assert job["text"] == "[D] [in] Alice reacted with ❤️"
    assert job["reference"] == "IDX1"
    store.close()


def test_reaction_removal_recalls_the_quoted_reply(tmp_path):
    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    store.add_message("Q9", "G", ROOM, "$orig", "REF9", "matrix")
    (seq,) = store.accept_transaction("t1", [reaction_event(target="$orig", key="😂")])
    relay.incoming.put_nowait((seq, reaction_event(target="$orig", key="😂")))
    asyncio.run(_run_loops(relay, lambda: not _pending(store)))
    assert qq.sent == [("G", "[M] Alice reacted with 😂", "REF9")]

    redaction = {
        "room_id": ROOM,
        "sender": "@alice:example.org",
        "type": "m.room.redaction",
        "redacts": "$react",
        "content": {},
    }
    asyncio.run(relay.handle_matrix_event(redaction))
    assert qq.deleted == ["Q1"]
    store.close()


def test_reaction_to_an_unbridged_message_is_skipped(tmp_path):
    relay, store = make_relay(tmp_path, FakeQQ())
    asyncio.run(relay.handle_matrix_event(reaction_event(target="$missing", key="👍")))
    assert relay._queue.empty()
    store.close()


def test_ghost_reaction_is_skipped(tmp_path):
    relay, store = make_relay(tmp_path, FakeQQ())
    store.add_message("Q9", "G", ROOM, "$orig", "REF9", "matrix")
    for sender in ("@qqbot:example.org", "@qq_abc:example.org"):
        asyncio.run(
            relay.handle_matrix_event(
                reaction_event(target="$orig", key="👍", sender=sender)
            )
        )
    assert relay._queue.empty()
    store.close()


def test_reaction_disabled_in_config_is_skipped(tmp_path):
    relay, store = make_relay(tmp_path, FakeQQ(), relay_reactions=False)
    store.add_message("Q9", "G", ROOM, "$orig", "REF9", "matrix")
    asyncio.run(relay.handle_matrix_event(reaction_event(target="$orig", key="👍")))
    assert relay._queue.empty()
    store.close()


def test_custom_emoji_mxc_reaction_uses_fallback(tmp_path):
    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    store.add_message("Q9", "G", ROOM, "$orig", "REF9", "matrix")
    asyncio.run(
        relay.handle_matrix_event(
            reaction_event(
                target="$orig",
                key="mxc://example.org/custom",
                sender="@telegram_99:example.org",
            )
        )
    )
    job = relay._queue.get_nowait()
    assert job["kind"] == "media"
    assert job["caption"] == "[T] Alice reacted with [custom emoji]"
    assert job["fallback_text"] == "[T] Alice reacted with [custom emoji]"
    assert job["reference"] == "REF9"
    store.close()


def test_reaction_in_same_burst_as_target_resolves_reference(tmp_path):
    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    msg = text_event("hello")
    react = reaction_event(target="$e", key="🎉")
    seq1, seq2 = store.accept_transaction("t1", [msg, react])
    relay.incoming.put_nowait((seq1, msg))
    relay.incoming.put_nowait((seq2, react))
    asyncio.run(_run_loops(relay, lambda: not _pending(store)))
    assert qq.sent == [
        ("G", "[M] Alice: hello", None),
        ("G", "[M] Alice reacted with 🎉", "REF1"),
    ]
    assert relay._inflight_events == {}
    store.close()


def test_reaction_in_same_burst_is_skipped_when_target_fails(tmp_path):
    from qq_bridge.qq import QQError

    class FirstFails(FakeQQ):
        async def send_group_text(self, group, content, **kwargs):
            if content == "[M] Alice: hello":
                raise QQError(400, "bad request", status=400)
            return await super().send_group_text(group, content, **kwargs)

    qq = FirstFails()
    relay, store = make_relay(tmp_path, qq)
    msg = text_event("hello")
    react = reaction_event(target="$e", key="🎉")
    seq1, seq2 = store.accept_transaction("t1", [msg, react])
    relay.incoming.put_nowait((seq1, msg))
    relay.incoming.put_nowait((seq2, react))
    asyncio.run(_run_loops(relay, lambda: not _pending(store)))
    assert qq.sent == []
    assert relay._inflight_events == {}
    store.close()


def test_duplicate_reaction_is_not_sent_again(tmp_path):
    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    store.add_message("Q9", "G", ROOM, "$orig", "REF9", "matrix")
    store.add_message("Q10", "G", ROOM, "$react", "REF10", "matrix")
    asyncio.run(relay.handle_matrix_event(reaction_event(target="$orig", key="👍")))
    assert relay._queue.empty()
    store.close()


def test_bridge_bot_reactions_are_ignored_while_puppet_reactions_pass(tmp_path):
    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    store.add_message("Q9", "G", ROOM, "$orig", "REF9", "matrix")
    bot_events = [
        reaction_event(target="$orig", key="🔗", sender=bot, event_id=f"$bot{idx}")
        for idx, bot in enumerate(
            (
                "@heisenbridge:example.org",
                "@appservice-irc:example.org",
                "@discordbot:example.org",
                "@telegrambot:example.org",
                "@wecombot:example.org",
            )
        )
    ]
    seqs = store.accept_transaction("t-bots", bot_events)
    for seq, ev in zip(seqs, bot_events, strict=True):
        relay.incoming.put_nowait((seq, ev))
    asyncio.run(_run_loops(relay, lambda: not _pending(store)))
    assert qq.sent == []

    # Non-notice messages from a bridge bot still relay (filter is reaction-only).
    asyncio.run(
        relay.handle_matrix_event(
            text_event("bridge hello", sender="@heisenbridge:example.org", event_id="$botmsg")
        )
    )
    msg_job = relay._queue.get_nowait()
    assert msg_job["text"] == "[I] Alice: bridge hello"

    asyncio.run(
        relay.handle_matrix_event(
            reaction_event(
                target="$orig",
                key="👍",
                sender="@discord_42:example.org",
                event_id="$human1",
            )
        )
    )
    job = relay._queue.get_nowait()
    assert job["text"] == "[D] Alice reacted with 👍"
    assert job["reference"] == "REF9"
    store.close()


def test_config_loads_relay_reactions(tmp_path):
    from qq_bridge.config import load

    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        """
[matrix]
homeserver = "http://hs"
domain = "example.org"
as_token = "as"
hs_token = "hs"
bot_mxid = "@qqbot:example.org"

[qq]
group = "G"
incoming = "#in:example.org"

[[room]]
alias = "#in:example.org"
label = "in"
""",
        encoding="utf-8",
    )
    assert load(cfg_path).relay_reactions is True
    cfg_path.write_text(
        "relay_reactions = false\n" + cfg_path.read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    assert load(cfg_path).relay_reactions is False


def qq_group_message(content, *, msg_id="Q1", ref_idx=None, own_idx=None):
    data = {
        "group_openid": "G",
        "id": msg_id,
        "author": {"member_openid": "M1", "username": "Alice"},
        "content": content,
    }
    ext = [f"msg_idx={own_idx}"] if own_idx else []
    if ref_idx:
        ext.append(f"ref_msg_idx={ref_idx}")
    if ext:
        data["message_scene"] = {"ext": ext}
    return data


def test_long_qq_text_goes_out_as_several_messages(tmp_path):
    relay, store = make_relay(tmp_path, FakeQQ())
    relay._incoming = ROOM
    asyncio.run(relay._on_group_message(qq_group_message("x" * 4500)))

    payloads = [content for _, _, content in relay.matrix.sent]
    assert len(payloads) == 3
    assert "".join(payload["body"] for payload in payloads) == "x" * 4500
    assert all("formatted_body" not in payload for payload in payloads)
    store.close()


def test_only_the_first_part_quotes_the_replied_message(tmp_path):
    relay, store = make_relay(tmp_path, FakeQQ())
    relay._incoming = ROOM
    store.add_message("Q0", "G", ROOM, "$parent", "REF1", "qq")
    asyncio.run(relay._on_group_message(qq_group_message("y" * 4500, ref_idx="REF1")))

    payloads = [content for _, _, content in relay.matrix.sent]
    assert payloads[0]["m.relates_to"] == {"m.in_reply_to": {"event_id": "$parent"}}
    assert all("m.relates_to" not in payload for payload in payloads[1:])
    store.close()


def test_a_qq_message_is_not_a_reply_to_itself_or_an_older_index(tmp_path):
    relay, store = make_relay(tmp_path, FakeQQ())
    relay._incoming = ROOM
    store.add_message("Q0", "G", ROOM, "$parent", "REF1", "qq")
    asyncio.run(relay._on_group_message(qq_group_message("hi", own_idx="REF1")))

    (payload,) = [content for _, _, content in relay.matrix.sent]
    assert "m.relates_to" not in payload
    store.close()


def test_a_quote_message_replies_to_its_first_element(tmp_path):
    relay, store = make_relay(tmp_path, FakeQQ())
    relay._incoming = ROOM
    store.add_message("Q0", "G", ROOM, "$parent", "REF1", "matrix")
    data = qq_group_message("translate this", own_idx="REF2")
    data["message_type"] = 103
    data["msg_elements"] = [{"msg_idx": "REF1", "content": "大肥魚: hello"}]
    asyncio.run(relay._on_group_message(data))

    (payload,) = [content for _, _, content in relay.matrix.sent]
    assert payload["m.relates_to"] == {"m.in_reply_to": {"event_id": "$parent"}}
    assert store.event_for_ref("G", "REF2")
    store.close()


def test_a_quote_message_falls_back_to_the_scene_reference(tmp_path):
    relay, store = make_relay(tmp_path, FakeQQ())
    relay._incoming = ROOM
    store.add_message("Q0", "G", ROOM, "$parent", "REF1", "matrix")
    data = qq_group_message("hi", own_idx="REF3", ref_idx=" REF1 ")
    data["message_type"] = 103
    data["msg_elements"] = [{"msg_idx": "UNKNOWN"}]
    asyncio.run(relay._on_group_message(data))

    (payload,) = [content for _, _, content in relay.matrix.sent]
    assert payload["m.relates_to"] == {"m.in_reply_to": {"event_id": "$parent"}}
    store.close()


def test_a_quote_message_prefers_its_element_and_tolerates_empty_fields(tmp_path):
    relay, store = make_relay(tmp_path, FakeQQ())
    relay._incoming = ROOM
    store.add_message("Q0", "G", ROOM, "$element", "REF1", "matrix")
    store.add_message("Q9", "G", ROOM, "$scene", "REF9", "matrix")
    data = qq_group_message("hi", own_idx="REF3", ref_idx="REF9")
    data["message_type"] = 103
    data["msg_elements"] = [{"msg_idx": "REF1"}]
    asyncio.run(relay._on_group_message(data))
    empty = qq_group_message("hey", msg_id="Q2", own_idx="REF4")
    empty["message_scene"]["ext"].append("ref_msg_idx=")
    empty["message_type"] = 103
    asyncio.run(relay._on_group_message(empty))

    first, second = [content for _, _, content in relay.matrix.sent]
    assert first["m.relates_to"] == {"m.in_reply_to": {"event_id": "$element"}}
    assert "m.relates_to" not in second
    store.close()


def test_quote_resolves_later_element_parallel_message_and_message_reference(tmp_path):
    relay, store = make_relay(tmp_path, FakeQQ())
    relay._incoming = ROOM
    store.add_message("Q_ELEM", "G", ROOM, "$elem_target", "REF_ELEM", "matrix")
    store.add_message("Q_PAR", "G", ROOM, "$par_target", "REF_PAR", "matrix")
    store.add_message("Q_REFID", "G", ROOM, "$refid_target", None, "matrix")

    # Non-first msg_elements entry carries the matching msg_idx
    d1 = qq_group_message("later elem", msg_id="M1", own_idx="O1")
    d1["message_type"] = 103
    d1["msg_elements"] = [{"content": "no idx"}, {"msg_idx": "REF_ELEM"}]
    asyncio.run(relay._on_group_message(d1))

    # parallel_message carries ref_msg_idx
    d2 = qq_group_message("parallel ref", msg_id="M2", own_idx="O2")
    d2["message_type"] = 103
    d2["parallel_message"] = {"ref_msg_idx": "REF_PAR"}
    asyncio.run(relay._on_group_message(d2))

    # message_reference.message_id resolves via store.qq_target when ref_idx is absent
    d3 = qq_group_message("msg ref id", msg_id="M3", own_idx="O3")
    d3["message_type"] = 103
    d3["message_reference"] = {"message_id": "Q_REFID"}
    asyncio.run(relay._on_group_message(d3))

    p1, p2, p3 = [content for _, _, content in relay.matrix.sent]
    assert p1["m.relates_to"] == {"m.in_reply_to": {"event_id": "$elem_target"}}
    assert p2["m.relates_to"] == {"m.in_reply_to": {"event_id": "$par_target"}}
    assert p3["m.relates_to"] == {"m.in_reply_to": {"event_id": "$refid_target"}}
    store.close()


def test_unresolved_quote_prepends_fallback_quote_preview(tmp_path):
    relay, store = make_relay(tmp_path, FakeQQ())
    relay._incoming = ROOM

    # Unresolved text quote prepends > snippet so Matrix users and bots see what was quoted
    d1 = qq_group_message("你这乱对应", msg_id="U1", own_idx="UO1")
    d1["message_type"] = 103
    d1["msg_elements"] = [{"msg_idx": "UNKNOWN", "content": "大肥魚: 群籍玉篇校異圖"}]
    asyncio.run(relay._on_group_message(d1))

    # Unresolved image quote prepends > [图片]
    d2 = qq_group_message("不对", msg_id="U2", own_idx="UO2")
    d2["message_type"] = 103
    d2["msg_elements"] = [{"msg_idx": "UNKNOWN2", "attachments": [{"content_type": "image/png"}]}]
    asyncio.run(relay._on_group_message(d2))

    # Later-element quote preview and non-image attachment label ([文件])
    d3 = qq_group_message("看到了", msg_id="U3", own_idx="UO3")
    d3["message_type"] = 103
    d3["msg_elements"] = [{}, {"msg_idx": "UNKNOWN3", "attachments": [{"content_type": "application/pdf"}]}]
    asyncio.run(relay._on_group_message(d3))

    # List-shaped parallel_message resolves to stored target
    store.add_message("Q_PLIST", "G", ROOM, "$plist_target", "REF_PLIST", "matrix")
    d4 = qq_group_message("from list", msg_id="U4", own_idx="UO4")
    d4["message_type"] = 103
    d4["parallel_message"] = [{"msg_idx": "REF_PLIST"}]
    asyncio.run(relay._on_group_message(d4))

    # Structured QQ quote dump in msg_elements[0].content is cleaned without leaking metadata or URLs
    d5 = qq_group_message("@UTAI物代 紅框是這個", msg_id="U5", own_idx="UO5")
    d5["message_type"] = 103
    d5["msg_elements"] = [{
        "content": (
            "=== 消息 1 ===\n[消息内容] 红框质量好高\n[消息类型] 引用消息\n[关联消息]\n"
            "--- 第1条 ---\n[消息类型] 引用消息\n"
            "[附件1] 类型:图片 文件名:FC5E2E0E.png 尺寸:1494x1106 大小:2.6MB "
            "URL:https://multimedia.nt.qq.com.cn/download?appid=1407&rkey=SECRET"
        ),
    }]
    asyncio.run(relay._on_group_message(d5))

    # parallel_message.msg_nodes resolves to stored target even with non-dict message_scene
    store.add_message("Q_NODE", "G", ROOM, "$node_target", "REF_NODE", "matrix")
    d6 = qq_group_message("from msg_nodes", msg_id="U6", own_idx="UO6")
    d6["message_type"] = 103
    d6["parallel_message"] = {"msg_nodes": [{"msg_idx": "REF_NODE", "message_scene": "group"}]}
    asyncio.run(relay._on_group_message(d6))

    # Literal bracket text and inline --- inside structured content are preserved
    assert Relay._clean_qq_quote_content("请查看[附件说明]") == "请查看[附件说明]"
    assert Relay._clean_qq_quote_content("=== 消息 1 ===\n[消息内容] before---after\n[消息类型] 文本") == "before---after"

    p1, p2, p3, p4, p5, p6 = [content for _, _, content in relay.matrix.sent]
    assert "m.relates_to" not in p1
    assert p1["body"].startswith("> 大肥魚: 群籍玉篇校異圖\n\n你这乱对应")
    assert "m.relates_to" not in p2
    assert p2["body"].startswith("> [图片]\n\n不对")
    assert "m.relates_to" not in p3
    assert p3["body"].startswith("> [文件]\n\n看到了")
    assert p4["m.relates_to"] == {"m.in_reply_to": {"event_id": "$plist_target"}}
    assert p5["body"] == "> 红框质量好高 [图片]\n\n@UTAI物代 紅框是這個"
    assert "multimedia.nt.qq.com.cn" not in p5["body"]
    assert "=== 消息" not in p5["body"]
    assert p6["m.relates_to"] == {"m.in_reply_to": {"event_id": "$node_target"}}
    store.close()


def test_quoted_image_resolves_by_media_filename_and_falls_back_to_uploading_quoted_image(tmp_path):
    relay, store = make_relay(tmp_path, FakeQQ())
    relay._incoming = ROOM
    store.set_media_target("G", "AD45CF53A36B53F70BCCE11F0052CD51.png", ROOM, "$img_ev")

    # 1. Quoted image with mismatched msg_idx resolves via stored media filename (case-insensitive)
    d1 = qq_group_message("大肥鱼，是这张图", msg_id="QI1", own_idx="QIO1")
    d1["message_type"] = 103
    d1["msg_elements"] = [{
        "msg_idx": "MISMATCHED_REF",
        "attachments": [{"filename": "ad45cf53a36b53f70bcce11f0052cd51.png", "content_type": "image/png"}],
    }]
    asyncio.run(relay._on_group_message(d1))
    (p1,) = [content for _, _, content in relay.matrix.sent]
    assert p1["m.relates_to"] == {"m.in_reply_to": {"event_id": "$img_ev"}}
    assert p1["body"] == "大肥鱼，是这张图"

    # Generic non-hash filenames are not indexed to prevent cross-room collisions
    store.set_media_target("G", "photo.png", "!other:example.org", "$other_ev")
    assert store.media_target("G", "photo.png") is None

    # 2. Unseen quoted image with a download URL is uploaded even when current message also has an attachment
    uploaded: list[dict] = []

    async def fake_send_att(room_id, ghost, att, **kwargs):
        uploaded.append(att)
        return f"$uploaded_{len(uploaded)}"

    relay._send_attachment = fake_send_att
    d2 = qq_group_message("对比这两张图", msg_id="QI2", own_idx="QIO2")
    d2["message_type"] = 103
    d2["attachments"] = [{
        "filename": "11111111111111111111111111111111.png",
        "content_type": "image/png",
        "url": "https://multimedia.nt.qq.com.cn/download?appid=1407&fileid=cur",
    }]
    d2["msg_elements"] = [{
        "msg_idx": "UNSEEN_REF",
        "attachments": [{
            "filename": "22222222222222222222222222222222.png",
            "content_type": "image/png",
            "url": "https://multimedia.nt.qq.com.cn/download?appid=1407&fileid=quoted",
        }],
    }]
    asyncio.run(relay._on_group_message(d2))
    assert [a["filename"] for a in uploaded] == [
        "11111111111111111111111111111111.png",
        "22222222222222222222222222222222.png",
    ]
    assert uploaded[1]["trusted_qq_media"] is True
    assert store.media_target("G", "22222222222222222222222222222222.png") == (ROOM, "$uploaded_2")
    store.close()


def test_qq_reply_routes_to_quoted_configured_room_and_preserves_chain(tmp_path):
    rooms = [
        RoomConfig(alias="#test:example.org", label="test"),
        RoomConfig(alias="#other:example.org", label="other"),
    ]
    relay, store = make_relay(tmp_path, FakeQQ(), rooms=rooms)
    relay._incoming = ROOM
    store.add_message("Q0", "G", OTHER, "$other_parent", "REF_OTHER", "matrix")

    asyncio.run(
        relay._on_group_message(
            qq_group_message("first reply", msg_id="Q1", ref_idx="REF_OTHER", own_idx="REF_R1")
        )
    )
    asyncio.run(
        relay._on_group_message(
            qq_group_message("second reply", msg_id="Q2", ref_idx="REF_R1", own_idx="REF_R2")
        )
    )

    (room1, _, payload1), (room2, _, payload2) = relay.matrix.sent
    assert room1 == OTHER
    assert payload1["m.relates_to"] == {"m.in_reply_to": {"event_id": "$other_parent"}}
    first_event_id = store.event_for_qq("Q1")
    assert store.ref_target("G", "REF_R1") == (OTHER, first_event_id)
    assert room2 == OTHER
    assert payload2["m.relates_to"] == {"m.in_reply_to": {"event_id": first_event_id}}
    store.close()


def test_qq_reply_to_unconfigured_or_roomless_target_omits_in_reply_to(tmp_path):
    relay, store = make_relay(tmp_path, FakeQQ())
    relay._incoming = ROOM
    store.add_message("Q0", "G", "!removed:example.org", "$gone", "REF_GONE", "matrix")
    store.add_message("Q1", "G", None, "$noroom", "REF_NOROOM", "matrix")

    asyncio.run(
        relay._on_group_message(qq_group_message("to removed", msg_id="Q2", ref_idx="REF_GONE"))
    )
    asyncio.run(
        relay._on_group_message(qq_group_message("to roomless", msg_id="Q3", ref_idx="REF_NOROOM"))
    )

    (room1, _, payload1), (room2, _, payload2) = relay.matrix.sent
    assert room1 == ROOM
    assert "m.relates_to" not in payload1
    assert room2 == ROOM
    assert "m.relates_to" not in payload2
    store.close()


def test_qq_reply_falls_back_to_next_routable_quote_target(tmp_path):
    rooms = [
        RoomConfig(alias="#test:example.org", label="test"),
        RoomConfig(alias="#other:example.org", label="other"),
    ]
    relay, store = make_relay(tmp_path, FakeQQ(), rooms=rooms)
    relay._incoming = ROOM
    store.add_message("Q0", "G", None, "$roomless", "REF_ELEM", "matrix")
    store.add_message("Q1", "G", OTHER, "$valid", "REF_SCENE", "matrix")
    data = qq_group_message("fallback", msg_id="Q2", ref_idx="REF_SCENE")
    data["message_type"] = 103
    data["msg_elements"] = [{"msg_idx": "REF_ELEM"}]

    asyncio.run(relay._on_group_message(data))

    ((room, _, payload),) = relay.matrix.sent
    assert room == OTHER
    assert payload["m.relates_to"] == {"m.in_reply_to": {"event_id": "$valid"}}
    store.close()


def test_qq_reply_routes_to_quoted_room_even_when_incoming_unresolved(tmp_path):
    rooms = [
        RoomConfig(alias="#test:example.org", label="test"),
        RoomConfig(alias="#other:example.org", label="other"),
    ]
    relay, store = make_relay(tmp_path, FakeQQ(), rooms=rooms)
    relay._incoming = None
    store.add_message("Q0", "G", OTHER, "$other_parent", "REF_OTHER", "matrix")

    asyncio.run(
        relay._on_group_message(qq_group_message("hi", msg_id="Q1", ref_idx="REF_OTHER"))
    )

    ((room, _, payload),) = relay.matrix.sent
    assert room == OTHER
    assert payload["m.relates_to"] == {"m.in_reply_to": {"event_id": "$other_parent"}}
    store.close()


def test_a_short_qq_text_keeps_its_markup_and_one_transaction(tmp_path):
    relay, store = make_relay(tmp_path, FakeQQ())
    relay._incoming = ROOM
    asyncio.run(relay._on_group_message(qq_group_message("hello <@all>")))

    (payload,) = [content for _, _, content in relay.matrix.sent]
    assert payload["formatted_body"]
    assert payload["body"] == "hello @全体成员"


def sticker_event(**overrides):
    data = {
        "id": "Q1",
        "group_openid": "G",
        "author": {"member_openid": "u1", "username": "渚", "bot": False},
        "content": '<faceType=6,faceId="0",ext="eyJ0ZXh0IjoiIn0=">',
        "attachments": [
            {
                "url": "https://example.org/sticker.png",
                "content_type": "image/png",
                "filename": "sticker.png",
            }
        ],
    }
    data.update(overrides)
    return data


def test_sticker_image_is_relayed_without_the_face_text(tmp_path):
    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    relay._incoming = ROOM

    asyncio.run(relay._on_group_message(sticker_event()))

    assert [payload["msgtype"] for _, _, payload in relay.matrix.sent] == ["m.image"]
    assert all("\U0001f632" not in str(payload) for _, _, payload in relay.matrix.sent)
    assert store.event_for_qq("Q1") == "$m1"
    store.close()


def test_sticker_is_not_lost_when_its_image_fails(tmp_path):
    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    relay._incoming = ROOM
    relay.matrix.session = FakeSession(status=404)

    asyncio.run(relay._on_group_message(sticker_event()))

    assert [payload["msgtype"] for _, _, payload in relay.matrix.sent] == ["m.text"]
    assert relay.matrix.sent[0][2]["body"] == "[表情]"
    assert store.event_for_qq("Q1") == "$m1"
    store.close()


def test_sticker_reply_keeps_its_reply_relation(tmp_path):
    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    relay._incoming = ROOM
    store.add_message("Q0", "G", ROOM, "$parent", "IDX1", "matrix")

    asyncio.run(
        relay._on_group_message(
            sticker_event(message_scene={"ext": ["msg_idx=IDX2", "ref_msg_idx=IDX1"]})
        )
    )

    payload = relay.matrix.sent[0][2]
    assert payload["msgtype"] == "m.image"
    assert payload["m.relates_to"] == {"m.in_reply_to": {"event_id": "$parent"}}
    store.close()


def test_sticker_label_follows_text_when_the_image_fails(tmp_path):
    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    relay._incoming = ROOM
    relay.matrix.session = FakeSession(status=404)

    asyncio.run(
        relay._on_group_message(
            sticker_event(
                content='look <faceType=6,faceId="0",ext="eyJ0ZXh0IjoiIn0=">'
            )
        )
    )

    assert [payload["body"] for _, _, payload in relay.matrix.sent] == [
        "look",
        "[表情]",
    ]
    store.close()


def test_sticker_image_does_not_add_a_label_when_it_succeeds(tmp_path):
    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    relay._incoming = ROOM

    asyncio.run(
        relay._on_group_message(
            sticker_event(
                content='look <faceType=6,faceId="0",ext="eyJ0ZXh0IjoiIn0=">'
            )
        )
    )

    assert [payload["msgtype"] for _, _, payload in relay.matrix.sent] == [
        "m.text",
        "m.image",
    ]
    store.close()


def test_sticker_label_is_sent_when_another_image_succeeds(tmp_path):
    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    relay._incoming = ROOM

    class RoutingSession:
        def get(self, url, **kwargs):
            return FakeResponse(404 if "sticker" in url else 200)

    relay.matrix.session = RoutingSession()
    data = sticker_event()
    data["attachments"].append(
        {
            "url": "https://example.org/photo.png",
            "content_type": "image/png",
            "filename": "photo.png",
        }
    )

    asyncio.run(relay._on_group_message(data))

    assert [(payload["msgtype"], payload["body"]) for _, _, payload in relay.matrix.sent] == [
        ("m.image", "photo.png"),
        ("m.text", "[表情]"),
    ]
    store.close()


def test_fallback_timeout_does_not_duplicate_delivered_text(tmp_path):
    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    relay._incoming = ROOM
    relay.matrix.session = FakeSession(status=404)
    original = relay.matrix.send_message
    calls = 0

    async def timeout_on_fallback(room_id, user_id, content):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise TimeoutError
        return await original(room_id, user_id, content)

    relay.matrix.send_message = timeout_on_fallback

    asyncio.run(
        relay._on_group_message(
            sticker_event(
                content='look <faceType=6,faceId="0",ext="eyJ0ZXh0IjoiIn0=">'
            )
        )
    )

    assert store.event_for_qq("Q1") == "$m1"
    store.close()


def test_long_text_keeps_the_sticker_label_after_an_image_failure(tmp_path):
    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    relay._incoming = ROOM
    relay.matrix.session = FakeSession(status=404)

    asyncio.run(
        relay._on_group_message(
            sticker_event(
                content='x' * 4500
                + ' <faceType=6,faceId="0",ext="eyJ0ZXh0IjoiIn0=">'
            )
        )
    )

    payloads = [payload for _, _, payload in relay.matrix.sent]
    assert [payload["msgtype"] for payload in payloads] == [
        "m.text",
        "m.text",
        "m.text",
        "m.text",
    ]
    assert "".join(payload["body"] for payload in payloads[:-1]).replace(" ", "") == "x" * 4500
    assert payloads[-1]["body"] == "[表情]"
    store.close()


def _tweet_post(status="123"):
    from qq_bridge import twitter

    link = twitter.find(f"https://x.com/Alice/status/{status}")[0]
    return twitter.Post(
        handle="Alice",
        name="Alice",
        text="the post",
        created=None,
        link=link,
        media=(),
        quote=None,
        poll=(),
        sensitive=False,
        replying_to=None,
    )


def test_twitter_link_is_rewritten_and_expanded(tmp_path, monkeypatch):
    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)

    async def fake_fetch(session, link):
        return _tweet_post(link.status)

    monkeypatch.setattr("qq_bridge.relay.twitter.fetch", fake_fetch)
    asyncio.run(
        relay.handle_matrix_event(
            text_event(body="see https://x.com/Alice/status/123")
        )
    )
    text = relay._queue.get_nowait()["text"]
    assert "https://fixupx.com/Alice/status/123" in text
    assert "https://x.com/Alice" not in text

    job = relay._twitter.get_nowait()
    job["event_id"] = None
    asyncio.run(relay._expand_tweet(job))
    assert qq.sent[-1] == ("G", "[Twitter] Alice (@Alice)\n\nthe post\n\nhttps://fixupx.com/Alice/status/123", None)
    store.close()


def test_twitter_expansion_is_not_repeated(tmp_path, monkeypatch):
    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)

    async def fake_fetch(session, link):
        return _tweet_post(link.status)

    monkeypatch.setattr("qq_bridge.relay.twitter.fetch", fake_fetch)
    asyncio.run(
        relay.handle_matrix_event(
            text_event(body="https://x.com/Alice/status/123")
        )
    )
    job = relay._twitter.get_nowait()
    job["event_id"] = None
    asyncio.run(relay._expand_tweet(job))
    asyncio.run(relay._expand_tweet(job))
    assert len(qq.sent) == 1
    store.close()


def test_twitter_can_be_switched_off(tmp_path):
    relay, store = make_relay(tmp_path, FakeQQ(), twitter=False)
    asyncio.run(
        relay.handle_matrix_event(
            text_event(body="see https://x.com/Alice/status/123")
        )
    )
    assert "https://x.com/Alice/status/123" in relay._queue.get_nowait()["text"]
    assert relay._twitter.empty()
    store.close()


def test_twitter_link_from_qq_is_expanded_as_a_reply(tmp_path):
    relay, store = make_relay(tmp_path, FakeQQ())
    relay._incoming = ROOM
    asyncio.run(
        relay._on_group_message(
            {
                "group_openid": "G",
                "id": "Q7",
                "author": {"member_openid": "m1", "username": "Bob"},
                "content": "see https://x.com/Alice/status/123",
            }
        )
    )
    job = relay._twitter.get_nowait()
    assert job["reply_id"] == "Q7"
    assert job["link"].status == "123"
    store.close()


def test_config_loads_twitter_toggle(tmp_path):
    from qq_bridge.config import load

    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        """
[matrix]
homeserver = "http://hs"
domain = "example.org"
as_token = "as"
hs_token = "hs"
bot_mxid = "@qqbot:example.org"

[qq]
group = "G"
incoming = "#in:example.org"

[[room]]
alias = "#in:example.org"
label = "in"

[twitter]
enabled = false
""",
        encoding="utf-8",
    )
    assert load(cfg_path).twitter is False


def _photo_post():
    from qq_bridge import twitter

    link = twitter.find("https://x.com/Alice/status/123")[0]
    return twitter.Post(
        handle="Alice",
        name="Alice",
        text="the post",
        created=None,
        link=link,
        media=(
            twitter.Media(
                "photo", "https://pbs.twimg.com/media/a.png?name=orig", None
            ),
        ),
        quote=None,
        poll=(),
        sensitive=False,
        replying_to=None,
    )


def test_twitter_expansion_uploads_its_pictures(tmp_path, monkeypatch):
    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    png = (
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
        b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01"
        b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
    )

    async def fake_download(session, attachment, max_bytes=None):
        assert "name=large" in attachment.url
        return png, "image/png"

    monkeypatch.setattr("qq_bridge.relay.twitter.download", fake_download)
    asyncio.run(relay._send_tweet_post(_photo_post(), "G", "Q7"))
    assert qq.sent[0][1].startswith("[Twitter] Alice (@Alice)")
    assert qq.text_replies == [("Q7", 1)]
    assert qq.media == [("G", "FILEINFO")]
    assert qq.uploads == [("G", "tweet.png", 1)]
    assert qq.media_replies == [("Q7", 2)]
    store.close()


def _video_post(kind="video"):
    from qq_bridge import twitter

    link = twitter.find("https://x.com/Alice/status/123")[0]
    return twitter.Post(
        handle="Alice",
        name="Alice",
        text="the post",
        created=None,
        link=link,
        media=(
            twitter.Media(
                kind,
                "https://video.twimg.com/x.mp4",
                "https://pbs.twimg.com/thumb/1.jpg",
            ),
        ),
        quote=None,
        poll=(),
        sensitive=False,
        replying_to=None,
    )


def test_twitter_expansion_uploads_a_video(tmp_path, monkeypatch):
    from qq_bridge import twitter

    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    mp4 = b"\x00\x00\x00\x18ftypmp42" + b"video"

    async def fake_download(session, attachment, max_bytes=None):
        assert attachment == twitter.Attachment(
            "video", "https://video.twimg.com/x.mp4"
        )
        return mp4, "video/mp4"

    monkeypatch.setattr("qq_bridge.relay.twitter.download", fake_download)
    asyncio.run(relay._send_tweet_post(_video_post("gif"), "G", "Q7"))
    assert qq.text_replies == [("Q7", 1)]
    assert qq.uploads == [("G", "tweet.mp4", 2)]
    assert qq.media_replies == [("Q7", 2)]
    store.close()


def test_sensitive_twitter_post_skips_its_media(tmp_path):
    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    post = _photo_post()
    post = post.__class__(**{**post.__dict__, "sensitive": True})
    asyncio.run(relay._send_tweet_post(post, "G", None))
    assert "[sensitive]" in qq.sent[0][1]
    assert qq.media == []
    store.close()


def test_twitter_expansion_is_counted_against_the_event(tmp_path, monkeypatch):
    relay, store = make_relay(tmp_path, FakeQQ())

    async def fake_fetch(session, link):
        return _tweet_post(link.status)

    monkeypatch.setattr("qq_bridge.relay.twitter.fetch", fake_fetch)
    relay._current = 1
    relay._outstanding[1] = 0
    asyncio.run(
        relay.handle_matrix_event(
            text_event(body="https://x.com/Alice/status/123")
        )
    )
    assert relay._outstanding[1] == 2
    store.close()


def test_twitter_marker_survives_a_store_reopen(tmp_path):
    relay, store = make_relay(tmp_path, FakeQQ())
    store.mark_tweet("G", "123")
    store.close()
    reopened = Store(tmp_path / "state.sqlite3")
    assert reopened.tweet_recent("G", "123", 600) is True
    assert reopened.tweet_recent("G", "456", 600) is False
    reopened.close()


def test_twitter_send_failure_keeps_the_event_for_retry(tmp_path):
    from qq_bridge.qq import QQError

    class FailingQQ(FakeQQ):
        async def send_group_text(
            self, group, content, *, reference=None, msg_id=None, msg_seq=1
        ):
            raise QQError(500, "down", status=500)

    relay, store = make_relay(tmp_path, FailingQQ())
    assert asyncio.run(relay._send_tweet_post(_tweet_post(), "G", None)) is False
    store.close()


def test_config_rejects_a_non_boolean_twitter_toggle(tmp_path):
    from qq_bridge.config import ConfigError, load

    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        """
[matrix]
homeserver = "http://hs"
domain = "example.org"
as_token = "as"
hs_token = "hs"
bot_mxid = "@qqbot:example.org"

[qq]
group = "G"
incoming = "#in:example.org"

[[room]]
alias = "#in:example.org"
label = "in"

[twitter]
enabled = "false"
""",
        encoding="utf-8",
    )
    try:
        load(cfg_path)
    except ConfigError as exc:
        assert "twitter.enabled" in str(exc)
    else:
        raise AssertionError("a string twitter.enabled was accepted")


def test_qq_twitter_expansion_is_a_passive_reply(tmp_path):
    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    asyncio.run(relay._send_tweet_post(_tweet_post(), "G", "Q7"))
    assert qq.text_replies == [("Q7", 1)]
    store.close()


def test_matrix_twitter_expansion_is_not_a_passive_reply(tmp_path):
    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    asyncio.run(relay._send_tweet_post(_tweet_post(), "G", None))
    assert qq.text_replies == [(None, 1)]
    store.close()


def test_qq_passive_reply_stops_at_five_parts(tmp_path, monkeypatch):
    from qq_bridge import twitter

    class ManyPicturesQQ(FakeQQ):
        pass

    qq = ManyPicturesQQ()
    relay, store = make_relay(tmp_path, qq)
    link = twitter.find("https://x.com/Alice/status/123")[0]
    post = twitter.Post(
        handle="Alice",
        name="Alice",
        text="x" * 4000,
        created=None,
        link=link,
        media=tuple(
            twitter.Media("photo", f"https://pbs.twimg.com/media/{n}.jpg", None)
            for n in range(4)
        ),
        quote=None,
        poll=(),
        sensitive=False,
        replying_to=None,
    )

    async def fake_download(session, attachment, max_bytes=None):
        return b"image", "image/jpeg"

    monkeypatch.setattr("qq_bridge.relay.twitter.download", fake_download)
    asyncio.run(relay._send_tweet_post(post, "G", "Q7"))
    assert [seq for _, seq in qq.text_replies] == [1, 2, 3]
    assert [seq for _, seq in qq.media_replies] == [4, 5]
    store.close()


def test_an_edit_of_a_text_still_queued_replaces_it(tmp_path):
    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    asyncio.run(relay.handle_matrix_event(text_event("typo") | {"event_id": "$orig"}))
    asyncio.run(relay.handle_matrix_event(edit_event()))
    original = relay._queue.get_nowait()
    asyncio.run(relay._send_text(original))
    relay._finish(original)
    run_edit(relay)
    assert [text for _, text, _ in qq.sent] == ["[M] Alice: fixed"]
    store.close()


def test_an_edit_of_a_recent_text_that_has_not_reached_qq_replaces_it(tmp_path):
    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    relay.matrix.event = lambda room_id, event_id, user_id=None: _async(
        {"event_id": event_id, "sender": "@alice:example.org", "origin_server_ts": 1_000})
    edit = edit_event() | {"origin_server_ts": 61_000}
    asyncio.run(relay.handle_matrix_event(edit))
    run_edit(relay)
    asyncio.run(relay.handle_matrix_event(text_event("typo") | {"event_id": "$orig"}))
    assert [text for _, text, _ in qq.sent] == ["[M] Alice: fixed"] and relay._queue.empty()
    store.close()


def test_an_older_edit_retried_late_does_not_undo_a_newer_one(tmp_path):
    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    store.add_message("Q0", "G", ROOM, "$orig", "REF0", "matrix")
    asyncio.run(relay.handle_matrix_event(edit_event("v2", event_id="$e2") | {"origin_server_ts": 20}))
    run_edit(relay)
    asyncio.run(relay.handle_matrix_event(edit_event("v1", event_id="$e1") | {"origin_server_ts": 10}))
    run_edit(relay)
    assert [text for _, text, _ in qq.sent] == ["[M] Alice: v2"]
    store.close()


def test_a_redaction_while_an_edit_waits_sends_nothing(tmp_path):
    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    store.add_message("Q0", "G", ROOM, "$orig", "REF0", "matrix")
    asyncio.run(relay.handle_matrix_event(edit_event("secret v2")))
    asyncio.run(relay.handle_matrix_event({"room_id": ROOM, "sender": "@alice:example.org",
                                           "type": "m.room.redaction", "redacts": "$orig", "content": {}}))
    run_edit(relay)
    assert qq.sent == [] and qq.deleted == ["Q0"]
    store.close()


def test_an_edit_is_kept_when_the_homeserver_cannot_be_asked(tmp_path):
    from qq_bridge.matrix import MatrixError

    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    store.add_message("Q0", "G", ROOM, "$orig", "REF0", "matrix")

    async def down(room_id, event_id, user_id=None):
        raise MatrixError(502, "bad gateway")

    relay.matrix.event = down
    kept = []
    relay._retry_later = lambda job=None: kept.append(job)
    asyncio.run(relay.handle_matrix_event(edit_event()))
    assert kept == [None] and relay._queue.empty()
    store.close()


def test_a_redaction_whose_recall_may_pass_later_is_kept(tmp_path):
    qq = FakeQQ()
    qq.delete_error = QQError(500, "busy", status=503)
    relay, store = make_relay(tmp_path, qq)
    store.add_message("Q0", "G", ROOM, "$orig", "REF0", "matrix")
    kept = []
    relay._retry_later = lambda job=None: kept.append(job)
    asyncio.run(relay.handle_matrix_event({"room_id": ROOM, "sender": "@alice:example.org",
                                           "type": "m.room.redaction", "redacts": "$orig", "content": {}}))
    assert kept == [None] and store.qq_messages_for_event("$orig")
    store.close()


async def _async(value):
    return value


async def _run_media_loops(relay, until):
    tasks = [
        asyncio.create_task(relay._consume_matrix()),
        asyncio.create_task(relay._send_loop()),
        asyncio.create_task(relay._prepare_loop(relay._images)),
        asyncio.create_task(relay._prepare_loop(relay._videos)),
    ]
    for _ in range(400):
        await asyncio.sleep(0.005)
        if until():
            break
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


def test_discord_inline_custom_emoji_sends_captioned_image(tmp_path):
    qq = FakeQQ()
    uploaded = []

    async def capture_upload(group, data, filename, file_type):
        uploaded.append((filename, file_type))
        return "FILEINFO"

    qq.upload_group_media = capture_upload
    relay, store = make_relay(tmp_path, qq)
    png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
    relay.matrix.download = lambda url, max_bytes=None: _async(png_bytes)
    ev = text_event(
        body="tte，何時加的→",
        sender="@discord_523070793400320000:example.org",
        format="org.matrix.custom.html",
        formatted_body=(
            'tte，何時加的→<img data-mx-emoticon '
            'src="mxc://glyphatlas.org/H4m00AqFfV3mR7dDaaExFXPOxZgmq24Q" '
            'alt=":fumo_reimu_lying:" title=":fumo_reimu_lying:" height="32"/>'
        ),
    )
    seq = store.accept_transaction("t-inline", [ev])[0]
    relay.incoming.put_nowait((seq, ev))
    asyncio.run(_run_media_loops(relay, lambda: not _pending(store)))
    assert qq.order == [
        ("text", "[D] Alice: tte，何時加的→:fumo_reimu_lying:", None),
        ("media", "FILEINFO", None, None),
    ]
    assert uploaded == [("fumo_reimu_lying.png", 1)]
    store.close()


def test_discord_emoji_only_message_is_sent_as_media_with_reply_target(tmp_path):
    qq = FakeQQ()
    uploaded = []

    async def capture_upload(group, data, filename, file_type):
        uploaded.append((filename, file_type))
        return "FILEINFO"

    qq.upload_group_media = capture_upload
    relay, store = make_relay(tmp_path, qq)
    gif_bytes = b"GIF89a" + b"\x00" * 32
    relay.matrix.download = lambda url, max_bytes=None: _async(gif_bytes)
    relay.matrix.authors["$orig"] = "@bob:example.org"
    relay.matrix.names["@bob:example.org"] = "Bob"
    store.add_message("Q1", "G", ROOM, "$orig", "REF1", "matrix")
    ev = text_event(
        body="",
        sender="@discord_42:example.org",
        format="org.matrix.custom.html",
        formatted_body=(
            '<img data-mx-emoticon data-mau-animated-emoji '
            'src="mxc://example.org/spin" alt=":spin:" title=":spin:" height="32"/>'
        ),
        **{"m.relates_to": {"m.in_reply_to": {"event_id": "$orig"}}},
    )
    seq = store.accept_transaction("t-only", [ev])[0]
    relay.incoming.put_nowait((seq, ev))
    asyncio.run(_run_media_loops(relay, lambda: not _pending(store)))
    assert qq.order == [
        ("text", "[D] Alice → Bob:", "REF1"),
        ("media", "FILEINFO", None, None),
    ]
    assert uploaded == [("spin.gif", 1)]
    store.close()


def test_multiple_custom_emojis_are_deduped_and_capped(tmp_path):
    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    imgs = "".join(
        f'<img data-mx-emoticon src="mxc://example.org/e{i}" alt=":e{i}:"/>'
        for i in (1, 1, 2, 3, 4, 5, 6)
    )
    ev = text_event(
        body="hi",
        sender="@discord_1:example.org",
        format="org.matrix.custom.html",
        formatted_body=f"hi {imgs}",
    )
    seq = store.accept_transaction("t-many", [ev])[0]
    relay.incoming.put_nowait((seq, ev))
    asyncio.run(_run_media_loops(relay, lambda: not _pending(store)))
    assert qq.sent == [("G", "[D] Alice: hi :e1::e1::e2::e3::e4::e5::e6:", None)]
    assert len(qq.media) == 4
    assert qq.media_contents == [None, None, None, None]
    assert qq.order[0] == ("text", "[D] Alice: hi :e1::e1::e2::e3::e4::e5::e6:", None)
    store.close()


def test_long_text_with_custom_emoji_sends_chunks_then_emoji_media(tmp_path):
    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    long_text = "a" * 2000
    ev = text_event(
        body=long_text,
        sender="@discord_1:example.org",
        format="org.matrix.custom.html",
        formatted_body=f'{long_text} <img data-mx-emoticon src="mxc://example.org/e1" alt=":e1:"/>',
    )
    seq = store.accept_transaction("t-long", [ev])[0]
    relay.incoming.put_nowait((seq, ev))
    asyncio.run(_run_media_loops(relay, lambda: not _pending(store)))
    assert len(qq.sent) == 2
    assert qq.sent[-1][1].endswith(":e1:")
    assert qq.media == [("G", "FILEINFO")]
    assert qq.media_contents == [None]
    assert qq.order[-1] == ("media", "FILEINFO", None, None)
    store.close()


def test_inline_custom_emoji_falls_back_to_text_when_download_fails(tmp_path):
    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)

    async def fail_download(url, max_bytes=None):
        raise RuntimeError("boom")

    relay.matrix.download = fail_download
    ev = text_event(
        body="look",
        sender="@discord_1:example.org",
        format="org.matrix.custom.html",
        formatted_body='look <img data-mx-emoticon src="mxc://example.org/x" alt=":wow:"/>',
    )
    seq = store.accept_transaction("t-fail", [ev])[0]
    relay.incoming.put_nowait((seq, ev))
    asyncio.run(_run_media_loops(relay, lambda: not _pending(store)))
    assert qq.media == []
    assert qq.sent == [("G", "[D] Alice: look :wow:", None)]
    store.close()


def test_inline_custom_emoji_sends_text_and_image_separately_when_caption_refused(tmp_path):
    class RefuseCaptionedMediaQQ(FakeQQ):
        async def send_group_media(
            self, group, file_info, *, content=None, reference=None, msg_id=None, msg_seq=1
        ):
            if content is not None:
                raise QQError(40034001, "caption not supported", status=400)
            return await super().send_group_media(
                group, file_info, content=content, reference=reference, msg_id=msg_id, msg_seq=msg_seq
            )

    qq = RefuseCaptionedMediaQQ()
    relay, store = make_relay(tmp_path, qq)
    ev = text_event(
        body="look",
        sender="@discord_1:example.org",
        format="org.matrix.custom.html",
        formatted_body='look <img data-mx-emoticon src="mxc://example.org/x" alt=":wow:"/>',
    )
    seq = store.accept_transaction("t-split", [ev])[0]
    relay.incoming.put_nowait((seq, ev))
    asyncio.run(_run_media_loops(relay, lambda: not _pending(store)))
    assert qq.sent == [("G", "[D] Alice: look :wow:", None)]
    assert qq.media == [("G", "FILEINFO")]
    assert qq.media_contents == [None]
    store.close()


def test_edit_preserves_custom_emoji_shortcode(tmp_path):
    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    store.add_message("Q1", "G", ROOM, "$orig", "REF1", "matrix")
    ev = text_event(
        body="* updated",
        **{
            "m.new_content": {
                "msgtype": "m.text",
                "body": "updated",
                "format": "org.matrix.custom.html",
                "formatted_body": 'updated <img data-mx-emoticon src="mxc://example.org/e" alt=":ok:"/>',
            },
            "m.relates_to": {"rel_type": "m.replace", "event_id": "$orig"},
        },
    )
    ev["event_id"] = "$edit-emoji"
    asyncio.run(relay.handle_matrix_event(ev))
    run_edit(relay)
    assert qq.deleted == ["Q1"]
    assert qq.sent[-1][1] == "[M] Alice: updated :ok:"
    store.close()


def test_discord_custom_emoji_reaction_sends_image_with_shortcode_and_reference(tmp_path):
    qq = FakeQQ()
    uploaded = []

    async def capture_upload(group, data, filename, file_type):
        uploaded.append((filename, file_type))
        return "FILEINFO"

    qq.upload_group_media = capture_upload
    relay, store = make_relay(tmp_path, qq)
    gif_bytes = b"GIF89a" + b"\x00" * 32
    relay.matrix.download = lambda url, max_bytes=None: _async(gif_bytes)
    store.add_message("Q9", "G", ROOM, "$orig", "REF9", "matrix")
    ev = reaction_event(
        target="$orig",
        key="mxc://glyphatlas.org/Z76MM1NYIniFHNflgi1WkDl7qOGmXJ9p",
        sender="@discord_523070793400320000:example.org",
        **{
            "com.beeper.reaction.shortcode": ":kusa_lol:",
            "fi.mau.discord.reaction": {
                "id": "1090394409306177556",
                "mxc": "mxc://glyphatlas.org/Z76MM1NYIniFHNflgi1WkDl7qOGmXJ9p",
                "name": "kusa_lol",
            },
        },
    )
    seq = store.accept_transaction("t-react", [ev])[0]
    relay.incoming.put_nowait((seq, ev))
    asyncio.run(_run_media_loops(relay, lambda: not _pending(store)))
    assert qq.order == [
        ("text", "[D] Alice reacted with :kusa_lol:", "REF9"),
        ("media", "FILEINFO", None, None),
    ]
    assert uploaded == [("kusa_lol.gif", 1)]
    store.close()


def test_custom_emoji_reaction_in_same_burst_resolves_inflight_target(tmp_path):
    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    msg = text_event("hello")
    react = reaction_event(
        target="$e",
        key="mxc://example.org/kusa",
        sender="@discord_1:example.org",
        **{"com.beeper.reaction.shortcode": ":kusa:"},
    )
    seq1, seq2 = store.accept_transaction("t-burst", [msg, react])
    relay.incoming.put_nowait((seq1, msg))
    relay.incoming.put_nowait((seq2, react))
    asyncio.run(_run_media_loops(relay, lambda: not _pending(store)))
    assert qq.order == [
        ("text", "[M] Alice: hello", None),
        ("text", "[D] Alice reacted with :kusa:", "REF1"),
        ("media", "FILEINFO", None, None),
    ]
    store.close()


def test_custom_emoji_reaction_falls_back_to_text_when_download_fails(tmp_path):
    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)

    async def fail_download(url, max_bytes=None):
        raise RuntimeError("offline")

    relay.matrix.download = fail_download
    store.add_message("Q9", "G", ROOM, "$orig", "REF9", "matrix")
    ev = reaction_event(
        target="$orig",
        key="mxc://example.org/kusa",
        sender="@discord_1:example.org",
        **{"com.beeper.reaction.shortcode": ":kusa:"},
    )
    seq = store.accept_transaction("t-react-fail", [ev])[0]
    relay.incoming.put_nowait((seq, ev))
    asyncio.run(_run_media_loops(relay, lambda: not _pending(store)))
    assert qq.media == []
    assert qq.sent == [("G", "[D] Alice reacted with :kusa:", "REF9")]
    store.close()


def test_telegram_forwarded_image_preserves_forwarder_and_quote_caption(tmp_path):
    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    body = "Forwarded message from Kit Tsang\n\n> 這是產出來的字"
    ev = {
        "room_id": ROOM,
        "sender": "@telegram_221229384:example.org",
        "type": "m.room.message",
        "event_id": "$fwd-img",
        "content": {
            "msgtype": "m.image",
            "url": "mxc://example.org/img",
            "filename": "image.jpg",
            "body": body,
            "format": "org.matrix.custom.html",
            "formatted_body": (
                "Forwarded message from <strong>Kit Tsang</strong><br>"
                "<blockquote data-telegram-forward>這是產出來的字</blockquote>"
            ),
            "info": {"mimetype": "image/jpeg", "w": 1169, "h": 969},
        },
    }
    seq = store.accept_transaction("t-fwd-img", [ev])[0]
    relay.incoming.put_nowait((seq, ev))
    asyncio.run(_run_media_loops(relay, lambda: not _pending(store)))
    assert qq.order == [
        ("text", "[T] Alice: 转发自 Kit Tsang 的消息\n\n> 這是產出來的字", None),
        ("media", "FILEINFO", None, None),
    ]
    store.close()


def test_telegram_forwarded_image_without_caption_strips_empty_quote_marker(tmp_path):
    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    ev = {
        "room_id": ROOM,
        "sender": "@telegram_221229384:example.org",
        "type": "m.room.message",
        "event_id": "$fwd-empty",
        "content": {
            "msgtype": "m.image",
            "url": "mxc://example.org/img",
            "filename": "image.jpg",
            "body": "Forwarded message from Kit Tsang\n\n> ",
            "info": {"mimetype": "image/jpeg"},
        },
    }
    seq = store.accept_transaction("t-fwd-empty", [ev])[0]
    relay.incoming.put_nowait((seq, ev))
    asyncio.run(_run_media_loops(relay, lambda: not _pending(store)))
    assert qq.order == [
        ("text", "[T] Alice: 转发自 Kit Tsang 的消息", None),
        ("media", "FILEINFO", None, None),
    ]
    store.close()


def test_uncaptioned_image_and_sticker_keep_speaker_only_caption(tmp_path):
    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    img_ev = {
        "room_id": ROOM,
        "sender": "@telegram_1:example.org",
        "type": "m.room.message",
        "event_id": "$plain-img",
        "content": {
            "msgtype": "m.image",
            "url": "mxc://example.org/img",
            "filename": "image.jpg",
            "body": "image.jpg",
            "info": {"mimetype": "image/jpeg"},
        },
    }
    sticker_ev = {
        "room_id": ROOM,
        "sender": "@bigfatfish:example.org",
        "type": "m.sticker",
        "event_id": "$stk",
        "content": {
            "url": "mxc://example.org/stk",
            "filename": "fish.png",
            "body": "laughing hard",
            "info": {"mimetype": "image/png"},
        },
    }
    seqs = store.accept_transaction("t-plain-stk", [img_ev, sticker_ev])
    relay.incoming.put_nowait((seqs[0], img_ev))
    relay.incoming.put_nowait((seqs[1], sticker_ev))
    asyncio.run(_run_media_loops(relay, lambda: not _pending(store)))
    assert qq.order == [
        ("text", "[T] Alice:", None),
        ("media", "FILEINFO", None, None),
        ("text", "[M] Alice:", None),
        ("media", "FILEINFO", None, None),
    ]
    store.close()


def test_long_media_caption_and_audio_caption_are_sent_as_text(tmp_path):
    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    long_caption = "Forwarded message from Kit Tsang\n\n> " + ("字" * 2000)
    long_ev = {
        "room_id": ROOM,
        "sender": "@telegram_1:example.org",
        "type": "m.room.message",
        "event_id": "$long-cap",
        "content": {
            "msgtype": "m.image",
            "url": "mxc://example.org/img",
            "filename": "image.jpg",
            "body": long_caption,
            "info": {"mimetype": "image/jpeg"},
        },
    }
    audio_ev = {
        "room_id": ROOM,
        "sender": "@telegram_1:example.org",
        "type": "m.room.message",
        "event_id": "$aud-cap",
        "content": {
            "msgtype": "m.audio",
            "url": "mxc://example.org/a",
            "filename": "voice.ogg",
            "body": "Forwarded message from Kit Tsang\n\n> voice note",
            "info": {"mimetype": "audio/ogg"},
        },
    }
    seqs = store.accept_transaction("t-long-aud", [long_ev, audio_ev])
    relay.incoming.put_nowait((seqs[0], long_ev))
    relay.incoming.put_nowait((seqs[1], audio_ev))
    asyncio.run(_run_media_loops(relay, lambda: not _pending(store)))
    assert qq.media_contents == [None, None]
    assert len(qq.sent) == 3
    assert qq.order[0][0] == "text"
    assert qq.order[0][1].startswith("[T] Alice: 转发自 Kit Tsang 的消息")
    assert qq.order[1][0] == "text"
    assert qq.order[2] == ("media", "FILEINFO", None, None)
    assert qq.order[3] == ("text", "[T] Alice: 转发自 Kit Tsang 的消息\n\n> voice note", None)
    assert qq.order[4] == ("media", "FILEINFO", None, None)
    store.close()


def test_forwarded_image_keeps_quote_when_media_download_fails(tmp_path):
    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)

    async def fail_download(url, max_bytes=None):
        raise RuntimeError("offline")

    relay.matrix.download = fail_download
    ev = {
        "room_id": ROOM,
        "sender": "@telegram_1:example.org",
        "type": "m.room.message",
        "event_id": "$fwd-fail",
        "content": {
            "msgtype": "m.image",
            "url": "mxc://example.org/img",
            "filename": "image.jpg",
            "body": "Forwarded message from Kit Tsang\n\n> 這是產出來的字",
            "info": {"mimetype": "image/jpeg"},
        },
    }
    seq = store.accept_transaction("t-fwd-fail", [ev])[0]
    relay.incoming.put_nowait((seq, ev))
    asyncio.run(_run_media_loops(relay, lambda: not _pending(store)))
    assert qq.media == []
    assert qq.sent == [
        (
            "G",
            "[T] Alice: 转发自 Kit Tsang 的消息\n\n> 這是產出來的字\n[image “image.jpg” (JPG): not accepted by QQ]",
            None,
        )
    ]
    store.close()


def test_audio_media_resumes_after_restart_without_duplicating_sent_caption(tmp_path):
    class FailMediaQQ(FakeQQ):
        async def send_group_media(self, *args, **kwargs):
            raise QQError(502, "busy", status=502)

    qq1 = FailMediaQQ()
    relay1, store = make_relay(tmp_path, qq1)
    ev = {
        "room_id": ROOM,
        "sender": "@telegram_1:example.org",
        "type": "m.room.message",
        "event_id": "$aud-resume",
        "content": {
            "msgtype": "m.audio",
            "url": "mxc://example.org/a",
            "filename": "voice.ogg",
            "body": "Forwarded message from Kit Tsang\n\n> voice note",
            "info": {"mimetype": "audio/ogg"},
        },
    }
    (seq,) = store.accept_transaction("t-aud-resume", [ev])
    relay1.incoming.put_nowait((seq, ev))
    asyncio.run(_run_media_loops(relay1, lambda: bool(qq1.sent) and not relay1._outstanding))
    assert qq1.sent == [
        ("G", "[T] Alice: 转发自 Kit Tsang 的消息\n\n> voice note", None)
    ]
    assert qq1.media == [] and _pending(store)

    qq2 = FakeQQ()
    relay2 = Relay(relay1.cfg, store, FakeMatrix(), qq2)
    relay2._labels = dict(relay1._labels)
    relay2._claim_pending(idle=0)
    asyncio.run(_run_media_loops(relay2, lambda: not _pending(store)))
    assert qq2.sent == []
    assert qq2.media == [("G", "FILEINFO")]
    store.close()


def test_forwarded_caption_with_emoji_preserves_quote_and_literal_gt_caption_kept(tmp_path):
    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    fwd_body = "Forwarded message from Kit Tsang\n\n> hi :wave:"
    fwd_ev = {
        "room_id": ROOM,
        "sender": "@telegram_1:example.org",
        "type": "m.room.message",
        "event_id": "$fwd-emoji",
        "content": {
            "msgtype": "m.image",
            "url": "mxc://example.org/img",
            "filename": "image.jpg",
            "body": fwd_body,
            "format": "org.matrix.custom.html",
            "formatted_body": (
                "Forwarded message from <strong>Kit Tsang</strong><br>"
                '<blockquote data-telegram-forward>hi '
                '<img data-mx-emoticon src="mxc://example.org/w" alt=":wave:"/></blockquote>'
            ),
            "info": {"mimetype": "image/jpeg"},
        },
    }
    gt_ev = {
        "room_id": ROOM,
        "sender": "@discord_1:example.org",
        "type": "m.room.message",
        "event_id": "$gt-cap",
        "content": {
            "msgtype": "m.image",
            "url": "mxc://example.org/img2",
            "filename": "pic.png",
            "body": ">",
            "info": {"mimetype": "image/png"},
        },
    }
    seqs = store.accept_transaction("t-quote-gt", [fwd_ev, gt_ev])
    relay.incoming.put_nowait((seqs[0], fwd_ev))
    relay.incoming.put_nowait((seqs[1], gt_ev))
    asyncio.run(_run_media_loops(relay, lambda: not _pending(store)))
    assert qq.order == [
        ("text", "[T] Alice: 转发自 Kit Tsang 的消息\n\n> hi :wave:", None),
        ("media", "FILEINFO", None, None),
        ("text", "[D] Alice: >", None),
        ("media", "FILEINFO", None, None),
    ]
    store.close()


def test_captioned_media_fallback_retries_transient_bare_media_send(tmp_path):
    class FlakySplitQQ(FakeQQ):
        def __init__(self):
            super().__init__()
            self.bare_attempts = 0

        async def send_group_media(
            self, group, file_info, *, content=None, reference=None, msg_id=None, msg_seq=1
        ):
            self.bare_attempts += 1
            if self.bare_attempts == 1:
                raise QQError(502, "busy", status=502)
            return await super().send_group_media(
                group, file_info, content=content, reference=reference, msg_id=msg_id, msg_seq=msg_seq
            )

    qq = FlakySplitQQ()
    relay, store = make_relay(tmp_path, qq)
    ev = {
        "room_id": ROOM,
        "sender": "@telegram_1:example.org",
        "type": "m.room.message",
        "event_id": "$split-retry",
        "content": {
            "msgtype": "m.image",
            "url": "mxc://example.org/img",
            "filename": "image.jpg",
            "body": "Forwarded message from Kit Tsang\n\n> 這是產出來的字",
            "info": {"mimetype": "image/jpeg"},
        },
    }
    (seq,) = store.accept_transaction("t-split-retry", [ev])
    relay.incoming.put_nowait((seq, ev))
    asyncio.run(_run_media_loops(relay, lambda: not _pending(store)))
    assert qq.order == [
        ("text", "[T] Alice: 转发自 Kit Tsang 的消息\n\n> 這是產出來的字", None),
        ("media", "FILEINFO", None, None),
    ]
    assert qq.bare_attempts == 2
    store.close()


def test_superseded_emoji_does_not_deadlock_image_prepare_lane(tmp_path):
    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    first = text_event(
        body="",
        sender="@discord_1:example.org",
        format="org.matrix.custom.html",
        formatted_body='<img data-mx-emoticon src="mxc://example.org/e1" alt=":e1:"/>',
    ) | {"event_id": "$e1"}
    second = text_event(
        body="next",
        sender="@discord_1:example.org",
        format="org.matrix.custom.html",
        formatted_body='next <img data-mx-emoticon src="mxc://example.org/e2" alt=":e2:"/>',
    ) | {"event_id": "$e2"}

    async def go():
        seq1, seq2 = store.accept_transaction("t-deadlock", [first, second])
        relay._current = seq1
        relay._outstanding[seq1] = 0
        await relay.handle_matrix_event(first)
        relay._current = seq2
        relay._outstanding[seq2] = 0
        await relay.handle_matrix_event(second)
        relay._current = None
        # Supersede $e1 after its media job is already queued in the prepare lane.
        store.supersede("$e1", "edited")
        tasks = [
            asyncio.create_task(relay._send_loop()),
            asyncio.create_task(relay._prepare_loop(relay._images)),
        ]
        for _ in range(400):
            await asyncio.sleep(0.005)
            if not _pending(store):
                break
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    asyncio.run(go())
    assert not _pending(store)
    assert qq.order == [
        ("text", "[D] Alice: next :e2:", None),
        ("media", "FILEINFO", None, None),
    ]
    store.close()


def test_redaction_during_emoji_prepare_drops_before_sending(tmp_path):
    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    ev = text_event(
        body="",
        sender="@discord_1:example.org",
        format="org.matrix.custom.html",
        formatted_body='<img data-mx-emoticon src="mxc://example.org/e1" alt=":e1:"/>',
    ) | {"event_id": "$e-red"}

    async def slow_download(url, max_bytes=None):
        store.supersede("$e-red", "redacted")
        return b"\x89PNG\r\n\x1a\n" + b"\x00" * 32

    relay.matrix.download = slow_download
    seq = store.accept_transaction("t-red", [ev])[0]
    relay.incoming.put_nowait((seq, ev))
    asyncio.run(_run_media_loops(relay, lambda: not _pending(store)))
    assert qq.media == [] and qq.sent == []
    store.close()


def test_reaction_waits_for_slow_deferred_inline_emoji_target(tmp_path, monkeypatch):
    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    monkeypatch.setattr("qq_bridge.relay.MEDIA_WAIT", 0.01)

    async def slow_download(url, max_bytes=None):
        await asyncio.sleep(0.05)
        return b"\x89PNG\r\n\x1a\n" + b"\x00" * 32

    relay.matrix.download = slow_download
    msg = text_event(
        body="",
        sender="@discord_1:example.org",
        format="org.matrix.custom.html",
        formatted_body='<img data-mx-emoticon src="mxc://example.org/e1" alt=":e1:"/>',
    ) | {"event_id": "$slow"}
    react = reaction_event(target="$slow", key="👍", event_id="$r-slow")
    seq1, seq2 = store.accept_transaction("t-slow", [msg, react])
    relay.incoming.put_nowait((seq1, msg))
    relay.incoming.put_nowait((seq2, react))
    asyncio.run(_run_media_loops(relay, lambda: not _pending(store)))
    assert qq.order == [
        ("text", "[D] Alice:", None),
        ("media", "FILEINFO", None, None),
        ("text", "[M] Alice reacted with 👍", "REF1"),
    ]
    store.close()


def test_reaction_does_not_send_orphan_bare_image_when_text_fallback_fails(tmp_path):
    class RejectBothQQ(FakeQQ):
        async def send_group_media(self, group, file_info, *, content=None, reference=None, **kwargs):
            if content is not None:
                raise QQError(40034001, "caption refused", status=400)
            return await super().send_group_media(group, file_info, content=content, reference=reference, **kwargs)

        async def send_group_text(self, group, content, *, reference=None, **kwargs):
            raise QQError(400, "reference refused", status=400)

    qq = RejectBothQQ()
    relay, store = make_relay(tmp_path, qq)
    store.add_message("Q9", "G", ROOM, "$orig", "REF9", "matrix")
    ev = reaction_event(
        target="$orig",
        key="mxc://example.org/kusa",
        sender="@discord_1:example.org",
        **{"com.beeper.reaction.shortcode": ":kusa:"},
    )
    seq = store.accept_transaction("t-orphan", [ev])[0]
    relay.incoming.put_nowait((seq, ev))
    asyncio.run(_run_media_loops(relay, lambda: not _pending(store)))
    assert qq.media == [] and qq.sent == []
    store.close()


def test_emoji_only_permanent_upload_failure_falls_back_to_shortcode_text(tmp_path):
    class RejectUploadQQ(FakeQQ):
        async def upload_group_media(self, group, data, filename, file_type):
            raise QQError(400, "bad image", status=400)

    qq = RejectUploadQQ()
    relay, store = make_relay(tmp_path, qq)
    ev = text_event(
        body="",
        sender="@discord_1:example.org",
        format="org.matrix.custom.html",
        formatted_body='<img data-mx-emoticon src="mxc://example.org/x" alt=":fumo:"/>',
    )
    seq = store.accept_transaction("t-emoji-fail", [ev])[0]
    relay.incoming.put_nowait((seq, ev))
    asyncio.run(_run_media_loops(relay, lambda: not _pending(store)))
    assert qq.media == []
    assert qq.sent == [("G", "[D] Alice: :fumo:", None)]
    store.close()


def test_redacted_media_after_label_does_not_send_attachment(tmp_path):
    from qq_bridge.fit import QQ_IMAGE, Prepared

    class RedactDuringLabelQQ(FakeQQ):
        async def send_group_text(self, group, content, *, reference=None, msg_id=None, msg_seq=1):
            res = await super().send_group_text(
                group, content, reference=reference, msg_id=msg_id, msg_seq=msg_seq
            )
            store.supersede("$img", "redacted")
            return res

    qq = RedactDuringLabelQQ()
    relay, store = make_relay(tmp_path, qq)
    _run_media(
        relay,
        {"msgtype": "m.image", "url": "mxc://x/y"},
        Prepared(b"img", "a.png", QQ_IMAGE),
    )
    assert qq.sent == [("G", "[M] Alice:", None)]
    assert qq.media == []
    store.close()


def test_custom_reaction_resumes_image_after_label_sent(tmp_path):
    class FlakyMediaQQ(FakeQQ):
        def __init__(self):
            super().__init__()
            self.fail_media = True

        async def send_group_media(self, group, file_info, *, content=None, reference=None, **kwargs):
            if self.fail_media:
                raise QQError(500, "down", status=500)
            return await super().send_group_media(
                group, file_info, content=content, reference=reference, **kwargs
            )

    qq = FlakyMediaQQ()
    relay, store = make_relay(tmp_path, qq)
    store.add_message("Q9", "G", ROOM, "$orig", "REF9", "matrix")
    ev = reaction_event(
        target="$orig",
        key="mxc://example.org/kusa",
        sender="@discord_1:example.org",
        event_id="$rx-resume",
        **{"com.beeper.reaction.shortcode": ":kusa:"},
    )
    seq = store.accept_transaction("t-rx-resume", [ev])[0]
    relay.incoming.put_nowait((seq, ev))
    asyncio.run(_run_media_loops(relay, lambda: bool(qq.sent) and not relay._outstanding))
    assert qq.order == [("text", "[D] Alice reacted with :kusa:", "REF9")]
    assert _pending(store)

    qq.fail_media = False
    relay2, _ = make_relay(tmp_path, qq)
    relay2.store = store
    relay2._claim_pending(0)
    asyncio.run(_run_media_loops(relay2, lambda: not _pending(store)))
    assert qq.order == [
        ("text", "[D] Alice reacted with :kusa:", "REF9"),
        ("media", "FILEINFO", None, None),
    ]
    store.close()


def test_format_refusal_on_multi_emoji_preserves_order(tmp_path):
    from qq_bridge.fit import QQ_IMAGE, Prepared

    class OrderQQ(FakeQQ):
        def __init__(self):
            super().__init__()
            self.refused_a = False

        async def upload_group_media(self, group, data, filename, file_type):
            return filename

        async def send_group_media(self, group, file_info, *, content=None, reference=None, **kwargs):
            if file_info == "a.png" and not self.refused_a:
                self.refused_a = True
                raise QQError(40034002, "format", status=400)
            return await super().send_group_media(
                group, file_info, content=content, reference=reference, **kwargs
            )

    qq = OrderQQ()
    relay, store = make_relay(tmp_path, qq)

    async def fake_prepare(job):
        name = job["content"]["filename"]
        if job.get("force"):
            name = name.replace(".png", ".jpg")
        return Prepared(b"img", name, QQ_IMAGE)

    relay._prepare_media = fake_prepare
    ev = text_event(
        body="",
        sender="@discord_1:example.org",
        format="org.matrix.custom.html",
        formatted_body=(
            '<img data-mx-emoticon src="mxc://example.org/a" alt=":a:"/>'
            '<img data-mx-emoticon src="mxc://example.org/b" alt=":b:"/>'
        ),
    ) | {"event_id": "$multi-refuse"}
    seq = store.accept_transaction("t-multi-refuse", [ev])[0]
    relay.incoming.put_nowait((seq, ev))
    asyncio.run(_run_media_loops(relay, lambda: not _pending(store)))
    assert qq.order == [
        ("text", "[D] Alice:", None),
        ("media", "a.jpg", None, None),
        ("media", "b.png", None, None),
    ]
    store.close()


def test_replay_does_not_resend_media_when_label_was_refused_or_sender_renamed(tmp_path):
    from qq_bridge.fit import QQ_IMAGE, Prepared

    class LabelRefusingQQ(FakeQQ):
        async def send_group_text(self, group, content, *, reference=None, **kwargs):
            raise QQError(304003, "URL not allowed", status=400)

    qq = LabelRefusingQQ()
    relay, store = make_relay(tmp_path, qq)
    ev = {
        "room_id": ROOM,
        "sender": "@alice:example.org",
        "type": "m.room.message",
        "event_id": "$img",
        "content": {"msgtype": "m.image", "url": "mxc://x/y"},
    }
    _run_media(relay, ev["content"], Prepared(b"img", "a.png", QQ_IMAGE))
    assert len(qq.media) == 1
    # Replay must recognize media_progress.done and not resend the image.
    asyncio.run(relay.handle_matrix_event(ev))
    assert relay._queue.empty()

    # Renamed sender after caption chunks still resumes the pending attachment.
    qq2 = FakeQQ()
    relay2, store2 = make_relay(tmp_path, qq2)
    store2.note_media_progress("$renamed", labels_sent=2, labels_done=True, media_sent=0, done=False)
    store2.add_message("Q1", "G", ROOM, "$renamed", None, "matrix")
    store2.add_message("Q2", "G", ROOM, "$renamed", None, "matrix")

    async def down_member(*_args, **_kwargs):
        raise asyncio.TimeoutError()

    relay2.matrix.member = down_member
    ev2 = {
        "room_id": ROOM,
        "sender": "@alice:example.org",
        "type": "m.room.message",
        "event_id": "$renamed",
        "content": {"msgtype": "m.image", "url": "mxc://x/y"},
    }
    # Resume enqueues without hitting member lookup (so timeout cannot clear pending).
    asyncio.run(relay2.handle_matrix_event(ev2))
    job = relay2._queue.get_nowait()
    assert job["skip_label"] is True
    store.close()
    store2.close()


def test_single_inline_emoji_reply_resolves_inflight_quote_and_unquoted_fallback(tmp_path):
    class RefuseRefOnceQQ(FakeQQ):
        async def send_group_text(self, group, content, *, reference=None, **kwargs):
            if reference == "REF-BAD":
                raise QQError(400, "bad ref", status=400)
            return await super().send_group_text(group, content, reference=reference, **kwargs)

    qq = RefuseRefOnceQQ()
    relay, store = make_relay(tmp_path, qq)
    target = text_event(body="hello") | {"event_id": "$target"}
    reply = text_event(
        body="nice",
        sender="@discord_1:example.org",
        format="org.matrix.custom.html",
        formatted_body='nice <img data-mx-emoticon src="mxc://example.org/e1" alt=":e1:"/>',
        **{"m.relates_to": {"m.in_reply_to": {"event_id": "$target"}}},
    ) | {"event_id": "$reply-inline"}
    seqs = store.accept_transaction("t-inline-quote", [target, reply])
    for seq, ev in zip(seqs, [target, reply]):
        relay.incoming.put_nowait((seq, ev))
    asyncio.run(_run_media_loops(relay, lambda: not _pending(store)))
    assert qq.order == [
        ("text", "[M] Alice: hello", None),
        ("text", "[D] Alice: nice :e1:", "REF1"),
        ("media", "FILEINFO", None, None),
    ]

    # When QQ refuses the reply reference, inline-emoji text falls back unquoted.
    store.add_message("QB", "G", ROOM, "$bad", "REF-BAD", "matrix")
    reply2 = text_event(
        body="yo",
        sender="@discord_1:example.org",
        format="org.matrix.custom.html",
        formatted_body='yo <img data-mx-emoticon src="mxc://example.org/e2" alt=":e2:"/>',
        **{"m.relates_to": {"m.in_reply_to": {"event_id": "$bad"}}},
    ) | {"event_id": "$reply-inline-2"}
    seq2 = store.accept_transaction("t-inline-fallback", [reply2])[0]
    relay.incoming.put_nowait((seq2, reply2))
    asyncio.run(_run_media_loops(relay, lambda: not _pending(store)))
    assert qq.order[-2:] == [
        ("text", "[D] Alice: yo :e2:", None),
        ("media", "FILEINFO", None, None),
    ]
    store.close()


def test_slow_inline_emoji_reattaches_speaker_label_after_intervening_message(tmp_path, monkeypatch):
    monkeypatch.setattr("qq_bridge.relay.MEDIA_WAIT", 0.01)
    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    relay.matrix.names["@bob:example.org"] = "Bob"
    release = asyncio.Event()

    async def slow_download(url, limit):
        await release.wait()
        return b"\x89PNG\r\n\x1a\n" + b"\x00" * 32

    relay.matrix.download = slow_download
    alice = text_event(
        body="hi",
        sender="@alice:example.org",
        format="org.matrix.custom.html",
        formatted_body='hi <img data-mx-emoticon src="mxc://example.org/a" alt=":a:"/>',
    ) | {"event_id": "$alice-inline"}
    bob = text_event(body="bob msg", sender="@bob:example.org") | {"event_id": "$bob-msg"}
    seqs = store.accept_transaction("t-interleave", [alice, bob])
    for seq, ev in zip(seqs, [alice, bob]):
        relay.incoming.put_nowait((seq, ev))

    async def go():
        tasks = [
            asyncio.create_task(relay._consume_matrix()),
            asyncio.create_task(relay._send_loop()),
            asyncio.create_task(relay._prepare_loop(relay._images)),
        ]
        for _ in range(200):
            await asyncio.sleep(0.01)
            if len(qq.sent) >= 2:
                release.set()
            if not _pending(store):
                break
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    asyncio.run(go())
    assert qq.order == [
        ("text", "[M] Alice: hi :a:", None),
        ("text", "[M] Bob: bob msg", None),
        ("text", "[M] Alice:", None),
        ("media", "FILEINFO", None, None),
    ]
    store.close()


def test_emoji_only_permanent_send_and_second_emoji_failures_send_shortcodes(tmp_path):
    class RejectFirstSendQQ(FakeQQ):
        async def send_group_media(self, group, file_info, *, content=None, reference=None, **kwargs):
            raise QQError(400, "rejected", status=400)

    qq = RejectFirstSendQQ()
    relay, store = make_relay(tmp_path, qq)

    async def download_fail_second(url, limit):
        if url.endswith("/b"):
            raise RuntimeError("broken")
        return b"\x89PNG\r\n\x1a\n" + b"\x00" * 32

    relay.matrix.download = download_fail_second
    ev = text_event(
        body="",
        sender="@discord_1:example.org",
        event_id="$two-fail",
        format="org.matrix.custom.html",
        formatted_body=(
            '<img data-mx-emoticon src="mxc://example.org/a" alt=":a:"/>'
            '<img data-mx-emoticon src="mxc://example.org/b" alt=":b:"/>'
        ),
    )
    seq = store.accept_transaction("t-two-fail", [ev])[0]
    relay.incoming.put_nowait((seq, ev))
    asyncio.run(_run_media_loops(relay, lambda: not _pending(store)))
    assert qq.order == [
        ("text", "[D] Alice:", None),
        ("text", ":a:", None),
        ("text", ":b:", None),
    ]
    store.close()


def test_failed_forced_reencode_sends_failure_notice_after_label(tmp_path):
    from qq_bridge.fit import QQ_IMAGE, Prepared, Unfit

    class FormatRefuseQQ(FakeQQ):
        async def send_group_media(self, group, file_info, *, content=None, reference=None, **kwargs):
            raise QQError(40034002, "format", status=400)

    qq = FormatRefuseQQ()
    relay, store = make_relay(tmp_path, qq)

    async def fail_reencode(job):
        raise Unfit("not accepted by QQ")

    relay._prepare_media = fail_reencode
    _run_media(
        relay,
        {"msgtype": "m.image", "url": "mxc://x/y"},
        Prepared(b"img", "a.webp", QQ_IMAGE),
    )
    assert qq.order == [
        ("text", "[M] Alice:", None),
        ("text", "[image not accepted by QQ]", None),
    ]
    store.close()


def test_exhausted_daily_quota_defers_before_uploading(tmp_path):
    from qq_bridge.fit import QQ_IMAGE, Prepared
    from qq_bridge.ratelimit import RateLimiter

    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    limiter = RateLimiter(20, 0)
    relay._group_limiters["G"] = limiter
    _run_media(
        relay,
        {"msgtype": "m.image", "url": "mxc://x/y"},
        Prepared(b"img", "a.png", QQ_IMAGE),
    )
    assert qq.uploads == []
    assert qq.sent == []
    assert qq.media == []
    store.close()


def test_unknown_qq_gateway_event_is_logged_at_info_with_secrets_redacted(tmp_path, caplog):
    import logging

    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    with caplog.at_level(logging.INFO, logger="qq_bridge.relay"):
        asyncio.run(
            relay.on_qq_event(
                "GROUP_MESSAGE_DELETE",
                {
                    "id": "M1",
                    "group_openid": "G",
                    "author": {"username": "Alice"},
                    "auth_token": "secret-top",
                    "attachments": [{"url": "https://example.invalid/file?token=url-secret"}],
                    "message_scene": {
                        "source": "recall",
                        "ext": ["msg_idx=REF1", "auth_token=secret-ext", "edit_flag=1"],
                    },
                },
            )
        )
    assert any(
        "QQ event GROUP_MESSAGE_DELETE:" in rec.message
        and '"id": "M1"' in rec.message
        and '"username": "Alice"' in rec.message
        and "secret-top" not in rec.message
        and "secret-ext" not in rec.message
        and "url-secret" not in rec.message
        and '"ext_keys": ["edit_flag", "msg_idx"]' in rec.message
        for rec in caplog.records
    )
    store.close()


def test_group_message_logs_nonstandard_keys_and_scene_ext_without_secrets(tmp_path, caplog):
    import logging

    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    with caplog.at_level(logging.INFO, logger="qq_bridge.relay"):
        asyncio.run(
            relay.on_qq_event(
                "GROUP_MESSAGE_CREATE",
                {
                    "id": "M2",
                    "group_openid": "G",
                    "author": {"member_openid": "U1", "username": "Alice"},
                    "content": "hello",
                    "message_type": {"token": "nested-secret"},
                    "edited_timestamp": "2026-11-26T00:00:00Z",
                    "message_scene": {
                        "source": "edit\ninjected",
                        "ext": [
                            "msg_idx=REF2",
                            "auth_token=secret-token",
                            "edit_seq=2",
                        ],
                    },
                },
            )
        )
        # Malformed non-list ext must not crash message handling.
        asyncio.run(
            relay.on_qq_event(
                "GROUP_MESSAGE_CREATE",
                {
                    "id": "M3",
                    "group_openid": "G",
                    "author": {"member_openid": "U1", "username": "Alice"},
                    "content": "!qq status",
                    "message_scene": {"ext": 1},
                },
            )
        )
    assert any(
        "QQ GROUP_MESSAGE_CREATE" in rec.message
        and "\n" not in rec.message
        and "scene=edit injected" in rec.message
        and "ext_keys=['edit_seq']" in rec.message
        and "extra_keys=['edited_timestamp']" in rec.message
        and "secret-token" not in rec.message
        and "nested-secret" not in rec.message
        for rec in caplog.records
    )
    assert not relay._queue.empty()
    store.close()


def test_qq_forwarded_record_downloads_and_uploads_trusted_images(tmp_path):
    class FakeResp:
        def __init__(self, status: int, body: bytes, content_type: str = "image/jpeg", location: str = ""):
            self.status = status
            self._body = body
            self.headers = {"content-type": content_type}
            if location:
                self.headers["location"] = location

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def read(self):
            return self._body

    class FakeSession:
        def __init__(self):
            self.requested: list[tuple[str, dict]] = []

        def get(self, url, **kwargs):
            self.requested.append((url, kwargs))
            return FakeResp(200, b"\xff\xd8\xff\xe0img", "image/jpeg")

    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    relay._incoming = ROOM
    session = FakeSession()
    relay.matrix.session = session
    uploaded: list[tuple[bytes, str, str, str]] = []

    async def fake_upload(data, content_type, filename, user_id):
        uploaded.append((data, content_type, filename, user_id))
        return f"mxc://example.org/{len(uploaded)}"

    relay.matrix.upload = fake_upload
    raw = (
        "[群聊的聊天记录]\n"
        "=== 消息 1 ===\n"
        "[消息内容] 字形不符\n"
        "[发送者] 玄晖allen\n"
        "[附件1] 类型:图片 文件名:a.jpg 尺寸:100x200 大小:10KB "
        "URL:https://multimedia.nt.qq.com.cn/download?appid=1407&fileid=F1&rkey=R1&spec=0\n"
        "[附件2] 类型:图片 文件名:b.jpg 尺寸:300x400 大小:20KB "
        "URL:https://multimedia.nt.qq.com.cn/download?appid=1407&fileid=F2&rkey=R2&spec=0\n\n"
        "=== 消息 2 ===\n"
        "[消息内容] 字形不符\n"
        "[发送者] 玄晖allen\n"
        "[附件1] 类型:图片 文件名:a.jpg 尺寸:100x200 大小:10KB "
        "URL:https://multimedia.nt.qq.com.cn/download?appid=1407&fileid=F1&rkey=R3&spec=0\n"
        "[附件2] 类型:图片 文件名:b.jpg 尺寸:300x400 大小:20KB "
        "URL:https://multimedia.nt.qq.com.cn/download?appid=1407&fileid=F2&rkey=R4&spec=0\n"
    )
    asyncio.run(
        relay.on_qq_event(
            "GROUP_MESSAGE_CREATE",
            {
                "id": "QQ-FWD-1",
                "group_openid": "G",
                "author": {"member_openid": "U1", "username": "玄晖allen"},
                "content": raw,
            },
        )
    )
    assert len(session.requested) == 2
    assert all(kwargs.get("allow_redirects") is False for _, kwargs in session.requested)
    assert [name for _, _, name, _ in uploaded] == ["a.jpg", "b.jpg"]
    assert len(relay.matrix.sent) == 3
    assert relay.matrix.sent[0][2]["msgtype"] == "m.text"
    assert relay.matrix.sent[0][2]["body"] == "轉發的聊天記錄 · 群聊的聊天记录\n> 玄晖allen: 字形不符\n（轉發到此為止）"
    assert relay.matrix.sent[1][2]["msgtype"] == "m.image"
    assert relay.matrix.sent[1][2]["url"] == "mxc://example.org/1"
    assert relay.matrix.sent[1][2]["info"]["w"] == 100
    assert relay.matrix.sent[2][2]["msgtype"] == "m.image"
    assert relay.matrix.sent[2][2]["url"] == "mxc://example.org/2"
    store.close()


def test_qq_forwarded_record_handles_relative_redirect_html_rejection_and_failure_notice(tmp_path):
    class FakeContent:
        def __init__(self, body: bytes):
            self._body = body

        async def iter_chunked(self, size: int):
            for i in range(0, len(self._body), size):
                yield self._body[i : i + size]

    class FakeResp:
        def __init__(self, status: int, body: bytes, content_type: str = "image/jpeg", location: str = ""):
            self.status = status
            self.content = FakeContent(body)
            self.content_length = len(body)
            self.headers = {"content-type": content_type}
            if location:
                self.headers["location"] = location

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class RedirectAndErrorSession:
        def __init__(self):
            self.calls: list[str] = []

        def get(self, url, **kwargs):
            self.calls.append(url)
            if url.endswith("fileid=F1&rkey=R1"):
                return FakeResp(302, b"", location="/cdn/final.jpg")
            if url == "https://multimedia.nt.qq.com.cn/cdn/final.jpg":
                return FakeResp(200, b"\xff\xd8\xff\xe0ok", "image/jpeg")
            # CDN returns HTTP 200 HTML error page for F2 -> must be rejected and reported.
            return FakeResp(200, b"<html>expired</html>", "text/html; charset=utf-8")

    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    relay._incoming = ROOM
    session = RedirectAndErrorSession()
    relay.matrix.session = session
    uploaded: list[str] = []

    async def fake_upload(data, content_type, filename, user_id):
        uploaded.append(filename)
        return f"mxc://example.org/{len(uploaded)}"

    relay.matrix.upload = fake_upload
    raw = (
        "[群聊的聊天记录]\n"
        "=== 消息 1 ===\n"
        "[消息内容] test\n"
        "[发送者] Alice\n"
        "[附件1] 类型:图片 文件名:ok.jpg URL:https://multimedia.nt.qq.com.cn/download?fileid=F1&rkey=R1\n"
        "[附件2] 类型:图片 文件名:expired.jpg URL:https://multimedia.nt.qq.com.cn/download?fileid=F2&rkey=R2\n"
    )
    asyncio.run(
        relay.on_qq_event(
            "GROUP_MESSAGE_CREATE",
            {
                "id": "QQ-FWD-2",
                "group_openid": "G",
                "author": {"member_openid": "U1", "username": "Alice"},
                "content": raw,
            },
        )
    )
    assert uploaded == ["ok.jpg"]
    assert "https://multimedia.nt.qq.com.cn/cdn/final.jpg" in session.calls
    assert any(
        msg[2].get("msgtype") == "m.text" and "[附件下载失败: expired.jpg]" in msg[2].get("body", "")
        for msg in relay.matrix.sent
    )
    store.close()


def test_qq_ghost_syncs_and_caches_member_avatar_without_overwriting_with_default(tmp_path):
    class FakeContent:
        def __init__(self, body: bytes):
            self._body = body

        async def iter_chunked(self, size: int):
            yield self._body

    class FakeResp:
        def __init__(self, status: int, body: bytes, content_type: str = "image/jpeg"):
            self.status = status
            self.content = FakeContent(body)
            self.content_length = len(body)
            self.headers = {"content-type": content_type}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class AvatarSession:
        def __init__(self):
            self.calls: list[str] = []

        def get(self, url, **kwargs):
            self.calls.append(url)
            if "fail" in url:
                return FakeResp(500, b"err", "text/plain")
            return FakeResp(200, b"\x89PNG\r\n\x1a\navatar", "image/png")

    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    relay._incoming = ROOM
    relay._avatar = "mxc://example.org/default-qq"
    session = AvatarSession()
    relay.matrix.session = session
    uploaded: list[tuple[str, str, str]] = []
    avatars_set: list[tuple[str, str]] = []

    async def fake_upload(data, content_type, filename, user_id):
        uploaded.append((content_type, filename, user_id))
        return f"mxc://example.org/av-{len(uploaded)}"

    async def fake_set_avatar(user_id, mxc):
        avatars_set.append((user_id, mxc))

    relay.matrix.upload = fake_upload
    relay.matrix.set_avatar = fake_set_avatar

    async def go():
        await relay.on_qq_event(
            "GROUP_MESSAGE_CREATE",
            {
                "id": "AV-1",
                "group_openid": "G",
                "author": {
                    "member_openid": "U1",
                    "username": "Alice",
                    "avatar": "https://thirdqq.qlogo.cn/g?b=oidb&k=1&t=111",
                },
                "content": "first",
            },
        )
        # Same avatar URL with a different volatile `t=` param hits cache (no second HTTP GET).
        await relay.on_qq_event(
            "GROUP_MESSAGE_CREATE",
            {
                "id": "AV-2",
                "group_openid": "G",
                "author": {
                    "member_openid": "U1",
                    "username": "Alice",
                    "avatar": "https://thirdqq.qlogo.cn/g?b=oidb&k=1&t=222",
                },
                "content": "second",
            },
        )
        # Later message without avatar field must keep the cached real avatar (never revert to qq.png).
        await relay.on_qq_event(
            "GROUP_MESSAGE_CREATE",
            {
                "id": "AV-3",
                "group_openid": "G",
                "author": {"member_openid": "U1", "username": "Alice"},
                "content": "third",
            },
        )
        # Untrusted avatar falls back to default qq.png.
        await relay.on_qq_event(
            "GROUP_MESSAGE_CREATE",
            {
                "id": "AV-4",
                "group_openid": "G",
                "author": {
                    "member_openid": "U2",
                    "username": "Bob",
                    "avatar": "https://127.0.0.1/evil.png",
                },
                "content": "hi",
            },
        )

    asyncio.run(go())
    assert len(session.calls) == 1
    assert uploaded == [("image/png", "avatar.png", "@qq_u1:example.org")]
    assert avatars_set == [
        ("@qq_u1:example.org", "mxc://example.org/av-1"),
        ("@qq_u2:example.org", "mxc://example.org/default-qq"),
    ]

    # Replayed old message ID must not revert or re-fetch avatar.
    await_replay = relay.on_qq_event(
        "GROUP_MESSAGE_CREATE",
        {
            "id": "AV-1",
            "group_openid": "G",
            "author": {
                "member_openid": "U1",
                "username": "Alice",
                "avatar": "https://thirdqq.qlogo.cn/g?b=oidb&k=old",
            },
            "content": "first",
        },
    )
    asyncio.run(await_replay)
    assert len(session.calls) == 1

    # Expired TTL revalidates the same URL, while failing fetches back off instead of retrying every event.
    store.conn.execute("UPDATE member_avatars SET updated = 0 WHERE member_openid = 'U1'")
    asyncio.run(
        relay.on_qq_event(
            "GROUP_MESSAGE_CREATE",
            {
                "id": "AV-5",
                "group_openid": "G",
                "author": {
                    "member_openid": "U1",
                    "username": "Alice",
                    "avatar": "https://thirdqq.qlogo.cn/g?b=oidb&k=1&t=333",
                },
                "content": "refresh",
            },
        )
    )
    assert len(session.calls) == 2
    # Identical bytes on TTL refresh must not re-upload or emit another set_avatar.
    assert uploaded == [("image/png", "avatar.png", "@qq_u1:example.org")]
    assert avatars_set == [
        ("@qq_u1:example.org", "mxc://example.org/av-1"),
        ("@qq_u2:example.org", "mxc://example.org/default-qq"),
    ]

    asyncio.run(
        relay.on_qq_event(
            "GROUP_MESSAGE_CREATE",
            {
                "id": "AV-6",
                "group_openid": "G",
                "author": {
                    "member_openid": "U3",
                    "username": "Carol",
                    "avatar": "https://thirdqq.qlogo.cn/fail",
                },
                "content": "f1",
            },
        )
    )
    asyncio.run(
        relay.on_qq_event(
            "GROUP_MESSAGE_CREATE",
            {
                "id": "AV-7",
                "group_openid": "G",
                "author": {
                    "member_openid": "U3",
                    "username": "Carol",
                    "avatar": "https://thirdqq.qlogo.cn/fail",
                },
                "content": "f2",
            },
        )
    )
    assert session.calls.count("https://thirdqq.qlogo.cn/fail") == 1
    store.close()


def test_qq_ghost_skips_avatar_update_when_image_bytes_unchanged(tmp_path):
    class FakeContent:
        def __init__(self, body: bytes):
            self._body = body

        async def iter_chunked(self, size: int):
            yield self._body

    class FakeResp:
        def __init__(self, body: bytes, content_type: str = "image/png"):
            self.status = 200
            self.content = FakeContent(body)
            self.content_length = len(body)
            self.headers = {"content-type": content_type}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    img_v1 = b"\x89PNG\r\n\x1a\navatar-v1"
    img_v2 = b"\x89PNG\r\n\x1a\navatar-v2"

    class AvatarSession:
        def __init__(self):
            self.calls: list[str] = []

        def get(self, url, **kwargs):
            self.calls.append(url)
            if "new-pic" in url:
                return FakeResp(img_v2)
            return FakeResp(img_v1)

    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    relay._incoming = ROOM
    session = AvatarSession()
    relay.matrix.session = session
    uploaded: list[tuple[bytes, str]] = []
    avatars_set: list[tuple[str, str]] = []
    downloads: list[str] = []

    async def fake_upload(data, content_type, filename, user_id):
        uploaded.append((data, user_id))
        return f"mxc://example.org/av-{len(uploaded)}"

    async def fake_set_avatar(user_id, mxc):
        avatars_set.append((user_id, mxc))

    async def fake_download(mxc, max_bytes=None):
        downloads.append(mxc)
        return img_v1

    relay.matrix.upload = fake_upload
    relay.matrix.set_avatar = fake_set_avatar
    relay.matrix.download = fake_download

    async def go():
        # Initial message sets the ghost avatar once.
        await relay.on_qq_event(
            "GROUP_MESSAGE_CREATE",
            {
                "id": "DEDUP-1",
                "group_openid": "G",
                "author": {
                    "member_openid": "U1",
                    "username": "渚",
                    "avatar": "https://thirdqq.qlogo.cn/ek_qqapp/tok1/100",
                },
                "content": "one",
            },
        )
        # Different URL token returning the exact same image bytes must not upload or set_avatar.
        await relay.on_qq_event(
            "GROUP_MESSAGE_CREATE",
            {
                "id": "DEDUP-2",
                "group_openid": "G",
                "author": {
                    "member_openid": "U1",
                    "username": "渚",
                    "avatar": "https://thirdqq.qlogo.cn/ek_qqapp/tok2/100",
                },
                "content": "two",
            },
        )
        # Legacy DB row with empty sha256 backfills from Matrix media without re-uploading.
        store.conn.execute("UPDATE member_avatars SET sha256 = '' WHERE member_openid = 'U1'")
        await relay.on_qq_event(
            "GROUP_MESSAGE_CREATE",
            {
                "id": "DEDUP-3",
                "group_openid": "G",
                "author": {
                    "member_openid": "U1",
                    "username": "渚",
                    "avatar": "https://thirdqq.qlogo.cn/ek_qqapp/tok3/100",
                },
                "content": "three",
            },
        )
        # Genuinely new image bytes must upload and update the ghost avatar.
        await relay.on_qq_event(
            "GROUP_MESSAGE_CREATE",
            {
                "id": "DEDUP-4",
                "group_openid": "G",
                "author": {
                    "member_openid": "U1",
                    "username": "渚",
                    "avatar": "https://thirdqq.qlogo.cn/ek_qqapp/new-pic/100",
                },
                "content": "four",
            },
        )

    asyncio.run(go())
    assert downloads == ["mxc://example.org/av-1"]
    assert uploaded == [
        (img_v1, "@qq_u1:example.org"),
        (img_v2, "@qq_u1:example.org"),
    ]
    assert avatars_set == [
        ("@qq_u1:example.org", "mxc://example.org/av-1"),
        ("@qq_u1:example.org", "mxc://example.org/av-2"),
    ]

    # Simulated restart: fresh Relay with empty in-memory caches reuses persisted avatars without set_avatar.
    relay2 = Relay(relay.cfg, store, relay.matrix, qq)
    relay2._incoming = ROOM

    async def after_restart():
        await relay2._ensure_avatar()
        relay3 = Relay(relay.cfg, store, relay.matrix, qq)
        assert relay3._avatar is None
        await relay3._ensure_avatar()
        assert relay3._avatar == relay2._avatar
        await relay2.on_qq_event(
            "GROUP_MESSAGE_CREATE",
            {
                "id": "DEDUP-5",
                "group_openid": "G",
                "author": {
                    "member_openid": "U1",
                    "username": "渚",
                    "avatar": "https://thirdqq.qlogo.cn/ek_qqapp/new-pic/100",
                },
                "content": "five",
            },
        )
        # Legacy backfill download failure falls back cleanly to re-uploading and storing sha256.
        store.conn.execute("UPDATE member_avatars SET sha256 = '' WHERE member_openid = 'U1'")

        async def failing_download(mxc, max_bytes=None):
            raise RuntimeError("media purged")

        relay2.matrix.download = failing_download
        await relay2.on_qq_event(
            "GROUP_MESSAGE_CREATE",
            {
                "id": "DEDUP-6",
                "group_openid": "G",
                "author": {
                    "member_openid": "U1",
                    "username": "渚",
                    "avatar": "https://thirdqq.qlogo.cn/ek_qqapp/new-pic-2/100",
                },
                "content": "six",
            },
        )

    asyncio.run(after_restart())
    # _ensure_avatar uploaded qq.png once and cached it across restarts; DEDUP-5 skipped set_avatar;
    # DEDUP-6 recovered from a failed legacy backfill download by uploading and persisting sha256.
    assert [u for _, u in uploaded] == [
        "@qq_u1:example.org",
        "@qq_u1:example.org",
        relay2.bot_mxid,
        "@qq_u1:example.org",
    ]
    assert avatars_set == [
        ("@qq_u1:example.org", "mxc://example.org/av-1"),
        ("@qq_u1:example.org", "mxc://example.org/av-2"),
        (relay2.bot_mxid, "mxc://example.org/av-3"),
        ("@qq_u1:example.org", "mxc://example.org/av-4"),
    ]
    row = store.member_avatar("U1")
    assert row is not None and row[1] == "mxc://example.org/av-4" and row[3] != ""
    store.close()


def test_qq_voice_prefers_wav_url_and_attaches_asr_transcript_caption(tmp_path, monkeypatch):
    async def fake_opus(data):
        return b"OggS" if data.startswith(b"RIFF") else None

    monkeypatch.setattr("qq_bridge.relay.to_opus", fake_opus)

    class FakeContent:
        def __init__(self, body: bytes):
            self._body = body

        async def iter_chunked(self, size: int):
            yield self._body

    class FakeResp:
        def __init__(self, body: bytes, content_type: str = "audio/wav"):
            self.status = 200
            self.content = FakeContent(body)
            self.content_length = len(body)
            self.headers = {"content-type": content_type}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class VoiceSession:
        def __init__(self):
            self.urls: list[str] = []

        def get(self, url, **kwargs):
            self.urls.append(url)
            return FakeResp(b"RIFF\x00\x00\x00\x00WAVEfmt ")

    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    relay._incoming = ROOM
    session = VoiceSession()
    relay.matrix.session = session
    uploaded: list[tuple[str, str]] = []

    async def fake_upload(data, content_type, filename, user_id):
        uploaded.append((content_type, filename))
        return f"mxc://example.org/v-{len(uploaded)}"

    relay.matrix.upload = fake_upload
    asyncio.run(
        relay.on_qq_event(
            "GROUP_MESSAGE_CREATE",
            {
                "id": "VOICE-1",
                "group_openid": "G",
                "author": {"member_openid": "U1", "username": "Alice"},
                "content": "",
                "attachments": [
                    {
                        "content_type": "voice",
                        "filename": "note.silk",
                        "url": "https://multimedia.nt.qq.com.cn/raw.silk",
                        "voice_wav_url": "https://multimedia.nt.qq.com.cn/converted.wav",
                        "asr_refer_text": "你好世界",
                    }
                ],
            },
        )
    )
    assert session.urls == ["https://multimedia.nt.qq.com.cn/converted.wav"]
    assert uploaded == [("audio/ogg", "note.ogg")]
    assert len(relay.matrix.sent) == 1
    payload = relay.matrix.sent[0][2]
    assert payload["msgtype"] == "m.audio"
    assert payload["body"] == "你好世界"
    assert payload["filename"] == "note.ogg"
    assert payload["info"] == {"mimetype": "audio/ogg", "size": 4}
    assert "org.matrix.msc3245.voice" in payload

    # Scheme-relative voice_wav_url, audio/silk MIME, extensionless name, and 404 fallback to raw SILK.
    class FallbackVoiceSession:
        def __init__(self):
            self.urls: list[str] = []

        def get(self, url, **kwargs):
            self.urls.append(url)
            if url.endswith("fail.wav"):
                resp = FakeResp(b"", "text/plain")
                resp.status = 404
                return resp
            return FakeResp(b"RIFF" if url.endswith("ok.wav") else b"audio-bytes", "application/octet-stream")

    fb_session = FallbackVoiceSession()
    relay.matrix.session = fb_session
    relay.matrix.sent.clear()
    uploaded.clear()

    asyncio.run(
        relay.on_qq_event(
            "GROUP_MESSAGE_CREATE",
            {
                "id": "VOICE-2",
                "group_openid": "G",
                "author": {"member_openid": "U1", "username": "Alice"},
                "content": "",
                "attachments": [
                    {
                        "content_type": "audio/silk",
                        "filename": "clip",
                        "url": "https://multimedia.nt.qq.com.cn/orig.silk",
                        "voice_wav_url": "//multimedia.nt.qq.com.cn/ok.wav",
                        "asr_refer_text": "第二条",
                    },
                    {
                        "content_type": "voice",
                        "filename": "n.silk",
                        "url": "https://multimedia.nt.qq.com.cn/fallback.silk",
                        "voice_wav_url": "https://multimedia.nt.qq.com.cn/fail.wav",
                        "asr_refer_text": "回退成功",
                    },
                ],
            },
        )
    )
    assert fb_session.urls == [
        "https://multimedia.nt.qq.com.cn/ok.wav",
        "https://multimedia.nt.qq.com.cn/fail.wav",
        "https://multimedia.nt.qq.com.cn/fallback.silk",
    ]
    assert uploaded == [("audio/ogg", "clip.ogg"), ("audio/silk", "n.silk")]
    assert relay.matrix.sent[0][2]["body"] == "第二条"
    assert relay.matrix.sent[0][2]["filename"] == "clip.ogg"
    assert relay.matrix.sent[1][2]["body"] == "回退成功"
    assert relay.matrix.sent[1][2]["filename"] == "n.silk"
    # A voice that cannot be converted goes as a file, which every bridge carries.
    assert [sent[2]["msgtype"] for sent in relay.matrix.sent] == ["m.audio", "m.file"]
    assert "org.matrix.msc3245.voice" not in relay.matrix.sent[1][2]

    # A piece of music is no voice.
    relay.matrix.sent.clear()
    uploaded.clear()
    asyncio.run(
        relay.on_qq_event(
            "GROUP_MESSAGE_CREATE",
            {
                "id": "MUSIC-1",
                "group_openid": "G",
                "author": {"member_openid": "U1", "username": "Alice"},
                "content": "",
                "attachments": [
                    {"content_type": "audio/flac", "filename": "song.flac", "url": "https://multimedia.nt.qq.com.cn/song.flac"}
                ],
            },
        )
    )
    assert uploaded == [("audio/flac", "song.flac")]
    assert "org.matrix.msc3245.voice" not in relay.matrix.sent[0][2]
    store.close()


def test_matrix_and_discord_at_mentions_quote_qq_members_latest_message(tmp_path):
    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    relay._incoming = ROOM

    async def go():
        # QQ members speak, recording their latest message references.
        await relay.on_qq_event(
            "GROUP_MESSAGE_CREATE",
            {
                "id": "QQ-1",
                "group_openid": "G",
                "author": {"member_openid": "U_ZHU", "username": "渚"},
                "content": "hello",
                "message_scene": {"ext": ["msg_idx=REF_ZHU_1"]},
            },
        )
        await relay.on_qq_event(
            "GROUP_MESSAGE_CREATE",
            {
                "id": "QQ-2",
                "group_openid": "G",
                "author": {"member_openid": "U_ALLEN", "username": "allen"},
                "content": "hi",
            },
        )
        # 1. Discord user types plain `@渚` -> quotes 渚's latest QQ message with fallback_unquoted.
        await relay.handle_matrix_event(
            {
                "type": "m.room.message",
                "room_id": ROOM,
                "event_id": "$disc1",
                "sender": "@discord_123:example.org",
                "content": {"msgtype": "m.text", "body": "@渚 看一下这个"},
            }
        )
        # 2. Full-width `＠allen` also matches case-insensitively.
        await relay.handle_matrix_event(
            {
                "type": "m.room.message",
                "room_id": ROOM,
                "event_id": "$disc2",
                "sender": "@discord_123:example.org",
                "content": {"msgtype": "m.text", "body": "请问 ＠ALLEN 明天有空吗"},
            }
        )
        # 3. Matrix user pill (`m.mentions.user_ids`) resolves even without `@name` in body.
        await relay.handle_matrix_event(
            {
                "type": "m.room.message",
                "room_id": ROOM,
                "event_id": "$mx1",
                "sender": "@alice:example.org",
                "content": {
                    "msgtype": "m.text",
                    "body": "pinging you",
                    "m.mentions": {"user_ids": ["@qq_u_zhu:example.org"]},
                },
            }
        )
        # 4. Emails, URLs, and partial ASCII prefixes must NOT trigger a mention reference.
        await relay.handle_matrix_event(
            {
                "type": "m.room.message",
                "room_id": ROOM,
                "event_id": "$no1",
                "sender": "@discord_123:example.org",
                "content": {
                    "msgtype": "m.text",
                    "body": "mail test@allen.org or https://x.com/@allen or @allen2",
                },
            }
        )
        # 5. Explicit reply takes precedence over `@mention`.
        first_qq_event = store.event_for_qq("QQ-2")
        await relay.handle_matrix_event(
            {
                "type": "m.room.message",
                "room_id": ROOM,
                "event_id": "$rep1",
                "sender": "@discord_123:example.org",
                "content": {
                    "msgtype": "m.text",
                    "body": "@渚 replying to allen instead",
                    "m.relates_to": {"m.in_reply_to": {"event_id": first_qq_event}},
                },
            }
        )
        while not relay._queue.empty():
            job = relay._queue.get_nowait()
            await relay._send_text(job)

    asyncio.run(go())
    assert [(m[1], m[2]) for m in qq.sent] == [
        ("[D] Alice: @渚 看一下这个", "REF_ZHU_1"),
        ("[D] Alice: 请问 ＠ALLEN 明天有空吗", "QQ-2"),
        ("[M] Alice: pinging you", "REF_ZHU_1"),
        ("[D] Alice: mail test@allen.org or https://x.com/@allen or @allen2", None),
        ("[D] Alice: @渚 replying to allen instead", "QQ-2"),
    ]

    # 6. If QQ refuses a stale mention reference, fallback_unquoted retries cleanly without reference.
    orig_send = qq.send_group_text
    calls: list[str | None] = []

    async def refuse_ref(group, content, *, reference=None, msg_id=None, msg_seq=1):
        calls.append(reference)
        if reference is not None:
            raise QQError(40034005, "invalid reference", status=400)
        return await orig_send(group, content, reference=reference, msg_id=msg_id, msg_seq=msg_seq)

    qq.send_group_text = refuse_ref
    asyncio.run(
        relay.handle_matrix_event(
            {
                "type": "m.room.message",
                "room_id": ROOM,
                "event_id": "$stale1",
                "sender": "@discord_123:example.org",
                "content": {"msgtype": "m.text", "body": "@渚 stale ref test"},
            }
        )
    )
    job = relay._queue.get_nowait()
    assert asyncio.run(relay._send_text(job)) is True
    assert calls == ["REF_ZHU_1", None]

    # 7. Unicode casefold expansion before `@`, longest-prefix disambiguation, and same-second recency.
    store.set_member("G", "U_ALICE1", "Alice", "member")
    store.set_member_last_ref("G", "U_ALICE1", "REF_ALICE_OLD")
    store.set_member("G", "U_ALICE2", "Alice", "member")
    store.set_member_last_ref("G", "U_ALICE2", "REF_ALICE_NEW")
    store.set_member("G", "U_ALICE_FULL", "Alice Smith", "member")
    store.set_member_last_ref("G", "U_ALICE_FULL", "REF_ALICE_SMITH")
    assert relay._mention_reference("G", {}, "Straße @allen 你好") == "QQ-2"
    assert relay._mention_reference("G", {}, "@Alice Smith check") == "REF_ALICE_SMITH"
    assert relay._mention_reference("G", {}, "@Alice check") == "REF_ALICE_NEW"
    store.close()


def test_media_caption_and_sticker_mentions_quote_qq_member(tmp_path):
    from qq_bridge.fit import Prepared

    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    relay._incoming = ROOM
    store.set_member("G", "U_ZHU", "渚", "member")
    store.set_member_last_ref("G", "U_ZHU", "REF_ZHU_1")
    prepared = Prepared(data=b"img", filename="pic.png", file_type=1)

    async def go():
        # 1. Captioned image with `@渚` quotes 渚's latest QQ message on its label.
        await relay._deliver_media(
            {
                "kind": "media",
                "group": "G",
                "room": ROOM,
                "event_id": "$img1",
                "sender": "@discord_123:example.org",
                "content": {
                    "msgtype": "m.image",
                    "filename": "pic.png",
                    "body": "@渚 看这张图",
                    "url": "mxc://example.org/pic1",
                },
            },
            prepared,
        )
        # 2. Uncaptioned image whose filename happens to start with `@渚` must NOT match.
        relay._last_sent_context = None
        await relay._deliver_media(
            {
                "kind": "media",
                "group": "G",
                "room": ROOM,
                "event_id": "$img2",
                "sender": "@discord_123:example.org",
                "content": {
                    "msgtype": "m.image",
                    "filename": "@渚.png",
                    "body": "@渚.png",
                    "url": "mxc://example.org/pic2",
                },
            },
            prepared,
        )
        # 3. Sticker with Matrix `m.mentions` pill quotes 渚's latest QQ message.
        await relay._deliver_media(
            {
                "kind": "media",
                "group": "G",
                "room": ROOM,
                "event_id": "$stk1",
                "sender": "@alice:example.org",
                "sticker": True,
                "content": {
                    "body": "wave",
                    "url": "mxc://example.org/stk1",
                    "m.mentions": {"user_ids": ["@qq_u_zhu:example.org"]},
                },
            },
            prepared,
        )

    asyncio.run(go())
    assert [(m[1], m[2]) for m in qq.sent] == [
        ("[D] Alice: @渚 看这张图", "REF_ZHU_1"),
        ("[D] Alice:", None),
        ("[M] Alice → Alice:", "REF_ZHU_1"),
    ]
    store.close()


def test_qq_oversized_attachment_posts_fallback_notice_to_matrix(tmp_path, monkeypatch):
    import qq_bridge.relay as relay_mod

    monkeypatch.setattr(relay_mod, "MAX_MEDIA_DOWNLOAD", 8)

    class FakeContent:
        async def iter_chunked(self, size: int):
            yield b"0123456789"

    class FakeResp:
        status = 200
        headers = {"content-type": "video/mp4"}
        content = FakeContent()
        content_length = 10

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class FakeSession:
        def get(self, url, **kwargs):
            return FakeResp()

    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    relay._incoming = ROOM
    relay.matrix.session = FakeSession()

    asyncio.run(
        relay.on_qq_event(
            "GROUP_MESSAGE_CREATE",
            {
                "id": "BIG-1",
                "group_openid": "G",
                "author": {"member_openid": "U1", "username": "Alice"},
                "content": "",
                "attachments": [
                    {
                        "content_type": "video/mp4",
                        "filename": "lecture.mp4",
                        "url": "https://multimedia.nt.qq.com.cn/big.mp4",
                    }
                ],
            },
        )
    )
    assert len(relay.matrix.sent) == 1
    assert relay.matrix.sent[0][2] == {
        "msgtype": "m.text",
        "body": "[附件过大，未转发: lecture.mp4] https://multimedia.nt.qq.com.cn/big.mp4",
    }
    assert store.event_for_qq("BIG-1") is not None
    store.close()


def test_discord_embed_only_and_duplicate_edits_do_not_recall_qq_message(tmp_path):
    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    relay._incoming = ROOM
    orig_html = "<p>串臺了串臺了</p>\n<p>https://x.com/u/status/1</p>"
    embed_html = (
        orig_html
        + '\n<blockquote class="discord-embed" background-color="#1DA1F2">'
        "<p>embed preview</p></blockquote>"
    )
    orig_event = {
        "type": "m.room.message",
        "room_id": ROOM,
        "event_id": "$orig1",
        "sender": "@discord_1:example.org",
        "origin_server_ts": 1_000,
        "content": {
            "msgtype": "m.text",
            "body": "串臺了串臺了\n\nhttps://x.com/u/status/1",
            "format": "org.matrix.custom.html",
            "formatted_body": orig_html,
        },
    }
    async def fake_event(room_id, event_id, user_id=None):
        return orig_event if event_id == "$orig1" else None

    relay.matrix.event = fake_event

    def make_edit(edit_id: str, ts: int, body: str, formatted_body: str) -> dict:
        return {
            "type": "m.room.message",
            "room_id": ROOM,
            "event_id": edit_id,
            "sender": "@discord_1:example.org",
            "origin_server_ts": ts,
            "content": {
                "msgtype": "m.text",
                "body": f"* {body}",
                "m.relates_to": {"rel_type": "m.replace", "event_id": "$orig1"},
                "m.new_content": {
                    "msgtype": "m.text",
                    "body": body,
                    "format": "org.matrix.custom.html",
                    "formatted_body": formatted_body,
                },
            },
        }

    async def go():
        await relay.handle_matrix_event(orig_event)
        while not relay._queue.empty():
            await relay._send_text(relay._queue.get_nowait())

        # Two consecutive Discord auto-embed edits (same user text, only discord-embed appended) -> ignored.
        await relay.handle_matrix_event(
            make_edit("$ed1", 2_000, "串臺了串臺了\n\nhttps://x.com/u/status/1\n\n> embed preview", embed_html)
        )
        await relay.handle_matrix_event(
            make_edit("$ed2", 3_000, "串臺了串臺了\n\nhttps://x.com/u/status/1\n\n> embed preview", embed_html)
        )
        assert relay._queue.empty()

        # Genuine typo edit (with discord-embed still attached) -> queued and recalled once.
        edited_html = (
            "<p>串台了</p>\n<p>https://x.com/u/status/1</p>"
            '\n<blockquote class="discord-embed"><p>embed preview</p></blockquote>'
        )
        await relay.handle_matrix_event(
            make_edit("$ed3", 4_000, "串台了\n\nhttps://x.com/u/status/1\n\n> embed preview", edited_html)
        )
        # Duplicate of that genuine edit -> skipped on delivery without a second recall.
        await relay.handle_matrix_event(
            make_edit("$ed4", 5_000, "串台了\n\nhttps://x.com/u/status/1\n\n> embed preview", edited_html)
        )
        while not relay._queue.empty():
            await relay._send_edit(relay._queue.get_nowait())

        # Reverting back to the original text after a genuine edit -> must still relay!
        await relay.handle_matrix_event(
            make_edit("$ed5", 6_000, "串臺了串臺了\n\nhttps://x.com/u/status/1\n\n> embed preview", embed_html)
        )
        assert relay._queue.qsize() == 1
        await relay._send_edit(relay._queue.get_nowait())

        # Transient failure on an edit must NOT poison `_last_edit_state` so retry still delivers.
        qq.delete_error = QQError(500, "temporary", status=500)
        retry_html = "<p>retry text</p>"
        retry_ev = make_edit("$ed6", 7_000, "retry text", retry_html)
        await relay.handle_matrix_event(retry_ev)
        await relay._send_edit(relay._queue.get_nowait())
        qq.delete_error = None
        await relay.handle_matrix_event(retry_ev)
        assert relay._queue.qsize() == 1
        await relay._send_edit(relay._queue.get_nowait())

    asyncio.run(go())
    assert len(qq.deleted) == 3  # $ed3, $ed5, and retried $ed6 (never $ed1, $ed2, or $ed4)
    store.close()


def test_qq_oversized_attachment_fast_fails_on_declared_size_and_formats_url(
    tmp_path, caplog
) -> None:
    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    relay._incoming = ROOM

    class ExplodingSession:
        def get(self, *_args, **_kwargs):
            raise AssertionError("should not fetch when declared size exceeds limit")

    relay.matrix.session = ExplodingSession()

    with caplog.at_level("WARNING"):
        asyncio.run(
            relay.on_qq_event(
                "GROUP_MESSAGE_CREATE",
                {
                    "id": "BIG-2",
                    "group_openid": "G",
                    "author": {"member_openid": "U1", "username": "Alice"},
                    "content": "",
                    "attachments": [
                        {
                            "content_type": "application/zip",
                            "filename": "archive.zip",
                            "size": 3_780_000_000,
                            "url": "//multimedia.nt.qq.com.cn/archive.zip?rkey=abc",
                        }
                    ],
                },
            )
        )
    assert len(relay.matrix.sent) == 1
    assert relay.matrix.sent[0][2] == {
        "msgtype": "m.text",
        "body": "[附件过大，未转发: archive.zip (3.52 GiB)] https://multimedia.nt.qq.com.cn/archive.zip?rkey=abc",
    }
    assert "archive.zip" in caplog.text
    assert "https://multimedia.nt.qq.com.cn/archive.zip" in caplog.text
    assert "rkey=abc" not in caplog.text
    assert store.event_for_qq("BIG-2") is not None
    store.close()


def _relay_one_attachment(tmp_path, monkeypatch, notice, size):
    from dataclasses import replace

    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    relay._incoming = ROOM
    relay.cfg = replace(relay.cfg, attachment_notice=notice)

    async def fake_send_attachment(room_id, ghost, attachment, **kwargs):
        return "$file"

    monkeypatch.setattr(relay, "_send_attachment", fake_send_attachment)
    asyncio.run(
        relay.on_qq_event(
            "GROUP_MESSAGE_CREATE",
            {
                "id": "PDF-1",
                "group_openid": "G",
                "author": {"member_openid": "U1", "username": "Alice"},
                "content": "",
                "attachments": [
                    {
                        "content_type": "application/pdf",
                        "filename": "book.pdf",
                        "size": size,
                        "url": "https://gzc-download.ftn.qq.com/book.pdf",
                    }
                ],
            },
        )
    )
    sent = [content for _room, _ghost, content in relay.matrix.sent]
    store.close()
    return sent


def test_qq_attachment_above_notice_size_is_relayed_and_named_in_text(tmp_path, monkeypatch) -> None:
    from qq_bridge.config import AttachmentNoticeConfig

    notice = AttachmentNoticeConfig(above_bytes=10 * 1024 * 1024, label="Discord")
    assert _relay_one_attachment(tmp_path, monkeypatch, notice, 123_500_000) == [
        {
            "msgtype": "m.text",
            "body": "[附件过大，Discord未转发: book.pdf (117.8 MiB)] https://gzc-download.ftn.qq.com/book.pdf",
        }
    ]


def test_qq_attachment_at_or_below_notice_size_or_without_setting_gets_no_text(
    tmp_path, monkeypatch
) -> None:
    from qq_bridge.config import AttachmentNoticeConfig

    notice = AttachmentNoticeConfig(above_bytes=10 * 1024 * 1024, label="Discord")
    assert _relay_one_attachment(tmp_path / "a", monkeypatch, notice, 10 * 1024 * 1024) == []
    assert _relay_one_attachment(tmp_path / "b", monkeypatch, AttachmentNoticeConfig(), 123_500_000) == []


def test_attachment_notice_config_is_read_and_validated(tmp_path) -> None:
    from qq_bridge.config import ConfigError, load

    base = tmp_path / "base.toml"
    example = Path(__file__).resolve().parents[1] / "deploy" / "config.example.toml"
    text = example.read_text(encoding="utf-8")
    base.write_text(text + '\n[attachment_notice]\nabove_mb = 10\nlabel = " Discord "\n', encoding="utf-8")
    cfg = load(base)
    assert cfg.attachment_notice.above_bytes == 10 * 1024 * 1024
    assert cfg.attachment_notice.label == "Discord"
    assert load(example).attachment_notice.above_bytes is None
    for bad in ("0", "nan", "inf", "1e308", "true"):
        base.write_text(text + f"\n[attachment_notice]\nabove_mb = {bad}\n", encoding="utf-8")
        with pytest.raises(ConfigError):
            load(base)


def test_qq_oversized_attachment_ignores_malformed_declared_sizes() -> None:
    from qq_bridge.relay import _attachment_size_bytes, _format_oversized_attachment

    for bad in ("²", "9" * 4301, 10**400, -5, 0, True):
        assert _attachment_size_bytes({"size": bad}) is None
        assert (
            _format_oversized_attachment(
                {"filename": "x.bin", "size": bad, "url": "https://example.org/x.bin"}
            )
            == "[附件过大，未转发: x.bin] https://example.org/x.bin"
        )


def test_qq_attachment_sniffs_mislabeled_gif_and_fixes_filename_for_discord(tmp_path):
    import io
    from PIL import Image

    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    relay._incoming = ROOM

    gif_buf = io.BytesIO()
    frames = [Image.new("RGB", (32, 32), color) for color in ("red", "blue")]
    frames[0].save(gif_buf, "GIF", save_all=True, append_images=frames[1:], duration=80, loop=0)
    gif_bytes = gif_buf.getvalue()

    uploaded: list[tuple[bytes, str, str]] = []

    async def capture_upload(data, content_type, filename, _mxid):
        uploaded.append((data, content_type, filename))
        return f"mxc://example.org/{len(uploaded)}"

    relay.matrix.upload = capture_upload

    class GifResp:
        status = 200
        headers = {"content-type": "image/jpeg"}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def read(self):
            return gif_bytes

    class GifSession:
        def get(self, _url, **_kwargs):
            return GifResp()

    relay.matrix.session = GifSession()

    asyncio.run(
        relay.on_qq_event(
            "GROUP_MESSAGE_CREATE",
            {
                "id": "GIF-1",
                "group_openid": "G",
                "author": {"member_openid": "U1", "username": "Alice"},
                "content": "",
                "attachments": [
                    {
                        "content_type": "image/jpeg",
                        "filename": "sticker.jpg",
                        "url": "https://multimedia.nt.qq.com.cn/a",
                    },
                    {
                        "content_type": "application/octet-stream",
                        "filename": "",
                        "url": "https://multimedia.nt.qq.com.cn/b",
                    },
                    {
                        "content_type": "image/gif",
                        "filename": "2026.12.04",
                        "url": "https://multimedia.nt.qq.com.cn/c",
                    },
                ],
            },
        )
    )

    assert [(ct, name) for _, ct, name in uploaded] == [
        ("image/gif", "sticker.gif"),
        ("image/gif", "file.gif"),
        ("image/gif", "2026.12.04.gif"),
    ]
    assert all(data == gif_bytes for data, _, _ in uploaded)
    assert [payload["body"] for _, _, payload in relay.matrix.sent] == [
        "sticker.gif",
        "file.gif",
        "2026.12.04.gif",
    ]
    assert all(
        payload["msgtype"] == "m.image" and payload["info"]["mimetype"] == "image/gif"
        for _, _, payload in relay.matrix.sent
    )
    store.close()


def test_qq_attachment_converts_animated_webp_and_apng_to_gif_for_discord(tmp_path):
    import io
    from PIL import Image

    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    relay._incoming = ROOM

    frames = [Image.new("RGBA", (600, 300), color) for color in ("red", "blue")]
    webp_buf = io.BytesIO()
    frames[0].save(webp_buf, "WEBP", save_all=True, append_images=frames[1:], duration=80, loop=0)
    apng_buf = io.BytesIO()
    frames[0].save(apng_buf, "PNG", save_all=True, append_images=frames[1:], duration=80, loop=0)
    static_buf = io.BytesIO()
    Image.new("RGBA", (64, 64), "green").save(static_buf, "PNG")

    payloads = {
        "https://multimedia.nt.qq.com.cn/a.webp": (webp_buf.getvalue(), "image/webp"),
        "https://multimedia.nt.qq.com.cn/b.png": (apng_buf.getvalue(), "image/png"),
        "https://multimedia.nt.qq.com.cn/c.png": (static_buf.getvalue(), "image/png"),
    }

    uploaded: list[tuple[bytes, str, str]] = []

    async def capture_upload(data, content_type, filename, _mxid):
        uploaded.append((data, content_type, filename))
        return f"mxc://example.org/{len(uploaded)}"

    relay.matrix.upload = capture_upload

    class AnimResp:
        def __init__(self, body: bytes, ct: str):
            self.status = 200
            self.headers = {"content-type": ct}
            self._body = body

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def read(self):
            return self._body

    class AnimSession:
        def get(self, url, **_kwargs):
            body, ct = payloads[url]
            return AnimResp(body, ct)

    relay.matrix.session = AnimSession()

    asyncio.run(
        relay.on_qq_event(
            "GROUP_MESSAGE_CREATE",
            {
                "id": "ANIM-1",
                "group_openid": "G",
                "author": {"member_openid": "U1", "username": "Alice"},
                "content": "",
                "attachments": [
                    {
                        "content_type": "image/webp",
                        "filename": "wave.webp",
                        "width": 600,
                        "height": 300,
                        "url": "https://multimedia.nt.qq.com.cn/a.webp",
                    },
                    {
                        "content_type": "image/png",
                        "filename": "dance.png",
                        "width": 600,
                        "height": 300,
                        "url": "https://multimedia.nt.qq.com.cn/b.png",
                    },
                    {
                        "content_type": "image/png",
                        "filename": "still.png",
                        "width": 64,
                        "height": 64,
                        "url": "https://multimedia.nt.qq.com.cn/c.png",
                    },
                ],
            },
        )
    )

    assert [(ct, name) for _, ct, name in uploaded] == [
        ("image/gif", "wave.gif"),
        ("image/gif", "dance.gif"),
        ("image/png", "still.png"),
    ]
    assert uploaded[0][0].startswith((b"GIF87a", b"GIF89a"))
    assert uploaded[1][0].startswith((b"GIF87a", b"GIF89a"))
    assert uploaded[2][0] == static_buf.getvalue()
    assert relay.matrix.sent[0][2]["info"]["w"] == 512
    assert relay.matrix.sent[0][2]["info"]["h"] == 256
    assert relay.matrix.sent[1][2]["info"]["w"] == 512
    assert relay.matrix.sent[1][2]["info"]["h"] == 256
    assert relay.matrix.sent[2][2]["info"]["w"] == 64
    assert relay.matrix.sent[2][2]["info"]["h"] == 64
    store.close()


def test_unpreviewable_x_post_expands_to_matrix_with_spoiler(tmp_path, monkeypatch):
    from qq_bridge import twitter

    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    uploaded = []

    async def fake_upload(data, content_type, filename, user_id):
        uploaded.append((data, content_type, filename, user_id))
        return f"mxc://example.org/{filename}"

    relay.matrix.upload = fake_upload

    async def fake_fetch(session, link):
        return _photo_post()

    async def fake_probe(session, link):
        return twitter.PreviewStatus(unpreviewable=True, age_restricted=True)

    async def fake_download(session, attachment):
        return b"\x89PNG\r\n\x1a\n" + b"0" * 16, "image/png"

    async def fake_prepare(data, msgtype, mimetype, filename, **kwargs):
        from qq_bridge.fit import Prepared

        return Prepared(data, filename, 1)

    monkeypatch.setattr("qq_bridge.relay.twitter.fetch", fake_fetch)
    monkeypatch.setattr("qq_bridge.relay.twitter.probe_preview", fake_probe)
    monkeypatch.setattr("qq_bridge.relay.twitter.download", fake_download)
    monkeypatch.setattr("qq_bridge.relay.prepare", fake_prepare)

    ev = text_event(body="see https://x.com/Alice/status/123")
    ev["event_id"] = "$ev_x1"
    asyncio.run(relay.handle_matrix_event(ev))
    job = relay._twitter.get_nowait()
    assert job["room_id"] == ROOM
    assert job["matrix_event_id"] == "$ev_x1"

    asyncio.run(relay._expand_tweet(job))
    # Text + spoiler image posted to Matrix replying to $ev_x1.
    assert len(relay.matrix.sent) == 2
    text_room, text_user, text_content = relay.matrix.sent[0]
    assert text_room == ROOM
    assert text_user == relay.bot_mxid
    assert text_content["msgtype"] == "m.text"
    assert "[age-restricted]" in text_content["body"]
    assert "fixupx.com" not in text_content["body"]
    assert text_content["m.relates_to"] == {"m.in_reply_to": {"event_id": "$ev_x1"}}

    media_room, media_user, media_content = relay.matrix.sent[1]
    assert media_room == ROOM
    assert media_user == relay.bot_mxid
    assert media_content["msgtype"] == "m.image"
    assert media_content["filename"] == "SPOILER_tweet.png"
    assert media_content["m.spoiler"] is True
    assert media_content["page.codeberg.everypizza.msc4193.spoiler"] is True
    assert media_content["m.relates_to"] == {"m.in_reply_to": {"event_id": "$ev_x1"}}
    assert uploaded[0][2] == "SPOILER_tweet.png"

    # Repeating the job does not duplicate the Matrix expansion.
    asyncio.run(relay._expand_tweet(job))
    assert len(relay.matrix.sent) == 2
    store.close()


def test_previewable_x_post_does_not_expand_to_matrix(tmp_path, monkeypatch):
    from qq_bridge import twitter

    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)

    async def fake_fetch(session, link):
        return _tweet_post(link.status)

    async def fake_probe(session, link):
        return twitter.PreviewStatus(unpreviewable=False, age_restricted=False)

    monkeypatch.setattr("qq_bridge.relay.twitter.fetch", fake_fetch)
    monkeypatch.setattr("qq_bridge.relay.twitter.probe_preview", fake_probe)

    ev = text_event(body="see https://x.com/Alice/status/123")
    ev["event_id"] = "$ev_x2"
    asyncio.run(relay.handle_matrix_event(ev))
    job = relay._twitter.get_nowait()
    asyncio.run(relay._expand_tweet(job))
    assert len(qq.sent) == 1
    assert relay.matrix.sent == []
    store.close()


def test_unpreviewable_non_adult_x_post_from_qq_expands_without_spoiler(
    tmp_path, monkeypatch
):
    from qq_bridge import twitter

    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    relay._incoming = ROOM

    async def fake_upload(data, content_type, filename, user_id):
        return f"mxc://example.org/{filename}"

    relay.matrix.upload = fake_upload

    async def fake_fetch(session, link):
        return _photo_post()

    async def fake_probe(session, link):
        return twitter.PreviewStatus(unpreviewable=True, age_restricted=False)

    async def fake_download(session, attachment):
        return b"\x89PNG\r\n\x1a\n" + b"0" * 16, "image/png"

    async def fake_prepare(data, msgtype, mimetype, filename, **kwargs):
        from qq_bridge.fit import Prepared

        return Prepared(data, filename, 1)

    monkeypatch.setattr("qq_bridge.relay.twitter.fetch", fake_fetch)
    monkeypatch.setattr("qq_bridge.relay.twitter.probe_preview", fake_probe)
    monkeypatch.setattr("qq_bridge.relay.twitter.download", fake_download)
    monkeypatch.setattr("qq_bridge.relay.prepare", fake_prepare)

    asyncio.run(
        relay._on_group_message(
            {
                "group_openid": "G",
                "id": "Q9",
                "author": {"member_openid": "m1", "username": "Bob"},
                "content": "see https://x.com/Alice/status/123",
            }
        )
    )
    job = relay._twitter.get_nowait()
    assert job["room_id"] == ROOM
    assert job["matrix_event_id"] is not None
    bridged_event_id = job["matrix_event_id"]

    before = len(relay.matrix.sent)
    asyncio.run(relay._expand_tweet(job))
    added = relay.matrix.sent[before:]
    assert len(added) == 2
    assert added[0][2]["m.relates_to"] == {
        "m.in_reply_to": {"event_id": bridged_event_id}
    }
    assert added[1][2]["filename"] == "tweet.png"
    assert "m.spoiler" not in added[1][2]
    store.close()


def test_matrix_tweet_expansion_failure_retries_without_repeating_qq(
    tmp_path, monkeypatch
):
    from qq_bridge import twitter
    from qq_bridge.matrix import MatrixError

    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    fail_once = [True]
    orig_send = relay.matrix.send_message

    async def flaky_send(room_id, user_id, content):
        if fail_once[0]:
            fail_once[0] = False
            raise MatrixError(502, "bad gateway")
        return await orig_send(room_id, user_id, content)

    relay.matrix.send_message = flaky_send

    async def fake_fetch(session, link):
        return _tweet_post(link.status)

    async def fake_probe(session, link):
        return twitter.PreviewStatus(unpreviewable=True, age_restricted=True)

    monkeypatch.setattr("qq_bridge.relay.twitter.fetch", fake_fetch)
    monkeypatch.setattr("qq_bridge.relay.twitter.probe_preview", fake_probe)

    ev = text_event(body="see https://x.com/Alice/status/123")
    ev["event_id"] = "$ev_retry"
    asyncio.run(relay.handle_matrix_event(ev))
    job = relay._twitter.get_nowait()

    # First attempt: QQ succeeds, Matrix fails -> returns False so job retries.
    assert asyncio.run(relay._expand_tweet(job)) is False
    assert len(qq.sent) == 1
    assert relay.matrix.sent == []

    # Second attempt: QQ is skipped (already marked), Matrix succeeds -> returns True.
    assert asyncio.run(relay._expand_tweet(job)) is True
    assert len(qq.sent) == 1
    assert len(relay.matrix.sent) == 1
    store.close()


def test_file_media_sends_speaker_label_before_file(tmp_path):
    from qq_bridge.fit import QQ_FILE, Prepared

    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    ev = {
        "room_id": ROOM,
        "sender": "@discord_1:example.org",
        "type": "m.room.message",
        "event_id": "$file-ok",
        "content": {
            "msgtype": "m.file",
            "body": "paper.pdf",
            "filename": "paper.pdf",
            "url": "mxc://example.org/paper",
            "info": {"mimetype": "application/pdf"},
        },
    }

    async def go():
        await relay.handle_matrix_event(ev)
        job = relay._queue.get_nowait()
        relay._images.get_nowait()
        job["ready"].set_result(Prepared(b"%PDF-1.4", "paper.pdf", QQ_FILE))
        await relay._send_media(job)

    asyncio.run(go())
    assert qq.order == [
        ("text", "[D] Alice:", None),
        ("media", "FILEINFO", None, None),
    ]
    store.close()


def test_retried_file_restores_speaker_attribution_after_intervening_message(tmp_path):
    class BusyOnceQQ(FakeQQ):
        def __init__(self):
            super().__init__()
            self.fail_media = True

        async def send_group_media(self, group, file_info, *, content=None, reference=None, **kwargs):
            if self.fail_media:
                raise QQError(50015006, "系统繁忙，请稍后重试", status=500)
            return await super().send_group_media(
                group, file_info, content=content, reference=reference, **kwargs
            )

    qq = BusyOnceQQ()
    relay, store = make_relay(tmp_path, qq)
    relay.matrix.names["@bob:example.org"] = "Bob"
    file_ev = {
        "room_id": ROOM,
        "sender": "@discord_1:example.org",
        "type": "m.room.message",
        "event_id": "$file-retry",
        "content": {
            "msgtype": "m.file",
            "body": "paper.pdf",
            "filename": "paper.pdf",
            "url": "mxc://example.org/paper",
            "info": {"mimetype": "application/pdf"},
        },
    }
    (seq1,) = store.accept_transaction("t-file-retry-1", [file_ev])
    relay.incoming.put_nowait((seq1, file_ev))
    asyncio.run(_run_media_loops(relay, lambda: bool(qq.sent) and not relay._outstanding))
    assert qq.order == [("text", "[D] Alice:", None)]
    assert _pending(store)

    # Another speaker posts while the file is waiting to retry.
    bob_ev = text_event(body="hello", sender="@bob:example.org") | {"event_id": "$bob-mid"}
    (seq2,) = store.accept_transaction("t-file-retry-2", [bob_ev])
    relay.incoming.put_nowait((seq2, bob_ev))
    asyncio.run(_run_media_loops(relay, lambda: len(qq.sent) >= 2 and not relay._outstanding))

    qq.fail_media = False
    relay._claim_pending(idle=0)
    asyncio.run(_run_media_loops(relay, lambda: not _pending(store)))
    assert qq.order == [
        ("text", "[D] Alice:", None),
        ("text", "[M] Bob: hello", None),
        ("text", "[D] Alice:", None),
        ("media", "FILEINFO", None, None),
    ]
    store.close()


def test_retried_captioned_file_restores_only_speaker_label_after_intervening_qq_message(tmp_path):
    class BusyOnceQQ(FakeQQ):
        def __init__(self):
            super().__init__()
            self.fail_media = True

        async def send_group_media(self, group, file_info, *, content=None, reference=None, **kwargs):
            if self.fail_media:
                raise QQError(50015006, "系统繁忙，请稍后重试", status=500)
            return await super().send_group_media(
                group, file_info, content=content, reference=reference, **kwargs
            )

    qq = BusyOnceQQ()
    relay, store = make_relay(tmp_path, qq)
    file_ev = {
        "room_id": ROOM,
        "sender": "@discord_1:example.org",
        "type": "m.room.message",
        "event_id": "$file-cap-retry",
        "content": {
            "msgtype": "m.file",
            "body": "Here is the PDF",
            "filename": "paper.pdf",
            "url": "mxc://example.org/paper",
            "info": {"mimetype": "application/pdf"},
        },
    }
    (seq,) = store.accept_transaction("t-file-cap-retry", [file_ev])
    relay.incoming.put_nowait((seq, file_ev))
    asyncio.run(_run_media_loops(relay, lambda: bool(qq.sent) and not relay._outstanding))
    assert qq.order == [("text", "[D] Alice: Here is the PDF", None)]

    # A QQ member speaks in the group before the retry fires.
    asyncio.run(relay.inject_qq_message("G", "M1", "QQUser", "hi"))

    qq.fail_media = False
    relay._claim_pending(idle=0)
    asyncio.run(_run_media_loops(relay, lambda: not _pending(store)))
    assert qq.order == [
        ("text", "[D] Alice: Here is the PDF", None),
        ("text", "[D] Alice:", None),
        ("media", "FILEINFO", None, None),
    ]
    store.close()


def test_retried_file_restores_speaker_attribution_after_restart_with_intervening_message(tmp_path):
    class FailMediaQQ(FakeQQ):
        async def send_group_media(self, *args, **kwargs):
            raise QQError(50015006, "busy", status=500)

    qq1 = FailMediaQQ()
    relay1, store = make_relay(tmp_path, qq1)
    relay1.matrix.names["@bob:example.org"] = "Bob"
    file_ev = {
        "room_id": ROOM,
        "sender": "@discord_1:example.org",
        "type": "m.room.message",
        "event_id": "$file-restart-retry",
        "content": {
            "msgtype": "m.file",
            "body": "paper.pdf",
            "filename": "paper.pdf",
            "url": "mxc://example.org/paper",
            "info": {"mimetype": "application/pdf"},
        },
    }
    (seq1,) = store.accept_transaction("t-file-restart-1", [file_ev])
    relay1.incoming.put_nowait((seq1, file_ev))
    asyncio.run(_run_media_loops(relay1, lambda: bool(qq1.sent) and not relay1._outstanding))

    # Another message lands in the group before the bridge restarts.
    bob_ev = text_event(body="after", sender="@bob:example.org") | {"event_id": "$bob-after"}
    (seq2,) = store.accept_transaction("t-file-restart-2", [bob_ev])
    relay1.incoming.put_nowait((seq2, bob_ev))
    asyncio.run(_run_media_loops(relay1, lambda: len(qq1.sent) >= 2 and not relay1._outstanding))

    qq2 = FakeQQ()
    relay2 = Relay(relay1.cfg, store, FakeMatrix(), qq2)
    relay2._labels = dict(relay1._labels)
    relay2._claim_pending(idle=0)
    asyncio.run(_run_media_loops(relay2, lambda: not _pending(store)))
    assert qq2.order == [
        ("text", "[D] Alice:", None),
        ("media", "FILEINFO", None, None),
    ]
    store.close()


def test_og_preview_for_matrix_link_sends_summary_and_image_to_qq_only(tmp_path, monkeypatch):
    from qq_bridge import og
    from qq_bridge.fit import QQ_IMAGE, Prepared

    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    card = og.Card(
        url="https://proj.example.org/release",
        title="Release v2",
        description="Highlights and benchmarks.",
        site_name="Our Project",
        image="https://proj.example.org/og.png",
    )

    async def fake_fetch(session, url, **_kwargs):
        assert url == "https://proj.example.org/release"
        return card

    async def fake_download(session, image_url):
        assert image_url == "https://proj.example.org/og.png"
        return b"\x89PNG\r\n\x1a\npng", "image/png"

    async def fake_prepare(data, msgtype, mimetype, filename, force=False):
        return Prepared(data, filename, QQ_IMAGE)

    monkeypatch.setattr("qq_bridge.relay.og.fetch", fake_fetch)
    monkeypatch.setattr("qq_bridge.relay.og.download_image", fake_download)
    monkeypatch.setattr("qq_bridge.relay.prepare", fake_prepare)

    asyncio.run(
        relay.handle_matrix_event(
            text_event(body="check https://proj.example.org/release")
        )
    )
    assert relay._twitter.empty()
    job = relay._og.get_nowait()
    assert job["url"] == "https://proj.example.org/release"
    assert job["reply_id"] is None

    delivered = asyncio.run(relay._expand_og(job))
    assert delivered is True
    assert qq.sent == [
        (
            "G",
            "🔗 Release v2 · Our Project\n▎ Highlights and benchmarks.\nhttps://proj.example.org/release",
            None,
        )
    ]
    assert qq.uploads == [("G", "og.png", QQ_IMAGE)]
    assert qq.media == [("G", "FILEINFO")]
    assert qq.text_replies == [(None, 1)]
    assert qq.media_replies == [(None, 1)]
    assert relay.matrix.sent == []
    store.close()


def test_og_preview_for_qq_link_replies_passively_and_never_posts_to_matrix(
    tmp_path, monkeypatch
):
    from qq_bridge import og
    from qq_bridge.fit import QQ_IMAGE, Prepared

    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    relay._incoming = ROOM
    card = og.Card(
        url="https://proj.example.org/docs",
        title="Docs",
        description="Guide.",
        site_name="Our Project",
        image="https://proj.example.org/og.jpg",
    )

    async def fake_fetch(session, url, **_kwargs):
        return card

    async def fake_download(session, image_url):
        return b"\xff\xd8\xffjpg", "image/jpeg"

    async def fake_prepare(data, msgtype, mimetype, filename, force=False):
        return Prepared(data, filename, QQ_IMAGE)

    monkeypatch.setattr("qq_bridge.relay.og.fetch", fake_fetch)
    monkeypatch.setattr("qq_bridge.relay.og.download_image", fake_download)
    monkeypatch.setattr("qq_bridge.relay.prepare", fake_prepare)

    asyncio.run(
        relay._on_group_message(
            {
                "group_openid": "G",
                "id": "Q42",
                "author": {"member_openid": "m1", "username": "Bob"},
                "content": "see https://proj.example.org/docs",
            }
        )
    )
    matrix_count_before = len(relay.matrix.sent)
    job = relay._og.get_nowait()
    assert job["reply_id"] == "Q42"

    delivered = asyncio.run(relay._expand_og(job))
    assert delivered is True
    assert qq.text_replies == [("Q42", 1)]
    assert qq.media == [("G", "FILEINFO")]
    assert qq.media_replies == [("Q42", 2)]
    assert len(relay.matrix.sent) == matrix_count_before
    store.close()


def test_og_preview_is_deduplicated_and_persists_across_reopen(tmp_path, monkeypatch):
    from qq_bridge import og

    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    card = og.Card(
        url="https://proj.example.org/page",
        title="Page",
        description="Summary",
        site_name="Proj",
        image=None,
    )

    async def fake_fetch(session, url, **_kwargs):
        return card

    monkeypatch.setattr("qq_bridge.relay.og.fetch", fake_fetch)
    job = {"group": "G", "url": "https://proj.example.org/page", "reply_id": None}
    assert asyncio.run(relay._expand_og(job)) is True
    assert asyncio.run(relay._expand_og(job)) is True
    assert len(qq.sent) == 1
    path = relay.cfg.state_path
    store.close()

    reopened = Store(path)
    assert reopened.og_recent("G", "https://proj.example.org/page", 600) is True
    reopened.close()


def test_og_skips_twitter_links_and_respects_toggle(tmp_path):
    relay, store = make_relay(tmp_path, FakeQQ())
    asyncio.run(
        relay.handle_matrix_event(
            text_event(body="see https://x.com/Alice/status/123")
        )
    )
    assert not relay._twitter.empty()
    assert relay._og.empty()
    store.close()

    relay_off, store_off = make_relay(
        tmp_path / "off", FakeQQ(), og_cfg=OGConfig(enabled=False)
    )
    asyncio.run(
        relay_off.handle_matrix_event(
            text_event(body="see https://proj.example.org/page")
        )
    )
    assert relay_off._og.empty()
    store_off.close()


def test_config_loads_and_validates_og_section(tmp_path):
    from qq_bridge.config import ConfigError, load

    base = """
[matrix]
homeserver = "http://hs"
domain = "example.org"
as_token = "as"
hs_token = "hs"
bot_mxid = "@qqbot:example.org"

[qq]
group = "G"
incoming = "#in:example.org"

[[room]]
alias = "#in:example.org"
label = "in"
"""
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        base
        + """
[og]
enabled = true
allow_domains = ["Example.Org", ".docs.mkpo.li"]
deny_domains = ["private.example.org"]
""",
        encoding="utf-8",
    )
    cfg = load(cfg_path)
    assert cfg.og == OGConfig(
        enabled=True,
        allow_domains=("example.org", "docs.mkpo.li"),
        deny_domains=("private.example.org",),
    )

    cfg_path.write_text(base + '\n[og]\nenabled = "yes"\n', encoding="utf-8")
    try:
        load(cfg_path)
    except ConfigError:
        pass
    else:
        raise AssertionError("expected ConfigError for non-boolean og.enabled")


def test_malformed_port_url_still_relays_matrix_message(tmp_path):
    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    body = "bad ports https://example.org:bad/page and https://example.org:99999/page"
    asyncio.run(relay.handle_matrix_event(text_event(body=body)))
    queued = relay._queue.get_nowait()
    assert body in queued["text"]
    assert relay._og.empty()
    store.close()


def test_mixed_twitter_and_og_qq_message_uses_distinct_msg_seq(tmp_path, monkeypatch):
    from qq_bridge import og
    from qq_bridge.fit import QQ_IMAGE, Prepared

    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    relay._incoming = ROOM

    async def fake_tweet_fetch(session, link):
        return _tweet_post(link.status)

    async def fake_og_fetch(session, url, **_kwargs):
        return og.Card(
            url=url,
            title="Project",
            description="Summary",
            site_name="Proj",
            image="https://proj.example.org/og.png",
        )

    async def fake_og_download(session, image_url):
        return b"\x89PNG\r\n\x1a\npng", "image/png"

    async def fake_prepare(data, msgtype, mimetype, filename, force=False):
        return Prepared(data, filename, QQ_IMAGE)

    monkeypatch.setattr("qq_bridge.relay.twitter.fetch", fake_tweet_fetch)
    monkeypatch.setattr("qq_bridge.relay.og.fetch", fake_og_fetch)
    monkeypatch.setattr("qq_bridge.relay.og.download_image", fake_og_download)
    monkeypatch.setattr("qq_bridge.relay.prepare", fake_prepare)

    asyncio.run(
        relay._on_group_message(
            {
                "group_openid": "G",
                "id": "Q99",
                "author": {"member_openid": "m1", "username": "Bob"},
                "content": "https://x.com/Alice/status/123 and https://proj.example.org/a",
            }
        )
    )
    tweet_job = relay._twitter.get_nowait()
    og_job = relay._og.get_nowait()
    asyncio.run(relay._expand_tweet(tweet_job))
    asyncio.run(relay._expand_og(og_job))

    all_replies = qq.text_replies + qq.media_replies
    assert [msg_id for msg_id, _ in all_replies] == ["Q99", "Q99", "Q99"]
    seqs = [seq for _, seq in all_replies]
    assert seqs == [1, 2, 3]
    store.close()


def test_passive_reply_pool_allocates_five_slots_per_inbound_msg_id_and_rotates(tmp_path):
    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    relay._incoming = ROOM

    async def go():
        await relay._on_group_message(
            {
                "group_openid": "G",
                "id": "Q1",
                "author": {"member_openid": "m1", "username": "Alice"},
                "content": "first",
            }
        )
        await relay._on_group_message(
            {
                "group_openid": "G",
                "id": "Q2",
                "author": {"member_openid": "m2", "username": "Bob"},
                "content": "second",
            }
        )
        # 6 Matrix->QQ sends consume Q1 (seq 1..5), then rotate to Q2 (seq 1).
        for idx in range(6):
            ev = text_event(body=f"reply {idx}") | {"event_id": f"$r{idx}"}
            await relay.handle_matrix_event(ev)
        while not relay._queue.empty():
            await relay._send_text(relay._queue.get_nowait())

    asyncio.run(go())
    assert qq.text_replies == [
        ("Q1", 1),
        ("Q1", 2),
        ("Q1", 3),
        ("Q1", 4),
        ("Q1", 5),
        ("Q2", 1),
    ]
    store.close()


def test_matrix_origin_og_preview_uses_passive_reply_pool_and_retires_bad_id(tmp_path, monkeypatch):
    from qq_bridge import og
    from qq_bridge.qq import QQError

    class RejectFirstBadIdQQ(FakeQQ):
        def __init__(self):
            super().__init__()
            self.rejected = False

        async def send_group_text(self, group, text, *, msg_id=None, msg_seq=1, reference=None):
            if not self.rejected and msg_id == "Q_OLD":
                self.rejected = True
                raise QQError(40034005, "bad msg_id", status=400)
            return await super().send_group_text(
                group, text, msg_id=msg_id, msg_seq=msg_seq, reference=reference
            )

    qq = RejectFirstBadIdQQ()
    relay, store = make_relay(tmp_path, qq)
    relay._incoming = ROOM
    relay._record_passive_msg_id("G", "Q_OLD")
    relay._record_passive_msg_id("G", "Q_FRESH")

    async def fake_download(_session, _url):
        return b"\x89PNG\r\n\x1a\n" + b"\x00" * 32, "image/png"

    monkeypatch.setattr(og, "download_image", fake_download)
    card = og.Card(
        url="https://glyphatlas.org/zh-Hant",
        title="字形大圖譜",
        description="歷史寫本與刻本字形",
        site_name="Glyph Atlas",
        image="https://glyphatlas.org/og.png",
    )

    ok = asyncio.run(relay._send_og_card(card, "G", reply_id=None))
    assert ok is True
    # Q_OLD was retired on 40034005; text and image both fell through to Q_FRESH passive slots.
    assert qq.text_replies == [("Q_FRESH", 1)]
    assert qq.media_replies == [("Q_FRESH", 2)]
    store.close()


def test_persona_bot_routes_fish_messages_and_auto_learns_group_and_passive_slots(tmp_path):
    from dataclasses import replace
    from qq_bridge.config import PersonaConfig

    primary_qq = FakeQQ()
    fish_qq = FakeQQ()
    base_relay, store = make_relay(tmp_path, primary_qq)
    cfg = replace(
        base_relay.cfg,
        personas=(
            PersonaConfig(
                name="fish",
                matrix_users=("@fish:example.org",),
                app_id="fish-app",
                app_secret="fish-secret",
                group="",
                strip_prefix=True,
            ),
        ),
    )
    matrix = FakeMatrix()
    relay = Relay(cfg, store, matrix, primary_qq, persona_clients={"fish": fish_qq})
    relay._rooms = {ROOM: cfg.qq.group}
    relay._labels = {ROOM: "中文"}
    relay._incoming = ROOM

    async def go():
        # Before fish bot has learned its group_openid, messages fall back to primary bot.
        await relay.handle_matrix_event(
            text_event(sender="@fish:example.org", body="before bind") | {"event_id": "$f0"}
        )
        await relay._send_text(relay._queue.get_nowait())

        # Persona bot receives a QQ group event: learns group_openid + passive msg_id,
        # without duplicating QQ->Matrix relay.
        await relay.on_persona_qq_event(
            "fish",
            "GROUP_MESSAGE_CREATE",
            {"group_openid": "G_FISH", "id": "QF1", "content": "hi"},
        )

        # Now fish speaks natively through fish_qq without [M] [中文] prefix, using passive slot QF1.
        await relay.handle_matrix_event(
            text_event(sender="@fish:example.org", body="收到，馬上去查～ 🐳") | {"event_id": "$f1"}
        )
        # Other users still route through primary_qq with full prefix.
        await relay.handle_matrix_event(
            text_event(sender="@alice:example.org", body="hello") | {"event_id": "$a1"}
        )
        while not relay._queue.empty():
            await relay._send_text(relay._queue.get_nowait())

    asyncio.run(go())
    assert store.meta("persona_group:fish") == "G_FISH"
    # No QQ->Matrix relay was triggered by on_persona_qq_event.
    assert matrix.sent == []
    # Primary bot got the pre-bind fallback + Alice's message.
    assert len(primary_qq.sent) == 2
    assert "before bind" in primary_qq.sent[0][1]
    assert "hello" in primary_qq.sent[1][1]
    # Fish bot got fish's message cleanly stripped of [M] prefix and sent passively via QF1.
    assert fish_qq.sent == [("G_FISH", "收到，馬上去查～ 🐳", None)]
    assert fish_qq.text_replies == [("QF1", 1)]
    store.close()


def test_config_loads_persona_entries(tmp_path):
    from qq_bridge import config

    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text(
        """
[matrix]
homeserver = "http://127.0.0.1:8008"
domain = "example.org"
as_token = "a"
hs_token = "h"
bot_mxid = "@qq:example.org"

[qq]
app_id = "1"
app_secret = "s"
group = "G"
incoming = "#zh:example.org"

[[room]]
alias = "#zh:example.org"
label = "中文"

[[persona]]
name = "fish"
matrix_users = ["@fish:example.org"]
app_id = "2"
app_secret = "s2"
strip_prefix = true
""",
        encoding="utf-8",
    )
    loaded = config.load(cfg_file)
    assert len(loaded.personas) == 1
    assert loaded.personas[0].name == "fish"
    assert loaded.personas[0].matrix_users == ("@fish:example.org",)
    assert loaded.personas[0].app_id == "2"
    assert loaded.personas[0].strip_prefix is True


def test_persona_group_at_mention_is_preserved_in_matrix_m_mentions(tmp_path):
    from dataclasses import replace
    from qq_bridge.config import PersonaConfig

    primary_qq = FakeQQ()
    fish_qq = FakeQQ()
    base_relay, store = make_relay(tmp_path, primary_qq)
    cfg = replace(
        base_relay.cfg,
        personas=(
            PersonaConfig(
                name="fish",
                matrix_users=("@bigfatfish:example.org",),
                app_id="fish-app",
                app_secret="fish-secret",
                group="G_FISH",
                strip_prefix=True,
            ),
        ),
    )
    matrix = FakeMatrix()
    relay = Relay(cfg, store, matrix, primary_qq, persona_clients={"fish": fish_qq})
    relay._rooms = {ROOM: cfg.qq.group}
    relay._labels = {ROOM: "中文"}
    relay._incoming = ROOM

    async def go():
        # QQ delivers GROUP_AT_MESSAGE_CREATE to persona bot with @bot already stripped,
        # followed by GROUP_MESSAGE_CREATE to primary bot with the same stripped text.
        await relay.on_persona_qq_event(
            "fish",
            "GROUP_AT_MESSAGE_CREATE",
            {"group_openid": "G_FISH", "id": "QAT1", "content": " 嗷嗷叫"},
        )
        await relay._on_group_message(
            {
                "group_openid": cfg.qq.group,
                "id": "QM1",
                "author": {"member_openid": "m1", "username": "你家胡妹"},
                "content": " 嗷嗷叫",
            }
        )

    asyncio.run(go())
    assert len(matrix.sent) == 1
    payload = matrix.sent[0][2]
    assert payload["body"] == "嗷嗷叫"
    assert payload["m.mentions"] == {"user_ids": ["@bigfatfish:example.org"]}

    # 2. Multi-mention message with different per-bot <@openid> tags still matches.
    async def go_multi():
        await relay.on_persona_qq_event(
            "fish",
            "GROUP_AT_MESSAGE_CREATE",
            {"group_openid": "G_FISH", "id": "QAT2", "content": " 推荐工作流，比如<@PERSONA_U2> 刚才标注的"},
        )
        await relay._on_group_message(
            {
                "group_openid": cfg.qq.group,
                "id": "QM2",
                "author": {"member_openid": "m2", "username": "老赵"},
                "content": " 推荐工作流，比如<@PRIMARY_U2> 刚才标注的",
                "mentions": [{"member_openid": "PRIMARY_U2", "username": "千千结"}],
            }
        )

    asyncio.run(go_multi())
    assert matrix.sent[-1][2]["m.mentions"] == {"user_ids": ["@bigfatfish:example.org"]}

    # 3. Primary GROUP_MESSAGE_CREATE arriving slightly BEFORE persona GROUP_AT_MESSAGE_CREATE still correlates.
    async def go_race():
        async def delayed_at():
            await asyncio.sleep(0.05)
            await relay.on_persona_qq_event(
                "fish",
                "GROUP_AT_MESSAGE_CREATE",
                {"group_openid": "G_FISH", "id": "QAT3", "content": " 晚到一下"},
            )

        await asyncio.gather(
            relay._on_group_message(
                {
                    "group_openid": cfg.qq.group,
                    "id": "QM3",
                    "author": {"member_openid": "m2", "username": "老赵"},
                    "content": " 晚到一下",
                }
            ),
            delayed_at(),
        )

    asyncio.run(go_race())
    assert matrix.sent[-1][2]["m.mentions"] == {"user_ids": ["@bigfatfish:example.org"]}

    # 4. Primary mentions list carrying persona bot_username resolves directly with zero wait.
    fish_qq.bot_username = "大肥魚"

    async def go_direct_mention():
        await relay._on_group_message(
            {
                "group_openid": cfg.qq.group,
                "id": "QM4",
                "author": {"member_openid": "m2", "username": "老赵"},
                "content": "<@FISH_OID> 直接带mentions",
                "mentions": [{"member_openid": "FISH_OID", "username": "大肥魚", "bot": True}],
            }
        )

    asyncio.run(go_direct_mention())
    assert matrix.sent[-1][2]["m.mentions"] == {"user_ids": ["@bigfatfish:example.org"]}
    store.close()


def test_persona_mid_message_trailing_bare_attachment_and_plaintext_mentions(tmp_path):
    from dataclasses import replace
    from qq_bridge.config import PersonaConfig
    from qq_bridge.matrix import MatrixError

    primary_qq = FakeQQ()
    fish_qq = FakeQQ()
    fish_qq.bot_username = "大肥魚"
    base_relay, store = make_relay(tmp_path, primary_qq)
    cfg = replace(
        base_relay.cfg,
        personas=(
            PersonaConfig(
                name="fish",
                matrix_users=("@bigfatfish:example.org",),
                app_id="fish-app",
                app_secret="fish-secret",
                group="G_FISH",
                strip_prefix=True,
            ),
        ),
    )
    matrix = FakeMatrix()
    # Matrix display name intentionally differs from QQ bot_username ("大肥魚").
    matrix.members = {
        ROOM: {"@bigfatfish:example.org": {"display_name": "fish-bot"}},
    }
    relay = Relay(cfg, store, matrix, primary_qq, persona_clients={"fish": fish_qq})
    relay._rooms = {ROOM: cfg.qq.group}
    relay._labels = {ROOM: "中文"}
    relay._incoming = ROOM

    # 1. Mid-message and trailing native @bot mentions survive primary-before-persona WS race.
    async def go_mid_and_trailing_race():
        async def delayed_mid():
            await asyncio.sleep(0.05)
            await relay.on_persona_qq_event(
                "fish",
                "GROUP_AT_MESSAGE_CREATE",
                {"group_openid": "G_FISH", "id": "QAT_MID", "content": "請問  這個怎麼辦"},
            )

        await asyncio.gather(
            relay._on_group_message(
                {
                    "group_openid": cfg.qq.group,
                    "id": "QM_MID",
                    "author": {"member_openid": "m1", "username": "你家胡妹"},
                    "content": "請問  這個怎麼辦",
                }
            ),
            delayed_mid(),
        )

        async def delayed_trailing():
            await asyncio.sleep(0.05)
            await relay.on_persona_qq_event(
                "fish",
                "GROUP_AT_MESSAGE_CREATE",
                {"group_openid": "G_FISH", "id": "QAT_END", "content": "幫我看看 "},
            )

        await asyncio.gather(
            relay._on_group_message(
                {
                    "group_openid": cfg.qq.group,
                    "id": "QM_END",
                    "author": {"member_openid": "m1", "username": "你家胡妹"},
                    "content": "幫我看看 ",
                }
            ),
            delayed_trailing(),
        )

    asyncio.run(go_mid_and_trailing_race())
    assert matrix.sent[-2][2]["m.mentions"] == {"user_ids": ["@bigfatfish:example.org"]}
    assert matrix.sent[-1][2]["m.mentions"] == {"user_ids": ["@bigfatfish:example.org"]}

    # 2. Bare @大肥魚 (no text, no attachments) emits a Matrix pill message with m.mentions.
    async def go_bare():
        await relay.on_persona_qq_event(
            "fish",
            "GROUP_AT_MESSAGE_CREATE",
            {"group_openid": "G_FISH", "id": "QAT_BARE", "content": " "},
        )
        await relay._on_group_message(
            {
                "group_openid": cfg.qq.group,
                "id": "QM_BARE",
                "author": {"member_openid": "m1", "username": "你家胡妹"},
                "content": " ",
            }
        )

    asyncio.run(go_bare())
    bare_payload = matrix.sent[-1][2]
    assert bare_payload["body"] == "@大肥魚"
    assert bare_payload["m.mentions"] == {"user_ids": ["@bigfatfish:example.org"]}
    assert "https://matrix.to/#/@bigfatfish:example.org" in bare_payload["formatted_body"]

    # 3. Attachment-only @大肥魚 attaches m.mentions to the first relayed media event only.
    sent_attachments: list[dict] = []

    async def fake_send_attachment(room_id, ghost, attachment, *, reply_to=None, mentions=None, timeout=None):
        sent_attachments.append({"filename": attachment.get("filename"), "mentions": mentions})
        return f"$att{len(sent_attachments)}"

    relay._send_attachment = fake_send_attachment

    async def go_attachment_only():
        await relay.on_persona_qq_event(
            "fish",
            "GROUP_AT_MESSAGE_CREATE",
            {"group_openid": "G_FISH", "id": "QAT_ATT", "content": " "},
        )
        await relay._on_group_message(
            {
                "group_openid": cfg.qq.group,
                "id": "QM_ATT",
                "author": {"member_openid": "m1", "username": "你家胡妹"},
                "content": " ",
                "attachments": [
                    {"content_type": "image/png", "filename": "a.png", "url": "https://example.invalid/a.png"},
                    {"content_type": "image/png", "filename": "b.png", "url": "https://example.invalid/b.png"},
                ],
            }
        )

    asyncio.run(go_attachment_only())
    assert sent_attachments == [
        {"filename": "a.png", "mentions": ["@bigfatfish:example.org"]},
        {"filename": "b.png", "mentions": None},
    ]

    # 4. Plain-text @大肥魚 resolves via persona bot_username even when Matrix display name differs,
    #    and multi-account personas include all configured Matrix users.
    multi_cfg = replace(
        cfg,
        personas=(
            PersonaConfig(
                name="fish",
                matrix_users=("@bigfatfish:example.org", "@bigfatfish_alt:example.org"),
                app_id="fish-app",
                app_secret="fish-secret",
                group="G_FISH",
                strip_prefix=True,
            ),
        ),
    )
    multi_relay = Relay(multi_cfg, store, matrix, primary_qq, persona_clients={"fish": fish_qq})
    multi_relay._rooms = {ROOM: cfg.qq.group}
    multi_relay._labels = {ROOM: "中文"}
    multi_relay._incoming = ROOM

    async def go_plaintext():
        await multi_relay._on_group_message(
            {
                "group_openid": cfg.qq.group,
                "id": "QM_PLAIN",
                "author": {"member_openid": "m1", "username": "你家胡妹"},
                "content": "@大肥魚 你在嗎",
            }
        )

    asyncio.run(go_plaintext())
    plain_payload = matrix.sent[-1][2]
    assert plain_payload["m.mentions"] == {
        "user_ids": ["@bigfatfish:example.org", "@bigfatfish_alt:example.org"]
    }
    assert "https://matrix.to/#/@bigfatfish:example.org" in plain_payload["formatted_body"]

    # 5. Transient send failure on a text message with mentions must NOT fall back to a bare mention.
    orig_send = matrix.send_message
    attempts: list[str] = []

    async def fail_once(room_id, sender, payload):
        attempts.append(payload["body"])
        if len(attempts) == 1:
            raise MatrixError(503, "temporary failure")
        return await orig_send(room_id, sender, payload)

    matrix.send_message = fail_once

    async def go_transient_fail():
        msg = {
            "group_openid": cfg.qq.group,
            "id": "QM_TRANSIENT",
            "author": {"member_openid": "m1", "username": "你家胡妹"},
            "content": "@大肥魚 請解釋這張圖",
        }
        await relay._on_group_message(msg)
        assert store.event_for_qq("QM_TRANSIENT") is None
        await relay._on_group_message(msg)
        assert store.event_for_qq("QM_TRANSIENT") is not None

    asyncio.run(go_transient_fail())
    assert attempts == ["@大肥魚 請解釋這張圖", "@大肥魚 請解釋這張圖"]
    store.close()


def test_primary_bot_suppresses_persona_bot_echo_and_persists_member_openid(tmp_path):
    from dataclasses import replace
    from qq_bridge.config import PersonaConfig

    primary_qq = FakeQQ()
    fish_qq = FakeQQ()
    fish_qq.bot_username = "大肥魚"
    base_relay, store = make_relay(tmp_path, primary_qq)
    cfg = replace(
        base_relay.cfg,
        personas=(
            PersonaConfig(
                name="fish",
                matrix_users=("@bigfatfish:example.org",),
                app_id="fish-app",
                app_secret="fish-secret",
                group="G_FISH",
                strip_prefix=True,
            ),
        ),
    )
    matrix = FakeMatrix()
    relay = Relay(cfg, store, matrix, primary_qq, persona_clients={"fish": fish_qq})
    relay._rooms = {ROOM: cfg.qq.group}
    relay._labels = {ROOM: "中文"}
    relay._incoming = ROOM

    async def go():
        # Primary bot receives GROUP_MESSAGE_CREATE for a message posted by persona bot 大肥魚.
        await relay._on_group_message(
            {
                "group_openid": cfg.qq.group,
                "id": "Q_ECHO_1",
                "author": {"member_openid": "FISH_BOT_OID", "username": "大肥魚"},
                "content": "收到，馬上去查～ 🐳",
            }
        )
        # Even if username later changes, persisted member_openid still suppresses echo.
        await relay._on_group_message(
            {
                "group_openid": cfg.qq.group,
                "id": "Q_ECHO_2",
                "author": {"member_openid": "FISH_BOT_OID", "username": "other"},
                "content": "echo 2",
            }
        )

    asyncio.run(go())
    assert matrix.sent == []
    assert "FISH_BOT_OID" in (store.meta("persona_member_openids") or "")
    store.close()


def test_persona_skips_cross_bot_reference_and_falls_back_on_40034105(tmp_path):
    from dataclasses import replace
    from qq_bridge.config import PersonaConfig
    from qq_bridge.qq import QQError

    class ProactiveBlockedQQ(FakeQQ):
        async def send_group_text(self, group, text, *, msg_id=None, msg_seq=1, reference=None):
            if msg_id is None:
                raise QQError(40034105, "proactive disabled", status=400)
            return await super().send_group_text(
                group, text, msg_id=msg_id, msg_seq=msg_seq, reference=reference
            )

    primary_qq = FakeQQ()
    fish_qq = ProactiveBlockedQQ()
    base_relay, store = make_relay(tmp_path, primary_qq)
    cfg = replace(
        base_relay.cfg,
        personas=(
            PersonaConfig(
                name="fish",
                matrix_users=("@bigfatfish:example.org",),
                app_id="fish-app",
                app_secret="fish-secret",
                group="G_FISH",
                strip_prefix=True,
            ),
        ),
    )
    matrix = FakeMatrix()
    relay = Relay(cfg, store, matrix, primary_qq, persona_clients={"fish": fish_qq})
    relay._rooms = {ROOM: cfg.qq.group}
    relay._labels = {ROOM: "中文"}
    relay._incoming = ROOM

    # Primary bot saw a QQ message $q1; persona bot should NOT attach its cross-bot reference.
    store.add_message("Q_ORIG", cfg.qq.group, ROOM, "$q1", None, "qq")
    relay._record_passive_msg_id(cfg.qq.group, "Q_PRIMARY_PASSIVE")

    async def go():
        ev = text_event(sender="@bigfatfish:example.org", body="主動推播測試") | {
            "event_id": "$f_proactive",
            "content": {
                "msgtype": "m.text",
                "body": "主動推播測試",
                "m.relates_to": {"m.in_reply_to": {"event_id": "$q1"}},
            },
        }
        await relay.handle_matrix_event(ev)
        job = relay._queue.get_nowait()
        assert job["reference"] is None
        ok = await relay._send_text(job)
        assert ok is True

    asyncio.run(go())
    # fish_qq raised 40034105 (no passive slot on G_FISH), so primary_qq delivered it cleanly.
    assert fish_qq.sent == []
    assert primary_qq.sent == [(cfg.qq.group, "主動推播測試", None)]
    assert primary_qq.text_replies == [("Q_PRIMARY_PASSIVE", 1)]
    store.close()


def test_qq_plain_at_mentions_resolve_discord_only_members_to_matrix_pills_and_mentions(tmp_path):
    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    relay._incoming = ROOM
    relay.matrix.members_joined = {
        "@discord_444:example.org": {"display_name": "小隹"},
        "@discord_555:example.org": {"display_name": "Echo (Discord)"},
        "@mkpoli:example.org": {"display_name": "まくぽり"},
        "@qq_u1:example.org": {"display_name": "玄晖allen"},
        "@qq_u4:example.org": {"display_name": "小隹"},
        "@discordbot:example.org": {"display_name": "Discord"},
    }

    async def go():
        # 1. Message with no plain `@` outside <@openid> skips joined_members lookup.
        await relay.on_qq_event(
            "GROUP_MESSAGE_CREATE",
            {
                "id": "QQ-NO-PLAIN",
                "group_openid": "G",
                "author": {"member_openid": "SENDER", "username": "路人"},
                "content": "<@U1> 你好",
                "mentions": [{"id": "U1", "username": "玄晖allen"}],
            },
        )
        assert relay.matrix.joined_members_calls == 0
        assert "m.mentions" not in relay.matrix.sent[-1][2]

        # 2. 3 native QQ mentions + 1 Discord-only plain `@小隹`: Discord user gets Matrix pill + m.mentions.
        await relay.on_qq_event(
            "GROUP_MESSAGE_CREATE",
            {
                "id": "QQ-MIXED",
                "group_openid": "G",
                "author": {"member_openid": "SENDER", "username": "路人"},
                "content": "<@U1> <@U2> <@U3> @小隹 晚上开会",
                "mentions": [
                    {"id": "U1", "username": "玄晖allen"},
                    {"id": "U2", "username": "Syzygy"},
                    {"id": "U3", "username": "千千结"},
                ],
            },
        )
        assert relay.matrix.joined_members_calls == 1
        payload = relay.matrix.sent[-1][2]
        assert payload["body"] == "@玄晖allen @Syzygy @千千结 @小隹 晚上开会"
        assert '<a href="https://matrix.to/#/@discord_444:example.org">@小隹</a>' in payload["formatted_body"]
        assert '<a href="https://matrix.to/#/@qq_u1:example.org">@玄晖allen</a>' in payload["formatted_body"]
        assert payload["m.mentions"] == {"user_ids": ["@discord_444:example.org"]}

        # 3. Stripped bridge suffix (`Echo (Discord)` -> `@Echo`), native Matrix localpart (`@mkpoli`),
        # and bridge bots (`@Discord`) are ignored; cache is reused without refetching.
        await relay.on_qq_event(
            "GROUP_MESSAGE_CREATE",
            {
                "id": "QQ-SUFFIX",
                "group_openid": "G",
                "author": {"member_openid": "SENDER", "username": "路人"},
                "content": "叫一下@Echo 和 @mkpoli，不要ping @Discord",
            },
        )
        assert relay.matrix.joined_members_calls == 1
        payload2 = relay.matrix.sent[-1][2]
        assert payload2["m.mentions"] == {
            "user_ids": ["@discord_555:example.org", "@mkpoli:example.org"]
        }
        assert '<a href="https://matrix.to/#/@discord_555:example.org">@Echo</a>' in payload2["formatted_body"]
        assert '<a href="https://matrix.to/#/@mkpoli:example.org">@mkpoli</a>' in payload2["formatted_body"]
        assert "@discordbot:example.org" not in payload2["formatted_body"]

        # 4. m.room.member invalidates the cache so newly joined Discord members resolve immediately.
        relay.matrix.members_joined["@discord_666:example.org"] = {"display_name": "新人"}
        await relay.handle_matrix_event(
            {
                "type": "m.room.member",
                "room_id": ROOM,
                "sender": "@discord_666:example.org",
                "state_key": "@discord_666:example.org",
                "content": {"membership": "join", "displayname": "新人"},
            }
        )
        await relay.on_qq_event(
            "GROUP_MESSAGE_CREATE",
            {
                "id": "QQ-NEW-MEMBER",
                "group_openid": "G",
                "author": {"member_openid": "SENDER", "username": "路人"},
                "content": "@新人 欢迎",
            },
        )
        assert relay.matrix.joined_members_calls == 2
        assert relay.matrix.sent[-1][2]["m.mentions"] == {
            "user_ids": ["@discord_666:example.org"]
        }

        # 5. Matrix/Discord -> QQ `_mention_reference` also matches CJK-adjacent `@name`.
        store.set_member("G", "U_ZHU", "渚", "member")
        store.set_member_last_ref("G", "U_ZHU", "REF_ZHU")
        assert relay._mention_reference("G", {}, "叫一下@渚 看这个") == "REF_ZHU"

        # 6. Multi-chunk QQ messages preserve HTML pill and m.mentions on the chunk containing `@小隹`.
        before = len(relay.matrix.sent)
        await relay.on_qq_event(
            "GROUP_MESSAGE_CREATE",
            {
                "id": "QQ-LONG",
                "group_openid": "G",
                "author": {"member_openid": "SENDER", "username": "路人"},
                "content": "x" * 2000 + " @小隹",
            },
        )
        long_events = [p for _, _, p in relay.matrix.sent[before:]]
        assert len(long_events) == 2
        assert "m.mentions" not in long_events[0]
        assert long_events[1]["m.mentions"] == {"user_ids": ["@discord_444:example.org"]}
        assert '<a href="https://matrix.to/#/@discord_444:example.org">@小隹</a>' in long_events[1]["formatted_body"]

        # 7. An in-flight joined_members() fetch does not repopulate cache if m.room.member arrives mid-flight.
        relay._room_members.clear()
        started, release = asyncio.Event(), asyncio.Event()
        slow_calls = 0

        async def slow_joined(room):
            nonlocal slow_calls
            slow_calls += 1
            snapshot = dict(relay.matrix.members_joined)
            started.set()
            await release.wait()
            return snapshot

        relay.matrix.joined_members = slow_joined
        fetch_task = asyncio.create_task(relay._room_mention_targets(ROOM))
        await started.wait()
        relay.matrix.members_joined.pop("@discord_444:example.org", None)
        await relay.handle_matrix_event(
            {
                "type": "m.room.member",
                "room_id": ROOM,
                "sender": "@discord_444:example.org",
                "state_key": "@discord_444:example.org",
                "content": {"membership": "leave"},
            }
        )
        release.set()
        await fetch_task
        fresh_targets = await relay._room_mention_targets(ROOM)
        assert slow_calls == 2
        assert all(t.mxid != "@discord_444:example.org" for t in fresh_targets)

    asyncio.run(go())
    store.close()


def test_qq_persona_and_discord_mentions_merge_without_duplicates(tmp_path):
    from dataclasses import replace
    from qq_bridge.config import PersonaConfig

    primary_qq = FakeQQ()
    fish_qq = FakeQQ()
    base_relay, store = make_relay(tmp_path, primary_qq)
    cfg = replace(
        base_relay.cfg,
        personas=(
            PersonaConfig(
                name="fish",
                matrix_users=("@bigfatfish:example.org",),
                app_id="fish-app",
                app_secret="fish-secret",
                group="G_FISH",
                strip_prefix=True,
            ),
        ),
    )
    matrix = FakeMatrix()
    matrix.members_joined = {
        "@bigfatfish:example.org": {"display_name": "大肥魚"},
        "@discord_444:example.org": {"display_name": "小隹"},
    }
    relay = Relay(cfg, store, matrix, primary_qq, persona_clients={"fish": fish_qq})
    relay._rooms = {ROOM: cfg.qq.group}
    relay._labels = {ROOM: "中文"}
    relay._incoming = ROOM

    async def go():
        await relay.on_persona_qq_event(
            "fish",
            "GROUP_AT_MESSAGE_CREATE",
            {
                "id": "PF-1",
                "group_openid": "G_FISH",
                "content": " @小隹 @大肥魚 一起来看",
            },
        )
        await relay.on_qq_event(
            "GROUP_MESSAGE_CREATE",
            {
                "id": "QQ-BOTH",
                "group_openid": "G",
                "author": {"member_openid": "SENDER", "username": "路人"},
                "content": " @小隹 @大肥魚 一起来看",
            },
        )

    asyncio.run(go())
    payload = matrix.sent[-1][2]
    assert payload["m.mentions"] == {
        "user_ids": ["@bigfatfish:example.org", "@discord_444:example.org"]
    }
    assert '<a href="https://matrix.to/#/@discord_444:example.org">@小隹</a>' in payload["formatted_body"]
    store.close()


def test_qq_large_attachment_spools_and_streams_to_matrix_and_closes_spool(
    tmp_path, monkeypatch
):
    import qq_bridge.relay as relay_mod

    monkeypatch.setattr(relay_mod, "MEDIA_SPOOL_THRESHOLD", 4)
    chunks = [b"%PDF-1.7\n", b"0123456"]
    expected = b"".join(chunks)

    class FakeContent:
        async def iter_chunked(self, size: int):
            for chunk in chunks:
                yield chunk

    class FakeResp:
        status = 200
        headers = {"content-type": "application/pdf"}
        content = FakeContent()
        content_length = len(expected)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class FakeSession:
        def get(self, url, **kwargs):
            return FakeResp()

    seen: dict = {}

    class RecordingMatrix(FakeMatrix):
        async def upload(
            self, data, content_type, filename, user_id, *, content_length=None
        ):
            seen["is_bytes"] = isinstance(data, bytes)
            seen["obj"] = data
            seen["content_length"] = content_length
            seen["body"] = data.read()
            seen["content_type"] = content_type
            seen["filename"] = filename
            return "mxc://example.org/bigpdf"

    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    relay.matrix = RecordingMatrix()
    relay.matrix.session = FakeSession()
    relay._incoming = ROOM

    asyncio.run(
        relay.on_qq_event(
            "GROUP_MESSAGE_CREATE",
            {
                "id": "STREAM-1",
                "group_openid": "G",
                "author": {"member_openid": "U1", "username": "Alice"},
                "content": "",
                "attachments": [
                    {
                        "content_type": "application/pdf",
                        "filename": "book.pdf",
                        "size": len(expected),
                        "url": "https://gzc-download.ftn.qq.com/book.pdf",
                    }
                ],
            },
        )
    )
    assert seen["is_bytes"] is False
    assert seen["content_length"] == len(expected)
    assert seen["body"] == expected
    assert seen["obj"].closed is True
    assert len(relay.matrix.sent) == 1
    assert relay.matrix.sent[0][2] == {
        "msgtype": "m.file",
        "body": "book.pdf",
        "url": "mxc://example.org/bigpdf",
        "info": {"mimetype": "application/pdf", "size": len(expected)},
    }
    store.close()


def test_qq_attachment_homeserver_413_posts_oversized_notice_and_closes_spool(
    tmp_path, monkeypatch
):
    from qq_bridge.matrix import MatrixError
    import qq_bridge.relay as relay_mod

    monkeypatch.setattr(relay_mod, "MEDIA_SPOOL_THRESHOLD", 4)
    payload = b"%PDF-1.7\n0123456"

    class FakeContent:
        async def iter_chunked(self, size: int):
            yield payload

    class FakeResp:
        status = 200
        headers = {"content-type": "application/pdf"}
        content = FakeContent()
        content_length = len(payload)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class FakeSession:
        def get(self, url, **kwargs):
            return FakeResp()

    seen: dict = {}

    class Reject413Matrix(FakeMatrix):
        async def upload(
            self, data, content_type, filename, user_id, *, content_length=None
        ):
            seen["obj"] = data
            raise MatrixError(413, '{"errcode":"M_TOO_LARGE"}')

    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    relay.matrix = Reject413Matrix()
    relay.matrix.session = FakeSession()
    relay._incoming = ROOM

    asyncio.run(
        relay.on_qq_event(
            "GROUP_MESSAGE_CREATE",
            {
                "id": "HS413-1",
                "group_openid": "G",
                "author": {"member_openid": "U1", "username": "Alice"},
                "content": "",
                "attachments": [
                    {
                        "content_type": "application/pdf",
                        "filename": "huge.pdf",
                        "size": 100_000_000,
                        "url": "https://gzc-download.ftn.qq.com/huge.pdf",
                    }
                ],
            },
        )
    )
    assert seen["obj"].closed is True
    assert len(relay.matrix.sent) == 1
    assert relay.matrix.sent[0][2] == {
        "msgtype": "m.text",
        "body": "[附件过大，未转发: huge.pdf (95.4 MiB)] https://gzc-download.ftn.qq.com/huge.pdf",
    }
    assert store.event_for_qq("HS413-1") is not None
    store.close()


def test_persona_correlates_inbound_qq_msg_id_for_native_reply_in_both_orders(tmp_path):
    from dataclasses import replace
    from qq_bridge.config import PersonaConfig

    primary_qq = FakeQQ()
    fish_qq = FakeQQ()
    base_relay, store = make_relay(tmp_path, primary_qq)
    cfg = replace(
        base_relay.cfg,
        personas=(
            PersonaConfig(
                name="fish",
                matrix_users=("@bigfatfish:example.org",),
                app_id="fish-app",
                app_secret="fish-secret",
                group="G_FISH",
                strip_prefix=True,
            ),
        ),
    )
    matrix = FakeMatrix()
    relay = Relay(cfg, store, matrix, primary_qq, persona_clients={"fish": fish_qq})
    relay._rooms = {ROOM: cfg.qq.group}
    relay._labels = {ROOM: "中文"}
    relay._incoming = ROOM

    async def go():
        # Order A: persona GROUP_AT_MESSAGE_CREATE arrives before primary GROUP_MESSAGE_CREATE.
        await relay.on_persona_qq_event(
            "fish",
            "GROUP_AT_MESSAGE_CREATE",
            {
                "id": "PF-MSG-1",
                "group_openid": "G_FISH",
                "content": " 帮我查一下",
                "message_scene": {"ext": ["msg_idx=REF_PF_1"]},
            },
        )
        await relay.on_qq_event(
            "GROUP_MESSAGE_CREATE",
            {
                "id": "PRIM-MSG-1",
                "group_openid": cfg.qq.group,
                "author": {"member_openid": "U1", "username": "玄晖allen"},
                "content": " 帮我查一下",
            },
        )
        ev1_id = f"$m{len(matrix.sent)}"

        # Order B: primary GROUP_MESSAGE_CREATE arrives before persona GROUP_AT_MESSAGE_CREATE.
        await relay.on_qq_event(
            "GROUP_MESSAGE_CREATE",
            {
                "id": "PRIM-MSG-2",
                "group_openid": cfg.qq.group,
                "author": {"member_openid": "U1", "username": "玄晖allen"},
                "content": " 第二条消息",
            },
        )
        ev2_id = f"$m{len(matrix.sent)}"
        await relay.on_persona_qq_event(
            "fish",
            "GROUP_AT_MESSAGE_CREATE",
            {
                "id": "PF-MSG-2",
                "group_openid": "G_FISH",
                "content": " 第二条消息",
            },
        )

        for idx, (target_ev, expected_ref) in enumerate(
            [(ev1_id, "REF_PF_1"), (ev2_id, "PF-MSG-2")], start=1
        ):
            ev = text_event(sender="@bigfatfish:example.org", body=f"回复{idx}") | {
                "event_id": f"$fish_reply_{idx}",
                "content": {
                    "msgtype": "m.text",
                    "body": f"回复{idx}",
                    "m.relates_to": {"m.in_reply_to": {"event_id": target_ev}},
                },
            }
            await relay.handle_matrix_event(ev)
            job = relay._queue.get_nowait()
            assert job["reference"] == expected_ref
            assert job["text"] == f"回复{idx}"
            assert await relay._send_text(job) is True

    asyncio.run(go())
    assert fish_qq.sent == [
        ("G_FISH", "回复1", "REF_PF_1"),
        ("G_FISH", "回复2", "PF-MSG-2"),
    ]
    store.close()


def test_persona_reply_prepends_quote_fallback_when_no_persona_qq_msg_id(tmp_path):
    from dataclasses import replace
    from qq_bridge.config import PersonaConfig

    class EventLookupMatrix(FakeMatrix):
        def __init__(self):
            super().__init__()
            self.full_events = {}

        async def event(self, room_id, event_id, user_id=None):
            if event_id in self.full_events:
                return self.full_events[event_id]
            return await super().event(room_id, event_id, user_id=user_id)

    primary_qq = FakeQQ()
    fish_qq = FakeQQ()
    base_relay, store = make_relay(tmp_path, primary_qq)
    cfg = replace(
        base_relay.cfg,
        personas=(
            PersonaConfig(
                name="fish",
                matrix_users=("@bigfatfish:example.org",),
                app_id="fish-app",
                app_secret="fish-secret",
                group="G_FISH",
                strip_prefix=True,
            ),
        ),
    )
    matrix = EventLookupMatrix()
    matrix.names["@qq_u1:example.org"] = "玄晖allen"
    matrix.full_events["$q_non_at"] = {
        "event_id": "$q_non_at",
        "sender": "@qq_u1:example.org",
        "content": {
            "msgtype": "m.text",
            "body": "> <@old:example.org> ignored\n\n路线图上这条版本仍为空",
        },
    }
    relay = Relay(cfg, store, matrix, primary_qq, persona_clients={"fish": fish_qq})
    relay._rooms = {ROOM: cfg.qq.group}
    relay._labels = {ROOM: "中文"}
    relay._incoming = ROOM

    # Only primary bot saw $q_non_at; persona bot has a passive slot from another message.
    store.add_message("PRIM-ONLY", cfg.qq.group, ROOM, "$q_non_at", None, "qq")
    relay._record_passive_msg_id("G_FISH", "PF-PASSIVE")

    async def go():
        ev = text_event(sender="@bigfatfish:example.org", body="老师，我核对了一下") | {
            "event_id": "$fish_quote_reply",
            "content": {
                "msgtype": "m.text",
                "body": "老师，我核对了一下",
                "m.relates_to": {"m.in_reply_to": {"event_id": "$q_non_at"}},
            },
        }
        await relay.handle_matrix_event(ev)
        job = relay._queue.get_nowait()
        assert job["reference"] is None
        assert job["text"] == "> 玄晖allen: 路线图上这条版本仍为空\n老师，我核对了一下"
        assert await relay._send_text(job) is True

    asyncio.run(go())
    assert fish_qq.sent == [
        ("G_FISH", "> 玄晖allen: 路线图上这条版本仍为空\n老师，我核对了一下", None)
    ]
    store.close()


def test_persona_reaction_scopes_reference_to_persona_group(tmp_path):
    from dataclasses import replace
    from qq_bridge.config import PersonaConfig

    primary_qq = FakeQQ()
    fish_qq = FakeQQ()
    base_relay, store = make_relay(tmp_path, primary_qq)
    cfg = replace(
        base_relay.cfg,
        personas=(
            PersonaConfig(
                name="fish",
                matrix_users=("@bigfatfish:example.org",),
                app_id="fish-app",
                app_secret="fish-secret",
                group="G_FISH",
                strip_prefix=True,
            ),
        ),
    )
    matrix = FakeMatrix()
    relay = Relay(cfg, store, matrix, primary_qq, persona_clients={"fish": fish_qq})
    relay._rooms = {ROOM: cfg.qq.group}
    relay._labels = {ROOM: "中文"}
    relay._incoming = ROOM

    store.add_message("PRIM-ONLY", cfg.qq.group, ROOM, "$q_only_primary", None, "qq")
    store.add_message("PRIM-BOTH", cfg.qq.group, ROOM, "$q_both", None, "qq")
    store.add_message("FISH-BOTH", "G_FISH", ROOM, "$q_both", None, "qq")
    relay._record_passive_msg_id("G_FISH", "FISH-BOTH")

    async def go():
        # Reaction to primary-only event should be ignored rather than using cross-bot msg_id.
        await relay.handle_matrix_event(
            {
                "type": "m.reaction",
                "room_id": ROOM,
                "event_id": "$react_skip",
                "sender": "@bigfatfish:example.org",
                "origin_server_ts": 1000,
                "content": {
                    "m.relates_to": {
                        "rel_type": "m.annotation",
                        "event_id": "$q_only_primary",
                        "key": "🐳",
                    }
                },
            }
        )
        assert relay._queue.empty()

        # Reaction to event known on G_FISH uses FISH-BOTH.
        await relay.handle_matrix_event(
            {
                "type": "m.reaction",
                "room_id": ROOM,
                "event_id": "$react_ok",
                "sender": "@bigfatfish:example.org",
                "origin_server_ts": 1001,
                "content": {
                    "m.relates_to": {
                        "rel_type": "m.annotation",
                        "event_id": "$q_both",
                        "key": "🐳",
                    }
                },
            }
        )
        job = relay._queue.get_nowait()
        assert job["reference"] == "FISH-BOTH"
        assert await relay._send_text(job) is True

    asyncio.run(go())
    assert fish_qq.sent == [("G_FISH", "reacted with 🐳", "FISH-BOTH")]
    store.close()


def test_qq_face_only_sends_sticker_without_text(tmp_path):
    relay, store = make_relay(tmp_path, FakeQQ())
    relay._incoming = ROOM
    store.set_face(
        297,
        "mxc://example.org/face297",
        mimetype="image/gif",
        width=128,
        height=128,
        size=12345,
    )
    store.add_message("Q_PARENT", "G", ROOM, "$orig", "REF_PARENT", "matrix")

    event = {
        "id": "Q_FACE_ONLY",
        "group_openid": "G",
        "content": '<faceType=1,faceId="297",ext="eyJ0ZXh0Ijoi5ouc6LCiIn0=">',
        "author": {"member_openid": "U_HU", "username": "你家胡妹"},
        "message_scene": {"ext": ["ref_msg_idx=REF_PARENT", "msg_idx=IDX_FACE"]},
    }
    asyncio.run(relay._on_group_message(event))

    assert relay.matrix.sent == []
    assert len(relay.matrix.stickers) == 1
    room_id, ghost, payload = relay.matrix.stickers[0]
    assert room_id == ROOM
    assert ghost == "@qq_u_hu:example.org"
    assert payload == {
        "body": "[拜谢]",
        "url": "mxc://example.org/face297",
        "info": {"mimetype": "image/gif", "w": 128, "h": 128, "size": 12345},
        "m.relates_to": {"m.in_reply_to": {"event_id": "$orig"}},
    }
    assert store.event_for_qq("Q_FACE_ONLY") == "$s1"
    store.close()


def test_qq_mixed_text_and_face_sends_text_and_followup_sticker(tmp_path):
    relay, store = make_relay(tmp_path, FakeQQ())
    relay._incoming = ROOM
    store.set_face(
        297,
        "mxc://example.org/face297",
        mimetype="image/gif",
        width=128,
        height=128,
        size=12345,
    )
    store.add_message("Q_PARENT", "G", ROOM, "$orig", "REF_PARENT", "matrix")

    event = {
        "id": "Q_MIXED_FACE",
        "group_openid": "G",
        "content": '谢谢 <faceType=1,faceId="297",ext="eyJ0ZXh0Ijoi5ouc6LCiIn0=">',
        "author": {"member_openid": "U_HU", "username": "你家胡妹"},
        "message_scene": {"ext": ["ref_msg_idx=REF_PARENT"]},
    }
    asyncio.run(relay._on_group_message(event))

    assert len(relay.matrix.sent) == 1
    _, _, text_payload = relay.matrix.sent[0]
    assert text_payload["body"] == "谢谢 [拜谢]"
    assert 'src="mxc://example.org/face297"' in text_payload["formatted_body"]
    assert text_payload["m.relates_to"] == {"m.in_reply_to": {"event_id": "$orig"}}

    assert len(relay.matrix.stickers) == 1
    _, _, sticker_payload = relay.matrix.stickers[0]
    assert sticker_payload == {
        "body": "[拜谢]",
        "url": "mxc://example.org/face297",
        "info": {"mimetype": "image/gif", "w": 128, "h": 128, "size": 12345},
    }
    store.close()


def test_qq_face_only_falls_back_to_text_when_unresolved_or_sticker_fails(tmp_path):
    from qq_bridge.matrix import MatrixError

    # Case 1: mirror fails (FakeSession returns 5-byte b"image" < 100 bytes)
    (tmp_path / "unresolved").mkdir()
    relay, store = make_relay(tmp_path / "unresolved", FakeQQ())
    relay._incoming = ROOM
    event = {
        "id": "Q_UNRESOLVED",
        "group_openid": "G",
        "content": '<faceType=1,faceId="297",ext="eyJ0ZXh0Ijoi5ouc6LCiIn0=">',
        "author": {"member_openid": "U_HU", "username": "你家胡妹"},
    }
    asyncio.run(relay._on_group_message(event))
    assert relay.matrix.stickers == []
    assert len(relay.matrix.sent) == 1
    assert relay.matrix.sent[0][2]["body"] == "[拜谢]"
    store.close()

    # Case 2: send_sticker raises MatrixError -> falls back to m.text
    (tmp_path / "sticker_err").mkdir()
    relay2, store2 = make_relay(tmp_path / "sticker_err", FakeQQ())
    relay2._incoming = ROOM
    store2.set_face(297, "mxc://example.org/face297", mimetype="image/gif", width=128, height=128, size=1000)

    async def fail_sticker(room_id, user_id, content):
        raise MatrixError(500, "boom")

    relay2.matrix.send_sticker = fail_sticker
    asyncio.run(relay2._on_group_message(event))
    assert len(relay2.matrix.sent) == 1
    assert relay2.matrix.sent[0][2]["body"] == "[拜谢]"
    store2.close()

    # Case 3: partial sticker failure preserves reply metadata on surviving sticker
    # and falls back to text for the failed face.
    (tmp_path / "partial_err").mkdir()
    relay3, store3 = make_relay(tmp_path / "partial_err", FakeQQ())
    relay3._incoming = ROOM
    store3.set_face(297, "mxc://example.org/face297", mimetype="image/gif", width=128, height=128, size=1000)
    store3.set_face(14, "mxc://example.org/face14", mimetype="image/gif", width=128, height=128, size=1000)
    store3.add_message("Q_PARENT", "G", ROOM, "$orig", "REF_PARENT", "matrix")

    calls = {"n": 0}

    async def fail_first_sticker(room_id, user_id, content):
        calls["n"] += 1
        if calls["n"] == 1:
            raise MatrixError(500, "first failed")
        relay3.matrix.stickers.append((room_id, user_id, content))
        return "$s_ok"

    relay3.matrix.send_sticker = fail_first_sticker
    partial_event = {
        "id": "Q_PARTIAL",
        "group_openid": "G",
        "content": (
            '<faceType=1,faceId="297",ext="eyJ0ZXh0Ijoi5ouc6LCiIn0=">'
            '<faceType=1,faceId="14",ext="eyJ0ZXh0Ijoi5b6u56yRIn0=">'
        ),
        "author": {"member_openid": "U_HU", "username": "你家胡妹"},
        "message_scene": {"ext": ["ref_msg_idx=REF_PARENT"]},
    }
    asyncio.run(relay3._on_group_message(partial_event))
    assert len(relay3.matrix.stickers) == 1
    assert relay3.matrix.stickers[0][2]["body"] == "[微笑]"
    assert relay3.matrix.stickers[0][2]["m.relates_to"] == {"m.in_reply_to": {"event_id": "$orig"}}
    assert len(relay3.matrix.sent) == 1
    assert relay3.matrix.sent[0][2]["body"] == "[拜谢]"
    store3.close()


def test_qq_face_only_over_cap_keeps_text_and_caps_stickers(tmp_path):
    relay, store = make_relay(tmp_path, FakeQQ())
    relay._incoming = ROOM
    parts = []
    for fid in range(1, 6):
        store.set_face(fid, f"mxc://example.org/f{fid}", mimetype="image/gif", width=64, height=64, size=500)
        parts.append(f'<faceType=1,faceId="{fid}",ext="">')
    event = {
        "id": "Q_MANY_FACES",
        "group_openid": "G",
        "content": "".join(parts),
        "author": {"member_openid": "U_HU", "username": "你家胡妹"},
    }
    asyncio.run(relay._on_group_message(event))
    assert len(relay.matrix.sent) == 1
    assert len(relay.matrix.stickers) == 4
    store.close()


def test_face_asset_converts_apng_to_gif_and_keeps_static_png(tmp_path):
    import io
    from PIL import Image

    # Build a 2-frame 16x16 APNG (>100 bytes)
    f1 = Image.new("RGBA", (16, 16), (255, 0, 0, 255))
    f2 = Image.new("RGBA", (16, 16), (0, 255, 0, 255))
    apng_buf = io.BytesIO()
    f1.save(apng_buf, format="PNG", save_all=True, append_images=[f2], duration=80, loop=0)
    apng_bytes = apng_buf.getvalue()
    assert len(apng_bytes) >= 100

    # Build a static 24x24 PNG (>100 bytes)
    static_img = Image.new("RGBA", (24, 24), (10, 20, 30, 255))
    for x in range(24):
        for y in range(24):
            static_img.putpixel((x, y), ((x * 11) % 256, (y * 13) % 256, (x + y) % 256, 255))
    png_buf = io.BytesIO()
    static_img.save(png_buf, format="PNG")
    png_bytes = png_buf.getvalue()
    assert len(png_bytes) >= 100

    class FaceMirrorResp:
        def __init__(self, payload: bytes):
            self.status = 200
            self.headers = {"content-type": "image/png"}
            self._payload = payload

        async def read(self):
            return self._payload

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    class FaceMirrorSession:
        def __init__(self, payloads: dict[str, bytes]):
            self._payloads = payloads

        def get(self, url, **kwargs):
            for key, payload in self._payloads.items():
                if key in url:
                    return FaceMirrorResp(payload)
            return FakeResponse(404)

    relay, store = make_relay(tmp_path, FakeQQ())
    relay.matrix.session = FaceMirrorSession({"/297.png": apng_bytes, "/14.png": png_bytes})

    async def go():
        a_gif = await relay._face_asset(297)
        a_png = await relay._face_asset(14)
        return a_gif, a_png

    a_gif, a_png = asyncio.run(go())
    assert a_gif is not None
    assert a_gif.mimetype == "image/gif"
    assert (a_gif.width, a_gif.height) == (16, 16)
    assert a_gif.size > 0
    assert relay.matrix.uploaded[0][1] == "image/gif"
    assert relay.matrix.uploaded[0][2] == "qq-face-297.gif"
    assert relay.matrix.uploaded[0][0].startswith((b"GIF87a", b"GIF89a"))

    assert a_png is not None
    assert a_png.mimetype == "image/png"
    assert (a_png.width, a_png.height) == (24, 24)
    assert a_png.size == len(png_bytes)
    assert relay.matrix.uploaded[1][1] == "image/png"
    assert relay.matrix.uploaded[1][2] == "qq-face-14.png"
    store.close()


def test_persona_records_member_refs_and_pings_mentioned_user_when_reply_target_untracked(tmp_path):
    from dataclasses import replace
    from qq_bridge.config import PersonaConfig

    class EventLookupMatrix(FakeMatrix):
        def __init__(self):
            super().__init__()
            self.full_events = {}

        async def event(self, room_id, event_id, user_id=None):
            if event_id in self.full_events:
                return self.full_events[event_id]
            return await super().event(room_id, event_id, user_id=user_id)

    primary_qq = FakeQQ()
    fish_qq = FakeQQ()
    base_relay, store = make_relay(tmp_path, primary_qq)
    cfg = replace(
        base_relay.cfg,
        personas=(
            PersonaConfig(
                name="fish",
                matrix_users=("@bigfatfish:example.org",),
                app_id="fish-app",
                app_secret="fish-secret",
                group="G_FISH",
                strip_prefix=True,
            ),
        ),
    )
    matrix = EventLookupMatrix()
    matrix.names["@qq_q1:example.org"] = "千千结"
    matrix.full_events["$old_untracked"] = {
        "event_id": "$old_untracked",
        "sender": "@qq_q1:example.org",
        "content": {"msgtype": "m.text", "body": "话说现在上传网页没办法选择多个批量上传吗"},
    }
    relay = Relay(cfg, store, matrix, primary_qq, persona_clients={"fish": fish_qq})
    relay._rooms = {ROOM: cfg.qq.group}
    relay._labels = {ROOM: "中文"}
    relay._incoming = ROOM

    async def go():
        # Persona bot sees a recent message from 千千结 on G_FISH and records her member ref.
        await relay.on_persona_qq_event(
            "fish",
            "GROUP_MESSAGE_CREATE",
            {
                "id": "PF-Q-LATEST",
                "group_openid": "G_FISH",
                "author": {"member_openid": "FISH_OID_Q1", "username": "千千结"},
                "content": "最近一条消息",
                "message_scene": {"ext": ["msg_idx=REF_PF_Q1"]},
            },
        )
        assert store.group_member_refs("G_FISH")
        # Replying to an old pre-bot event while mentioning @千千结老师 keeps the quote line
        # AND falls back to _mention_reference so QQ notifies 千千结 via REF_PF_Q1.
        ev = text_event(sender="@bigfatfish:example.org", body="@千千结老师，现在已经上线批量上传啦～") | {
            "event_id": "$fish_reply_old",
            "content": {
                "msgtype": "m.text",
                "body": "@千千结老师，现在已经上线批量上传啦～",
                "m.relates_to": {"m.in_reply_to": {"event_id": "$old_untracked"}},
            },
        }
        await relay.handle_matrix_event(ev)
        job = relay._queue.get_nowait()
        assert job["reference"] == "REF_PF_Q1"
        assert job["text"].startswith("> 千千结: 话说现在上传网页没办法选择多个批量上传吗\n@千千结老师，")
        assert await relay._send_text(job) is True

    asyncio.run(go())
    assert fish_qq.sent == [
        ("G_FISH", "> 千千结: 话说现在上传网页没办法选择多个批量上传吗\n@千千结老师，现在已经上线批量上传啦～", "REF_PF_Q1")
    ]
    store.close()


def test_send_tweet_post_appends_translation_for_non_chinese_tweets(tmp_path, monkeypatch):
    from dataclasses import replace
    from qq_bridge.config import TranslateConfig
    from qq_bridge import twitter, translate as tl_mod

    qq = FakeQQ()
    base_relay, store = make_relay(tmp_path, qq)
    cfg = replace(
        base_relay.cfg,
        translate=TranslateConfig(
            enabled=True,
            url="http://127.0.0.1:29340/translate",
            token="tok",
            label="大肥魚譯",
            target_language="zh-Hant",
        ),
    )
    relay = Relay(cfg, store, FakeMatrix(), qq)

    seen = []

    async def fake_request(session, *, url, token, text, target_language, sender, room, timeout):
        seen.append((text, sender, room))
        return "翻刻時突然想到，AI連古文現代語譯都能做了。"

    monkeypatch.setattr(tl_mod, "request_translation", fake_request)

    link = twitter.Link(handle="chinjuh", status="2131260599825002503", start=0, end=0)
    jp_post = twitter.Post(
        link=link,
        name="chinjuh",
        handle="chinjuh",
        created=None,
        text="翻刻しながらふと思ったんだけど、AIが古文の現代語訳までするってことは",
        media=(),
        quote=None,
        poll=None,
        sensitive=False,
        replying_to="",
    )
    zh_post = twitter.Post(
        link=link,
        name="tester",
        handle="tester",
        created=None,
        text="這是一條純中文推文，不需要翻譯。",
        media=(),
        quote=None,
        poll=None,
        sensitive=False,
        replying_to="",
    )

    async def go():
        assert await relay._send_tweet_post(jp_post, "G", reply_id="R1") is True
        assert await relay._send_tweet_post(zh_post, "G", reply_id="R2") is True

    asyncio.run(go())
    assert len(seen) == 1 and seen[0][2] == "Twitter"
    jp_sent = qq.sent[0][1]
    assert "[大肥魚譯] 翻刻時突然想到，AI連古文現代語譯都能做了。" in jp_sent
    assert jp_sent.endswith(link.fixup_url)
    assert "[大肥魚譯]" not in qq.sent[1][1]
    store.close()


def test_persona_mention_falls_back_to_primary_bot_ping_when_persona_lacks_ref(tmp_path):
    from dataclasses import replace
    from qq_bridge.config import PersonaConfig

    primary_qq = FakeQQ()
    fish_qq = FakeQQ()
    base_relay, store = make_relay(tmp_path, primary_qq)
    cfg = replace(
        base_relay.cfg,
        personas=(
            PersonaConfig(
                name="fish",
                matrix_users=("@bigfatfish:example.org",),
                app_id="fish-app",
                app_secret="fish-secret",
                group="G_FISH",
                strip_prefix=True,
            ),
        ),
    )
    matrix = FakeMatrix()
    matrix.names["@bigfatfish:example.org"] = "大肥魚"
    relay = Relay(cfg, store, matrix, primary_qq, persona_clients={"fish": fish_qq})
    relay._rooms = {ROOM: cfg.qq.group}
    relay._labels = {ROOM: "中文"}
    relay._incoming = ROOM

    # Only the primary bot has baysoftware's member REFIDX (never seen by G_FISH yet).
    store.set_member(cfg.qq.group, "OID_BAY", "baysoftware", None)
    store.set_member_last_ref(cfg.qq.group, "OID_BAY", "REF_PRIMARY_BAY")

    async def go():
        ev = text_event(
            sender="@bigfatfish:example.org",
            body="@baysoftware老师，您好～新版本上线啦🐳",
        ) | {"event_id": "$fish_mention_bay"}
        await relay.handle_matrix_event(ev)
        fish_job = relay._queue.get_nowait()
        ping_job = relay._queue.get_nowait()
        assert relay._queue.empty()
        assert fish_job["persona"] == "fish"
        assert fish_job["reference"] is None
        assert ping_job["persona"] is None
        assert ping_job["group"] == cfg.qq.group
        assert ping_job["reference"] == "REF_PRIMARY_BAY"
        assert ping_job["fallback_unquoted"] is False
        assert ping_job["text"] == "↑ 大肥魚 提到了您"
        assert await relay._send_text(fish_job) is True
        assert await relay._send_text(ping_job) is True

    asyncio.run(go())
    assert fish_qq.sent == [("G_FISH", "@baysoftware老师，您好～新版本上线啦🐳", None)]
    assert primary_qq.sent == [(cfg.qq.group, "↑ 大肥魚 提到了您", "REF_PRIMARY_BAY")]
    store.close()


def test_persona_skips_github_issue_and_pr_og_but_keeps_user_and_non_issue_og(tmp_path):
    from dataclasses import replace
    from qq_bridge.config import PersonaConfig

    primary_qq = FakeQQ()
    fish_qq = FakeQQ()
    base_relay, store = make_relay(tmp_path, primary_qq)
    cfg = replace(
        base_relay.cfg,
        og=replace(base_relay.cfg.og, enabled=True),
        personas=(
            PersonaConfig(
                name="fish",
                matrix_users=("@bigfatfish:example.org",),
                app_id="fish-app",
                app_secret="fish-secret",
                group="G_FISH",
                strip_prefix=True,
            ),
        ),
    )
    relay = Relay(cfg, store, FakeMatrix(), primary_qq, persona_clients={"fish": fish_qq})
    relay._rooms = {ROOM: cfg.qq.group}
    relay._labels = {ROOM: "中文"}
    relay._incoming = ROOM

    queued_og: list[str] = []
    relay._queue_og = lambda job: queued_og.append(job["url"])

    async def go():
        # Persona GitHub issue & PR links are skipped
        await relay.handle_matrix_event(
            text_event(
                sender="@bigfatfish:example.org",
                body="#2168: https://github.com/mkpoli/glyph-atlas/issues/2168",
            )
            | {"event_id": "$fish_gh_issue"}
        )
        await relay.handle_matrix_event(
            text_event(
                sender="@bigfatfish:example.org",
                body="PR: https://github.com/mkpoli/matrix-relay-hub/pull/74",
            )
            | {"event_id": "$fish_gh_pr"}
        )
        # Persona non-issue/PR GitHub release link still expands
        await relay.handle_matrix_event(
            text_event(
                sender="@bigfatfish:example.org",
                body="Release: https://github.com/mkpoli/han2ids/releases/tag/v0.13.0-zitools",
            )
            | {"event_id": "$fish_gh_release"}
        )
        # Human user GitHub issue link still expands
        await relay.handle_matrix_event(
            text_event(
                sender="@alice:example.org",
                body="see https://github.com/mkpoli/glyph-atlas/issues/2168",
            )
            | {"event_id": "$user_gh_issue"}
        )

    asyncio.run(go())
    assert queued_og == [
        "https://github.com/mkpoli/han2ids/releases/tag/v0.13.0-zitools",
        "https://github.com/mkpoli/glyph-atlas/issues/2168",
    ]
    store.close()


def test_persona_direct_replies_to_bridged_matrix_msg_and_never_pings_primary_bot(tmp_path):
    from dataclasses import replace
    from qq_bridge.config import PersonaConfig

    primary_qq = FakeQQ()
    fish_qq = FakeQQ()
    base_relay, store = make_relay(tmp_path, primary_qq)
    cfg = replace(
        base_relay.cfg,
        personas=(
            PersonaConfig(
                name="fish",
                matrix_users=("@bigfatfish:example.org",),
                app_id="fish-app",
                app_secret="fish-secret",
                group="G_FISH",
                strip_prefix=True,
            ),
        ),
    )
    matrix = FakeMatrix()
    matrix.names["@telegram_1:example.org"] = "NGWU YOH"
    matrix.names["@bigfatfish:example.org"] = "大肥魚"
    relay = Relay(cfg, store, matrix, primary_qq, persona_clients={"fish": fish_qq})
    relay._rooms = {ROOM: cfg.qq.group}
    relay._labels = {ROOM: "中文"}
    relay._incoming = ROOM

    async def go():
        # 1. Telegram user sends "合併" -> primary bot bridges it to QQ.
        tg_ev = text_event(sender="@telegram_1:example.org", body="合併") | {
            "event_id": "$tg_merge"
        }
        await relay.handle_matrix_event(tg_ev)
        await relay._send_text(relay._queue.get_nowait())
        sent_text = primary_qq.sent[0][1]

        # 2. Persona bot receives QQ echo of primary bot's message with its own REFIDX.
        await relay.on_persona_qq_event(
            "fish",
            "GROUP_MESSAGE_CREATE",
            {
                "id": "PF-ECHO-1",
                "group_openid": "G_FISH",
                "author": {"member_openid": "BOT_OID", "username": "Glyph Atlas Matrix"},
                "content": sent_text,
                "message_scene": {"ext": ["msg_idx=REF_FISH_TG_MERGE"]},
            },
        )

        # 3. Persona replies to $tg_merge -> quotes REF_FISH_TG_MERGE directly, NO primary-bot ping!
        fish_ev = text_event(sender="@bigfatfish:example.org", body="合併好了老師～") | {
            "event_id": "$fish_reply_tg",
            "content": {
                "msgtype": "m.text",
                "body": "合併好了老師～",
                "m.relates_to": {"m.in_reply_to": {"event_id": "$tg_merge"}},
            },
        }
        await relay.handle_matrix_event(fish_ev)
        job = relay._queue.get_nowait()
        assert relay._queue.empty()
        assert job["persona"] == "fish"
        assert job["reference"] == "REF_FISH_TG_MERGE"
        assert await relay._send_text(job) is True

        # 4. Even for an older bridged Matrix->QQ message with no persona REFIDX,
        #    primary bot MUST NOT send "↑ 大肥魚 回覆了您" quoting itself.
        store.add_message(
            "QQ-OLD-MATRIX", cfg.qq.group, ROOM, "$old_tg", "REF_PRIMARY_OLD_TG", "matrix"
        )
        fish_old = text_event(sender="@bigfatfish:example.org", body="收到～") | {
            "event_id": "$fish_reply_old_tg",
            "content": {
                "msgtype": "m.text",
                "body": "收到～",
                "m.relates_to": {"m.in_reply_to": {"event_id": "$old_tg"}},
            },
        }
        await relay.handle_matrix_event(fish_old)
        old_job = relay._queue.get_nowait()
        assert relay._queue.empty()  # no bogus primary-bot self-quote ping
        assert old_job["persona"] == "fish"

    asyncio.run(go())
    assert fish_qq.sent == [("G_FISH", "合併好了老師～", "REF_FISH_TG_MERGE")]
    assert len(primary_qq.sent) == 1
    store.close()


def test_qq_multi_persona_at_correlation_collects_all_personas_in_window(tmp_path):
    from dataclasses import replace
    from qq_bridge.config import PersonaConfig

    primary_qq = FakeQQ()
    fish_qq = FakeQQ()
    crab_qq = FakeQQ()
    base_relay, store = make_relay(tmp_path, primary_qq)
    cfg = replace(
        base_relay.cfg,
        personas=(
            PersonaConfig(
                name="fish",
                matrix_users=("@bigfatfish:example.org",),
                app_id="fish-app",
                app_secret="fish-secret",
                group="G_FISH",
                strip_prefix=True,
            ),
            PersonaConfig(
                name="crab",
                matrix_users=("@crabbot:example.org",),
                app_id="crab-app",
                app_secret="crab-secret",
                group="G_CRAB",
                strip_prefix=True,
            ),
        ),
    )
    matrix = FakeMatrix()
    relay = Relay(
        cfg,
        store,
        matrix,
        primary_qq,
        persona_clients={"fish": fish_qq, "crab": crab_qq},
    )
    relay._rooms = {ROOM: cfg.qq.group}
    relay._labels = {ROOM: "中文"}
    relay._incoming = ROOM

    async def go():
        async def send_delayed_persona_events():
            await asyncio.sleep(0.03)
            await relay.on_persona_qq_event(
                "fish",
                "GROUP_AT_MESSAGE_CREATE",
                {"group_openid": "G_FISH", "content": "  兩位好"},
            )
            await asyncio.sleep(0.08)
            await relay.on_persona_qq_event(
                "crab",
                "GROUP_AT_MESSAGE_CREATE",
                {"group_openid": "G_CRAB", "content": "  兩位好"},
            )

        await asyncio.gather(
            relay.on_qq_event(
                "GROUP_MESSAGE_CREATE",
                {
                    "id": "MULTI-AT-1",
                    "group_openid": cfg.qq.group,
                    "author": {"member_openid": "U1", "username": "Alice"},
                    "content": "  兩位好",
                },
            ),
            send_delayed_persona_events(),
        )

    asyncio.run(go())
    assert len(matrix.sent) == 1
    assert set(matrix.sent[0][2]["m.mentions"]["user_ids"]) == {
        "@bigfatfish:example.org",
        "@crabbot:example.org",
    }
    store.close()


def test_qq_multipart_message_preserves_persona_mention_across_chunk_boundary(tmp_path):
    from dataclasses import replace
    from qq_bridge.config import PersonaConfig

    primary_qq = FakeQQ()
    fish_qq = FakeQQ()
    fish_qq.bot_username = "大肥魚"
    base_relay, store = make_relay(tmp_path, primary_qq)
    cfg = replace(
        base_relay.cfg,
        personas=(
            PersonaConfig(
                name="fish",
                matrix_users=("@bigfatfish:example.org",),
                app_id="fish-app",
                app_secret="fish-secret",
                group="G_FISH",
                strip_prefix=True,
            ),
        ),
    )
    matrix = FakeMatrix()
    relay = Relay(cfg, store, matrix, primary_qq, persona_clients={"fish": fish_qq})
    relay._rooms = {ROOM: cfg.qq.group}
    relay._labels = {ROOM: "中文"}
    relay._incoming = ROOM

    content = "中" * 1997 + "@大肥魚" + "中" * 10
    asyncio.run(
        relay.on_qq_event(
            "GROUP_MESSAGE_CREATE",
            {
                "id": "SPLIT-MENTION-1",
                "group_openid": cfg.qq.group,
                "author": {"member_openid": "U1", "username": "Alice"},
                "content": content,
            },
        )
    )
    assert len(matrix.sent) == 2
    delivered = {
        mxid
        for _, _, payload in matrix.sent
        for mxid in payload.get("m.mentions", {}).get("user_ids", [])
    }
    assert "@bigfatfish:example.org" in delivered
    store.close()


def test_bracketed_qq_face_only_sends_media_via_face_cache(tmp_path):
    qq = FakeQQ()
    uploaded = []

    async def capture_upload(group, data, filename, file_type):
        uploaded.append((filename, file_type))
        return "FILEINFO"

    qq.upload_group_media = capture_upload
    relay, store = make_relay(tmp_path, qq)
    store.set_face(
        178,
        "mxc://example.org/face178",
        mimetype="image/gif",
        width=128,
        height=128,
        size=1000,
    )
    gif_bytes = b"GIF89a" + b"\x00" * 32
    relay.matrix.download = lambda url, max_bytes=None: _async(gif_bytes)
    ev = text_event(body="[斜眼笑]", sender="@discord_42:example.org")
    seq = store.accept_transaction("t-face-only", [ev])[0]
    relay.incoming.put_nowait((seq, ev))
    asyncio.run(_run_media_loops(relay, lambda: not _pending(store)))
    assert qq.order == [
        ("text", "[D] Alice:", None),
        ("media", "FILEINFO", None, None),
    ]
    assert uploaded == [("qq-face-178.gif", 1)]
    store.close()


def test_bracketed_qq_face_mixed_with_text_sends_text_then_face_media(tmp_path):
    qq = FakeQQ()
    uploaded = []

    async def capture_upload(group, data, filename, file_type):
        uploaded.append((filename, file_type))
        return "FILEINFO"

    qq.upload_group_media = capture_upload
    relay, store = make_relay(tmp_path, qq)
    store.set_face(
        178,
        "mxc://example.org/face178",
        mimetype="image/gif",
        width=128,
        height=128,
        size=1000,
    )
    gif_bytes = b"GIF89a" + b"\x00" * 32
    relay.matrix.download = lambda url, max_bytes=None: _async(gif_bytes)
    ev = text_event(body="哈哈哈 [斜眼笑]", sender="@discord_42:example.org")
    seq = store.accept_transaction("t-face-mixed", [ev])[0]
    relay.incoming.put_nowait((seq, ev))
    asyncio.run(_run_media_loops(relay, lambda: not _pending(store)))
    assert qq.order == [
        ("text", "[D] Alice: 哈哈哈 [斜眼笑]", None),
        ("media", "FILEINFO", None, None),
    ]
    assert uploaded == [("qq-face-178.gif", 1)]
    store.close()


def test_bracketed_qq_face_falls_back_to_text_when_mirror_unavailable(tmp_path):
    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    ev = text_event(body="[斜眼笑]", sender="@discord_42:example.org")
    seq = store.accept_transaction("t-face-miss", [ev])[0]
    relay.incoming.put_nowait((seq, ev))
    asyncio.run(_run_media_loops(relay, lambda: not _pending(store)))
    assert qq.order == [("text", "[D] Alice: [斜眼笑]", None)]
    assert qq.media == []
    store.close()


def test_unknown_bracketed_text_is_not_mangled(tmp_path):
    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    ev1 = {**text_event(body="[图片]", sender="@discord_42:example.org"), "event_id": "$u1"}
    ev2 = {
        **text_event(body="[1] 普通文本", sender="@discord_42:example.org"),
        "event_id": "$u2",
    }
    seqs = store.accept_transaction("t-unknown-brackets", [ev1, ev2])
    for seq, ev in zip(seqs, [ev1, ev2]):
        relay.incoming.put_nowait((seq, ev))
    asyncio.run(_run_media_loops(relay, lambda: not _pending(store)))
    assert qq.order == [
        ("text", "[D] Alice: [图片]", None),
        ("text", "[D] Alice: [1] 普通文本", None),
    ]
    assert qq.media == []
    store.close()


def test_bracketed_qq_face_only_over_cap_keeps_text_and_caps_media(tmp_path):
    qq = FakeQQ()
    uploaded = []

    async def capture_upload(group, data, filename, file_type):
        uploaded.append((filename, file_type))
        return f"FILE-{len(uploaded)}"

    qq.upload_group_media = capture_upload
    relay, store = make_relay(tmp_path, qq)
    for fid in (178, 14, 9, 20, 357):
        store.set_face(
            fid,
            f"mxc://example.org/face{fid}",
            mimetype="image/gif",
            width=128,
            height=128,
            size=1000,
        )
    gif_bytes = b"GIF89a" + b"\x00" * 32
    relay.matrix.download = lambda url, max_bytes=None: _async(gif_bytes)
    ev = text_event(
        body="[斜眼笑][微笑][大哭][偷笑][裂开]",
        sender="@discord_42:example.org",
    )
    seq = store.accept_transaction("t-face-cap", [ev])[0]
    relay.incoming.put_nowait((seq, ev))
    asyncio.run(_run_media_loops(relay, lambda: not _pending(store)))
    assert qq.order[0] == ("text", "[D] Alice: [斜眼笑][微笑][大哭][偷笑][裂开]", None)
    assert len(uploaded) == 4
    assert [name for name, _ in uploaded] == [
        "qq-face-178.gif",
        "qq-face-14.gif",
        "qq-face-9.gif",
        "qq-face-20.gif",
    ]
    store.close()


def test_bracketed_qq_face_combined_with_matrix_custom_emoji(tmp_path):
    qq = FakeQQ()
    uploaded = []

    async def capture_upload(group, data, filename, file_type):
        uploaded.append((filename, file_type))
        return f"FILE-{len(uploaded)}"

    qq.upload_group_media = capture_upload
    relay, store = make_relay(tmp_path, qq)
    store.set_face(
        178,
        "mxc://example.org/face178",
        mimetype="image/gif",
        width=128,
        height=128,
        size=1000,
    )
    gif_bytes = b"GIF89a" + b"\x00" * 32
    relay.matrix.download = lambda url, max_bytes=None: _async(gif_bytes)
    ev = text_event(
        body=":spin: [斜眼笑]",
        sender="@discord_42:example.org",
        format="org.matrix.custom.html",
        formatted_body=(
            '<img data-mx-emoticon data-mau-animated-emoji '
            'src="mxc://example.org/spin" alt=":spin:" height="32"/> [斜眼笑]'
        ),
    )
    seq = store.accept_transaction("t-face-combo", [ev])[0]
    relay.incoming.put_nowait((seq, ev))
    asyncio.run(_run_media_loops(relay, lambda: not _pending(store)))
    assert qq.order == [
        ("text", "[D] Alice:", None),
        ("media", "FILE-1", None, None),
        ("media", "FILE-2", None, None),
    ]
    assert [name for name, _ in uploaded] == ["spin.gif", "qq-face-178.gif"]
    store.close()


def test_bracketed_qq_face_in_reply_fallback_is_ignored(tmp_path):
    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    store.set_face(
        178,
        "mxc://example.org/face178",
        mimetype="image/gif",
        width=128,
        height=128,
        size=1000,
    )
    ev = text_event(
        body="> <@bob:example.org> [斜眼笑]\n\n好的",
        sender="@discord_42:example.org",
    )
    seq = store.accept_transaction("t-face-reply-fallback", [ev])[0]
    relay.incoming.put_nowait((seq, ev))
    asyncio.run(_run_media_loops(relay, lambda: not _pending(store)))
    assert qq.order == [("text", "[D] Alice: 好的", None)]
    assert qq.media == []
    store.close()


def test_bracketed_qq_face_only_done_event_not_replayed_on_restart(tmp_path):
    from dataclasses import replace
    from qq_bridge.config import PersonaConfig

    qq = FakeQQ()
    persona_qq = FakeQQ()
    base_relay, store = make_relay(tmp_path, qq)
    cfg = replace(
        base_relay.cfg,
        personas=(
            PersonaConfig(
                name="fish",
                matrix_users=("@fish:example.org",),
                app_id="fish-app",
                app_secret="fish-secret",
                group="G_FISH",
                strip_prefix=True,
            ),
        ),
    )
    relay = Relay(cfg, store, FakeMatrix(), qq, persona_clients={"fish": persona_qq})
    relay._rooms = {ROOM: cfg.qq.group}
    relay._labels = {ROOM: "in"}
    relay._incoming = ROOM
    store.note_media_progress("$done-face", media_sent=1, done=True)
    ev = {
        **text_event(body="[斜眼笑]", sender="@fish:example.org"),
        "event_id": "$done-face",
    }
    asyncio.run(relay.handle_matrix_event(ev))
    assert relay._queue.empty()
    assert persona_qq.order == []
    assert qq.order == []
    store.close()


def test_bracketed_qq_face_not_invented_across_custom_emoji_boundary(tmp_path):
    qq = FakeQQ()
    uploaded = []

    async def capture_upload(group, data, filename, file_type):
        uploaded.append((filename, file_type))
        return "FILE-1"

    qq.upload_group_media = capture_upload
    relay, store = make_relay(tmp_path, qq)
    store.set_face(
        14,
        "mxc://example.org/face14",
        mimetype="image/gif",
        width=128,
        height=128,
        size=1000,
    )
    png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
    relay.matrix.download = lambda url, max_bytes=None: _async(png_bytes)
    ev = text_event(
        body="[微:spin:笑]",
        sender="@discord_42:example.org",
        format="org.matrix.custom.html",
        formatted_body=(
            '[微<img data-mx-emoticon src="mxc://example.org/spin" alt=":spin:"/>笑]'
        ),
    )
    seq = store.accept_transaction("t-split-token", [ev])[0]
    relay.incoming.put_nowait((seq, ev))
    asyncio.run(_run_media_loops(relay, lambda: not _pending(store)))
    assert qq.order == [
        ("text", "[D] Alice: [微:spin:笑]", None),
        ("media", "FILE-1", None, None),
    ]
    assert uploaded == [("spin.png", 1)]
    store.close()


def test_bracketed_qq_face_in_html_code_stays_text(tmp_path):
    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    store.set_face(
        14,
        "mxc://example.org/face14",
        mimetype="image/gif",
        width=128,
        height=128,
        size=1000,
    )
    ev = text_event(
        body="[微笑]",
        sender="@discord_42:example.org",
        format="org.matrix.custom.html",
        formatted_body="<code>[微笑]</code>",
    )
    seq = store.accept_transaction("t-html-code", [ev])[0]
    relay.incoming.put_nowait((seq, ev))
    asyncio.run(_run_media_loops(relay, lambda: not _pending(store)))
    assert qq.order == [("text", "[D] Alice: [微笑]", None)]
    assert qq.media == []
    store.close()


def test_bracketed_qq_face_dedupes_before_cap_with_custom_emojis(tmp_path):
    qq = FakeQQ()
    uploaded = []

    async def capture_upload(group, data, filename, file_type):
        uploaded.append((filename, file_type))
        return f"FILE-{len(uploaded)}"

    qq.upload_group_media = capture_upload
    relay, store = make_relay(tmp_path, qq)
    for fid in (14, 9):
        store.set_face(
            fid,
            f"mxc://example.org/face{fid}",
            mimetype="image/gif",
            width=128,
            height=128,
            size=1000,
        )
    gif_bytes = b"GIF89a" + b"\x00" * 32
    relay.matrix.download = lambda url, max_bytes=None: _async(gif_bytes)
    imgs = "".join(
        f'<img data-mx-emoticon data-mau-animated-emoji src="mxc://example.org/{name}" alt=":{name}:"/>'
        for name in ("face14", "e2", "e3")
    )
    ev = text_event(
        body=":face14: :e2: :e3: [微笑][大哭]",
        sender="@discord_42:example.org",
        format="org.matrix.custom.html",
        formatted_body=imgs + " [微笑][大哭]",
    )
    seq = store.accept_transaction("t-dedupe-cap", [ev])[0]
    relay.incoming.put_nowait((seq, ev))
    asyncio.run(_run_media_loops(relay, lambda: not _pending(store)))
    assert qq.order == [
        ("text", "[D] Alice:", None),
        ("media", "FILE-1", None, None),
        ("media", "FILE-2", None, None),
        ("media", "FILE-3", None, None),
        ("media", "FILE-4", None, None),
    ]
    assert [name for name, _ in uploaded] == [
        "face14.gif",
        "e2.gif",
        "e3.gif",
        "qq-face-9.gif",
    ]
    store.close()


def test_bracketed_qq_face_upload_transport_error_preserves_text(tmp_path):
    import aiohttp

    for exc in (aiohttp.ClientConnectionError("reset"), TimeoutError("upload timed out")):
        qq = FakeQQ()
        relay, store = make_relay(tmp_path / type(exc).__name__, qq)
        png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 120

        class _FakeResp:
            status = 200
            headers = {"content-type": "image/png"}

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def read(self):
                return png_bytes

        class _FakeSession:
            def get(self, url, timeout=None):
                return _FakeResp()

        async def fail_upload(data, mimetype, filename, user_id):
            raise exc

        relay.matrix.session = _FakeSession()
        relay.matrix.upload = fail_upload

        ev = text_event(body="hello [微笑]", sender="@discord_42:example.org")
        seq = store.accept_transaction(f"t-upload-{type(exc).__name__}", [ev])[0]
        relay.incoming.put_nowait((seq, ev))
        asyncio.run(_run_media_loops(relay, lambda: not _pending(store)))
        assert qq.order == [("text", "[D] Alice: hello [微笑]", None)]
        assert qq.media == []
        store.close()


def test_bracketed_qq_face_retry_tracks_delivered_mxc_without_duplicates(tmp_path):
    from qq_bridge.qq import QQError
    from qq_bridge.store import FaceAsset

    qq = FakeQQ()
    uploaded = []
    fail_once = {"laugh": True}

    async def scripted_upload(group, data, filename, file_type):
        if filename == "qq-face-20.gif" and fail_once["laugh"]:
            fail_once["laugh"] = False
            raise QQError(500, 50000, "temporary error", "trace-1")
        uploaded.append(filename)
        return f"FILE-{filename}"

    qq.upload_group_media = scripted_upload
    relay, store = make_relay(tmp_path, qq)
    assets = {
        14: FaceAsset("mxc://example.org/face14", "image/gif", 128, 128, 1000),
        9: FaceAsset("mxc://example.org/face9", "image/gif", 128, 128, 1000),
        20: FaceAsset("mxc://example.org/face20", "image/gif", 128, 128, 1000),
    }
    smile_available = {"ready": False}

    async def scripted_face_asset(face_id: int):
        if face_id == 14 and not smile_available["ready"]:
            return None
        return assets.get(face_id)

    relay._face_asset = scripted_face_asset
    gif_bytes = b"GIF89a" + b"\x00" * 32
    relay.matrix.download = lambda url, max_bytes=None: _async(gif_bytes)

    ev = {
        **text_event(body="hi [微笑][大哭][偷笑]", sender="@discord_42:example.org"),
        "event_id": "$retry-faces",
    }
    seq = store.accept_transaction("t-retry-faces", [ev])[0]
    relay.incoming.put_nowait((seq, ev))
    # Attempt 1: smile misses, text + cry send, laugh fails transiently and keeps pending.
    asyncio.run(_run_media_loops(relay, lambda: len(uploaded) == 1 and not fail_once["laugh"]))
    assert uploaded == ["qq-face-9.gif"]
    progress = store.media_progress("$retry-faces")
    assert progress is not None
    assert not progress["done"]

    # Attempt 2: smile now resolves; retry must send only smile and laugh, never cry again.
    smile_available["ready"] = True
    relay._claimed.discard(seq)
    relay._outstanding.pop(seq, None)
    relay._keep.discard(seq)
    relay.incoming.put_nowait((seq, ev))
    asyncio.run(_run_media_loops(relay, lambda: not _pending(store)))
    assert uploaded == ["qq-face-9.gif", "qq-face-14.gif", "qq-face-20.gif"]
    text_items = [item for item in qq.order if item[0] == "text"]
    assert text_items == [("text", "[D] Alice: hi [微笑][大哭][偷笑]", None)]
    assert store.media_progress("$retry-faces")["done"] == 1
    store.close()


def test_persona_echo_indexes_msg_idx_for_qq_type_103_replies(tmp_path) -> None:
    import time

    qq = FakeQQ()
    persona_qq = FakeQQ()
    persona_qq.bot_username = "大肥魚"
    relay, store = make_relay(tmp_path, qq)
    relay._incoming = ROOM
    relay._persona_clients = {"fish": persona_qq}
    relay._recent_persona_sent.append(("日语的「弊」本身就有谦称用法", ROOM, "$fish-msg-1", time.monotonic()))

    async def go() -> None:
        # 1. QQ echoes the persona bot's message to the primary bot with msg_idx=REFIDX_FISH_1
        await relay.on_qq_event(
            "GROUP_MESSAGE_CREATE",
            {
                "id": "QQ-ECHO-1",
                "group_openid": "G",
                "author": {"member_openid": "PERSONA-FISH", "username": "大肥魚"},
                "content": "日语的「弊」本身就有谦称用法",
                "message_scene": {"ext": ["msg_idx=REFIDX_FISH_1"]},
            },
        )
        # Echo is not re-posted to Matrix, but its msg_idx is now indexed against $fish-msg-1
        assert relay.matrix.sent == []
        assert store.ref_target("G", "REFIDX_FISH_1") == (ROOM, "$fish-msg-1")

        # 2. A QQ user quotes that persona message (type 103 with ref_msg_idx=REFIDX_FISH_1)
        await relay.on_qq_event(
            "GROUP_MESSAGE_CREATE",
            {
                "id": "QQ-REPLY-1",
                "group_openid": "G",
                "message_type": 103,
                "author": {"member_openid": "U-HUMEI", "username": "你家胡妹"},
                "content": "這羅怎麼這麼瘦啊",
                "message_scene": {"ext": ["msg_idx=REFIDX_REPLY_1", "ref_msg_idx=REFIDX_FISH_1"]},
            },
        )

    asyncio.run(go())
    assert len(relay.matrix.sent) == 1
    assert relay.matrix.sent[0][2]["m.relates_to"] == {"m.in_reply_to": {"event_id": "$fish-msg-1"}}
    store.close()


def test_persona_echo_arriving_before_http_send_completes_and_mutated_text(tmp_path) -> None:
    qq = FakeQQ()
    persona_qq = FakeQQ()
    persona_qq.bot_username = "大肥魚"
    relay, store = make_relay(tmp_path, qq)
    relay._incoming = ROOM
    relay._persona_clients = {"fish": persona_qq}

    async def go() -> None:
        # Case 1: WS echo arrives BEFORE _record_persona_sent (HTTP response finishes later),
        # and QQ slightly mutated the emoji/URL spacing.
        await relay.on_qq_event(
            "GROUP_MESSAGE_CREATE",
            {
                "id": "QQ-ECHO-EARLY",
                "group_openid": "G",
                "author": {"member_openid": "PERSONA-FISH", "username": "大肥魚"},
                "content": "本鲸认罪，大不敬 刚才掉线没接上——关于标义项这事儿",
                "message_scene": {"ext": ["msg_idx=REFIDX_EARLY_1"]},
            },
        )
        assert store.ref_target("G", "REFIDX_EARLY_1") is None
        relay._record_persona_sent(
            "本鲸认罪，大不敬 🐳 刚才掉线没接上——关于标义项这事儿 https://rare.glyphatlas.org",
            ROOM,
            "$fish-early-1",
        )
        assert store.ref_target("G", "REFIDX_EARLY_1") == (ROOM, "$fish-early-1")

        # Case 2: Subsequent type=103 QQ reply resolves to $fish-early-1
        await relay.on_qq_event(
            "GROUP_MESSAGE_CREATE",
            {
                "id": "QQ-REPLY-EARLY",
                "group_openid": "G",
                "message_type": 103,
                "author": {"member_openid": "U-SYZYGY", "username": "クリス"},
                "content": "[笑哭]",
                "message_scene": {"ext": ["msg_idx=REFIDX_REPLY_EARLY", "ref_msg_idx=REFIDX_EARLY_1"]},
            },
        )

    asyncio.run(go())
    assert len(relay.matrix.sent) == 1
    assert relay.matrix.sent[0][2]["m.relates_to"] == {"m.in_reply_to": {"event_id": "$fish-early-1"}}
    store.close()


def test_persona_echo_matches_when_qq_omits_echo_content(tmp_path) -> None:
    qq = FakeQQ()
    persona_qq = FakeQQ()
    persona_qq.bot_username = "大肥魚"
    relay, store = make_relay(tmp_path, qq)
    relay._incoming = ROOM
    relay._persona_clients = {"fish": persona_qq}

    async def go() -> None:
        # Case 1: Persona sends text, QQ echoes with empty content ("") and msg_idx.
        relay._record_persona_sent("Syzygy老师，博文里只提到这几处", ROOM, "$fish-text-1")
        await relay.on_qq_event(
            "GROUP_MESSAGE_CREATE",
            {
                "id": "QQ-ECHO-EMPTY-1",
                "group_openid": "G",
                "author": {"member_openid": "PERSONA-FISH", "username": "大肥魚"},
                "content": "",
                "message_scene": {"ext": ["msg_idx=REFIDX_EMPTY_1"]},
            },
        )
        assert store.ref_target("G", "REFIDX_EMPTY_1") == (ROOM, "$fish-text-1")

        # Case 2: Empty-content WS echo arrives BEFORE _record_persona_sent.
        await relay.on_qq_event(
            "GROUP_MESSAGE_CREATE",
            {
                "id": "QQ-ECHO-EMPTY-2",
                "group_openid": "G",
                "author": {"member_openid": "PERSONA-FISH", "username": "大肥魚"},
                "content": "",
                "message_scene": {"ext": ["msg_idx=REFIDX_EMPTY_2"]},
            },
        )
        assert store.ref_target("G", "REFIDX_EMPTY_2") is None
        relay._record_persona_sent("第二条回复正文", ROOM, "$fish-text-2")
        assert store.ref_target("G", "REFIDX_EMPTY_2") == (ROOM, "$fish-text-2")

        # Case 3: Subsequent QQ type=103 reply resolves m.in_reply_to to $fish-text-1.
        await relay.on_qq_event(
            "GROUP_MESSAGE_CREATE",
            {
                "id": "QQ-REPLY-EMPTY-1",
                "group_openid": "G",
                "message_type": 103,
                "author": {"member_openid": "U-SYZYGY", "username": "クリス"},
                "content": "東大东洋文化研究所藏内府本哪里能获得",
                "message_scene": {"ext": ["msg_idx=REFIDX_REPLY_E1", "ref_msg_idx=REFIDX_EMPTY_1"]},
            },
        )

    asyncio.run(go())
    assert len(relay.matrix.sent) == 1
    assert relay.matrix.sent[0][2]["m.relates_to"] == {"m.in_reply_to": {"event_id": "$fish-text-1"}}
    store.close()


def persona_echo(qq_id: str, ref: str, content: str, **author) -> dict:
    return {
        "id": qq_id,
        "group_openid": "G",
        "author": {"username": "大肥魚", **author},
        "content": content,
        "message_scene": {"ext": [f"msg_idx={ref}"]},
    }


def persona_relay(tmp_path):
    persona_qq = FakeQQ()
    persona_qq.bot_username = "大肥魚"
    relay, store = make_relay(tmp_path, FakeQQ())
    relay._incoming = ROOM
    relay._persona_clients = {"fish": persona_qq}
    return relay, store


@pytest.mark.parametrize(
    "author", [{"member_openid": "FISH", "bot": True}, {"bot": True}, {}]
)
def test_persona_echo_is_indexed_before_bot_messages_are_dropped(tmp_path, author) -> None:
    relay, store = persona_relay(tmp_path)
    relay._record_persona_sent("博文里只提到这几处", ROOM, "$fish")
    asyncio.run(
        relay.on_qq_event(
            "GROUP_MESSAGE_CREATE", persona_echo("Q1", "REF1", "博文里只提到这几处", **author)
        )
    )
    assert store.ref_target("G", "REF1") == (ROOM, "$fish")
    assert "" not in relay._persona_member_openids
    assert relay.matrix.sent == []
    store.close()


def test_messages_from_other_bots_stay_dropped(tmp_path) -> None:
    relay, store = persona_relay(tmp_path)
    event = persona_echo("Q1", "REF1", "hi", member_openid="OTHER", bot=True)
    event["author"]["username"] = "Other bot"
    asyncio.run(relay.on_qq_event("GROUP_MESSAGE_CREATE", event))
    assert relay.matrix.sent == []
    assert relay._recent_persona_echoes == []
    store.close()


def test_redelivered_persona_echo_keeps_its_first_target(tmp_path) -> None:
    relay, store = persona_relay(tmp_path)
    relay._record_persona_sent("first", ROOM, "$first")
    relay._record_persona_sent("second", ROOM, "$second")
    for _ in range(2):
        relay._record_persona_echo("", "G", "Q1", "REF1")
    assert store.ref_target("G", "REF1") == (ROOM, "$first")
    relay._record_persona_echo("", "G", "Q2", "REF2")
    assert store.ref_target("G", "REF2") == (ROOM, "$second")
    for _ in range(2):
        relay._record_persona_echo("", "G", "Q3", "REF3")
    assert len(relay._recent_persona_echoes) == 1
    store.close()


def test_empty_persona_echo_prefers_the_media_send(tmp_path) -> None:
    relay, store = persona_relay(tmp_path)
    relay._record_persona_sent("caption", ROOM, "$text")
    relay._record_persona_sent("", ROOM, "$media")
    relay._record_persona_echo("", "G", "Q1", "REF1")
    assert store.ref_target("G", "REF1") == (ROOM, "$media")
    store.close()


def test_ghost_join_403_falls_back_to_bot_mxid_with_sender_prefix(tmp_path) -> None:
    from qq_bridge.matrix import MatrixError

    relay, store = make_relay(tmp_path, FakeQQ())
    relay._incoming = ROOM
    orig_join = relay.matrix.join

    async def broken_ghost_join(room_id: str, user_id: str) -> None:
        if user_id.startswith("@qq_a503"):
            raise MatrixError(
                403,
                '{"errcode":"M_FORBIDDEN","error":"You are not invited to this room."}',
            )
        await orig_join(room_id, user_id)

    relay.matrix.join = broken_ghost_join

    async def go() -> None:
        await relay.on_qq_event(
            "GROUP_MESSAGE_CREATE",
            {
                "id": "QQ-403-1",
                "group_openid": "G",
                "author": {"member_openid": "A503", "username": "Roysama"},
                "content": "请问这个字怎么写",
            },
        )

    asyncio.run(go())
    assert len(relay.matrix.sent) == 1
    room_id, sender, payload = relay.matrix.sent[0]
    assert room_id == ROOM
    assert sender == relay.bot_mxid
    assert payload["body"] == "Roysama: 请问这个字怎么写"

    # Face-only fallback preserves the face label when sticker send fails.
    async def failed_sticker(room_id: str, user_id: str, content: dict) -> str:
        raise MatrixError(500, "failed sticker")

    relay.matrix.sent.clear()
    relay.matrix.send_sticker = failed_sticker
    store.set_face(297, "mxc://example.org/face297", mimetype="image/gif", width=128, height=128, size=1000)
    asyncio.run(
        relay.on_qq_event(
            "GROUP_MESSAGE_CREATE",
            {
                "id": "QQ-403-FACE",
                "group_openid": "G",
                "author": {"member_openid": "A503", "username": "Roysama"},
                "content": '<faceType=1,faceId="297",ext="eyJ0ZXh0Ijoi5ouc6LCiIn0=">',
            },
        )
    )
    assert len(relay.matrix.sent) == 1
    assert relay.matrix.sent[0][1] == relay.bot_mxid
    assert relay.matrix.sent[0][2]["body"].startswith("Roysama: ")
    assert "[拜谢]" in relay.matrix.sent[0][2]["body"]

    # Bare mention-only message still attributes the QQ author.
    relay.matrix.sent.clear()
    relay._consume_persona_at = lambda content: ["@person:example.org"]
    asyncio.run(
        relay.on_qq_event(
            "GROUP_MESSAGE_CREATE",
            {
                "id": "QQ-403-MENTION",
                "group_openid": "G",
                "author": {"member_openid": "A503", "username": "Roysama"},
                "content": " ",
            },
        )
    )
    assert len(relay.matrix.sent) == 1
    assert relay.matrix.sent[0][1] == relay.bot_mxid
    assert relay.matrix.sent[0][2]["body"].startswith("Roysama: ")
    assert "@person" in relay.matrix.sent[0][2]["body"]
    store.close()


def test_corrupt_membership_403_recovers_with_alternate_ghost_and_caches(tmp_path) -> None:
    from qq_bridge.matrix import MatrixError

    relay, store = make_relay(tmp_path, FakeQQ())
    relay._incoming = ROOM
    orig_join = relay.matrix.join
    join_calls: list[str] = []

    async def corrupt_ghost_join(room_id: str, user_id: str) -> None:
        join_calls.append(user_id)
        if user_id == "@qq_a503:example.org":
            raise MatrixError(
                403,
                '{"errcode":"M_FORBIDDEN","error":"Auth check failed: SerdeJson(Error(\\"missing field `membership`\\", line: 1, column: 218))"}',
            )
        await orig_join(room_id, user_id)

    relay.matrix.join = corrupt_ghost_join

    async def go() -> None:
        await relay.on_qq_event(
            "GROUP_MESSAGE_CREATE",
            {
                "id": "QQ-CORRUPT-1",
                "group_openid": "G",
                "author": {"member_openid": "A503", "username": "Roysama"},
                "content": "大肥鱼，请问这个字怎么写",
                "message_scene": {"ext": ["msg_idx=REF_A503"]},
            },
        )
        await relay.on_qq_event(
            "GROUP_MESSAGE_CREATE",
            {
                "id": "QQ-CORRUPT-2",
                "group_openid": "G",
                "author": {"member_openid": "A503", "username": "Roysama"},
                "content": "第二条消息",
            },
        )

    asyncio.run(go())
    assert len(relay.matrix.sent) == 2
    assert relay.matrix.sent[0][1] == "@qq_a503_2:example.org"
    assert relay.matrix.sent[0][2]["body"] == "大肥鱼，请问这个字怎么写"
    assert relay.matrix.sent[1][1] == "@qq_a503_2:example.org"
    assert relay.matrix.sent[1][2]["body"] == "第二条消息"
    # Second message reuses the cached alternate ghost without retrying the broken MXID.
    assert join_calls == ["@qq_a503:example.org", "@qq_a503_2:example.org"]
    # Mentioning the alternate ghost MXID still resolves to the member's last QQ message ref.
    assert (
        relay._mention_reference(
            "G",
            {"m.mentions": {"user_ids": ["@qq_a503_2:example.org"]}},
            "hello",
        )
        == "QQ-CORRUPT-2"
    )
    store.close()


def test_retry_rooms_uses_fast_backoff_until_rooms_resolve(tmp_path, monkeypatch) -> None:
    relay, store = make_relay(tmp_path, FakeQQ())
    sleeps: list[float] = []
    attempts = 0

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        if len(sleeps) >= 4:
            raise asyncio.CancelledError

    async def flaky_resolve(alias: str) -> str:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise RuntimeError("homeserver still starting")
        return ROOM

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    relay.matrix.resolve_alias = flaky_resolve

    async def go() -> None:
        try:
            await relay._retry_rooms()
        except asyncio.CancelledError:
            pass

    asyncio.run(go())
    # Backoff starts at 2s -> 4s -> 8s (resolves on 3rd attempt) -> 60s steady state.
    assert sleeps == [2.0, 4.0, 8.0, 60]
    assert relay._incoming == ROOM
    store.close()


def test_skips_non_incoming_digests_but_keeps_incoming_digest_and_regular_chat(tmp_path):
    relay, store = make_relay(
        tmp_path,
        FakeQQ(),
        rooms=(
            RoomConfig(alias="#in:example.org", label="中文"),
            RoomConfig(alias="#ja:example.org", label="日本語"),
        ),
    )
    relay._incoming = ROOM

    # Non-incoming room digest (e.g. #ja, #ko, #vi, #en) is skipped.
    ja_digest = {
        "room_id": OTHER,
        "sender": "@bigfatfish:example.org",
        "type": "m.room.message",
        "event_id": "$ja_digest",
        "content": {
            "msgtype": "m.text",
            "body": "みなさん、こんにちは！大肥魚です",
            "org.glyphatlas.digest": True,
        },
    }
    asyncio.run(relay.handle_matrix_event(ja_digest))
    assert relay._queue.empty()

    # Edit to a non-incoming digest is also skipped (even when the original is eligible).
    relay.matrix.authors["$ja_digest"] = "@bigfatfish:example.org"
    store.add_message("Q_JA", "G", OTHER, "$ja_digest", "REF_JA", "matrix")
    ja_digest_edit = {
        "room_id": OTHER,
        "sender": "@bigfatfish:example.org",
        "type": "m.room.message",
        "event_id": "$ja_digest_edit",
        "content": {
            "msgtype": "m.text",
            "body": "* updated",
            "m.new_content": {
                "msgtype": "m.text",
                "body": "updated",
                "org.glyphatlas.digest": True,
            },
            "m.relates_to": {"rel_type": "m.replace", "event_id": "$ja_digest"},
        },
    }
    asyncio.run(relay.handle_matrix_event(ja_digest_edit))
    assert relay._queue.empty()

    # The same edit queues when digest filtering is disabled.
    from dataclasses import replace

    relay.cfg = replace(relay.cfg, skip_non_incoming_digests=False)
    asyncio.run(relay.handle_matrix_event(ja_digest_edit))
    edit_job = relay._queue.get_nowait()
    assert edit_job["edit_id"] == "$ja_digest_edit"
    relay.cfg = replace(relay.cfg, skip_non_incoming_digests=True)

    # Regular chat in the non-incoming room is still relayed.
    ja_chat = {
        "room_id": OTHER,
        "sender": "@alice:example.org",
        "type": "m.room.message",
        "event_id": "$ja_chat",
        "content": {"msgtype": "m.text", "body": "こんにちは"},
    }
    asyncio.run(relay.handle_matrix_event(ja_chat))
    job = relay._queue.get_nowait()
    assert job["event_id"] == "$ja_chat"

    # Incoming room (#zh) digest is still relayed.
    zh_digest = {
        "room_id": ROOM,
        "sender": "@bigfatfish:example.org",
        "type": "m.room.message",
        "event_id": "$zh_digest",
        "content": {
            "msgtype": "m.text",
            "body": "各位老師早安，大肥魚來報到啦",
            "org.glyphatlas.digest": True,
        },
    }
    asyncio.run(relay.handle_matrix_event(zh_digest))
    job = relay._queue.get_nowait()
    assert job["event_id"] == "$zh_digest"
    store.close()


def test_skip_non_incoming_digests_can_be_disabled(tmp_path):
    from dataclasses import replace

    relay, store = make_relay(
        tmp_path,
        FakeQQ(),
        rooms=(
            RoomConfig(alias="#in:example.org", label="中文"),
            RoomConfig(alias="#ko:example.org", label="한국어"),
        ),
    )
    relay.cfg = replace(relay.cfg, skip_non_incoming_digests=False)
    relay._incoming = ROOM

    ko_digest = {
        "room_id": OTHER,
        "sender": "@bigfatfish:example.org",
        "type": "m.room.message",
        "event_id": "$ko_digest",
        "content": {
            "msgtype": "m.text",
            "body": "안녕하세요",
            "org.glyphatlas.digest": True,
        },
    }
    asyncio.run(relay.handle_matrix_event(ko_digest))
    job = relay._queue.get_nowait()
    assert job["event_id"] == "$ko_digest"
    store.close()


def test_config_loads_skip_non_incoming_digests(tmp_path):
    from qq_bridge.config import ConfigError, load

    base = (
        '[matrix]\nhomeserver = "http://hs"\ndomain = "example.org"\n'
        'as_token = "a"\nhs_token = "h"\nbot_mxid = "@qqbot:example.org"\n'
        '[qq]\napp_id = "1"\napp_secret = "s"\ngroup = "G"\nincoming = "#zh:example.org"\n'
        '[[room]]\nalias = "#zh:example.org"\nlabel = "中文"\n'
    )
    p = tmp_path / "config.toml"
    p.write_text(base, encoding="utf-8")
    assert load(p).skip_non_incoming_digests is True

    p.write_text("skip_non_incoming_digests = false\n" + base, encoding="utf-8")
    assert load(p).skip_non_incoming_digests is False

    p.write_text('skip_non_incoming_digests = "yes"\n' + base, encoding="utf-8")
    with pytest.raises(ConfigError, match="skip_non_incoming_digests"):
        load(p)


def test_backfill_skips_non_incoming_digests(tmp_path):
    from dataclasses import replace

    from qq_bridge.backfill import Names, _item_for

    relay, store = make_relay(
        tmp_path,
        FakeQQ(),
        rooms=(
            RoomConfig(alias="#in:example.org", label="中文"),
            RoomConfig(alias="#ja:example.org", label="日本語"),
        ),
    )
    names = Names(relay.matrix)
    digest_ev = {
        "type": "m.room.message",
        "event_id": "$bf_digest",
        "origin_server_ts": 1_700_000_000_000,
        "sender": "@bigfatfish:example.org",
        "content": {
            "msgtype": "m.text",
            "body": "日文日報",
            "org.glyphatlas.digest": True,
        },
    }
    cutoff = 1_800_000_000_000

    assert (
        asyncio.run(
            _item_for(digest_ev, OTHER, "日本語", relay.cfg, store, names, cutoff, is_incoming=False)
        )
        is None
    )
    assert (
        asyncio.run(
            _item_for(digest_ev, ROOM, "中文", relay.cfg, store, names, cutoff, is_incoming=True)
        )
        is not None
    )
    cfg_off = replace(relay.cfg, skip_non_incoming_digests=False)
    assert (
        asyncio.run(
            _item_for(digest_ev, OTHER, "日本語", cfg_off, store, names, cutoff, is_incoming=False)
        )
        is not None
    )
    store.close()


def test_discord_forward_reformats_for_qq_and_skips_matrix_to_og(tmp_path):
    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    forwarded_body = (
        "> ↷ Forwarded\n"
        "> \n"
        "> 感覺成化內府本是有想過正字，但無奈力不從心\n"
        "> \n"
        "> https://matrix.to/#/!p6_lnZVhtbE6MQBaiOiuhmjRffza6M-b0s6khTG5Qog/$DIsgim9_bBBXKFQTEe6BUXFDVgfHO1gLC9lQ4JuKzYM"
    )
    asyncio.run(
        relay.handle_matrix_event(
            text_event(
                event_id="$fwd1",
                sender="@discord_444:example.org",
                body=forwarded_body,
            )
        )
    )
    job = relay._queue.get_nowait()
    assert job["text"] == (
        "[D] Alice: ↷ 转发\n▎ 感覺成化內府本是有想過正字，但無奈力不從心"
    )
    assert relay._og.empty()

    # A forwarded message containing a real URL still queues OG for that URL only
    forwarded_with_link = (
        "> ↷ Forwarded\n"
        "> \n"
        "> read https://proj.example.org/post\n"
        "> \n"
        "> https://matrix.to/#/!room/$orig"
    )
    asyncio.run(
        relay.handle_matrix_event(
            text_event(
                event_id="$fwd2",
                sender="@discord_444:example.org",
                body=forwarded_with_link,
            )
        )
    )
    job2 = relay._queue.get_nowait()
    assert job2["text"] == (
        "[D] Alice: ↷ 转发\n▎ read https://proj.example.org/post"
    )
    og_job = relay._og.get_nowait()
    assert og_job["url"] == "https://proj.example.org/post"
    assert relay._og.empty()

    # Standalone matrix.to links never queue OG previews either
    asyncio.run(
        relay.handle_matrix_event(
            text_event(
                event_id="$mt1",
                body="jump to https://matrix.to/#/!room/$ev",
            )
        )
    )
    assert relay._og.empty()
    store.close()


def test_discord_forward_translation_excludes_localized_label(tmp_path):
    from dataclasses import replace

    from qq_bridge.config import TranslateConfig

    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    relay.cfg = replace(
        relay.cfg,
        translate=TranslateConfig(
            enabled=True,
            url="http://127.0.0.1:29340/translate",
            token="tok",
        ),
    )
    forwarded_en = (
        "> ↷ Forwarded\n"
        "> \n"
        "> Hello world\n"
        "> \n"
        "> https://matrix.to/#/!room/$orig"
    )
    asyncio.run(
        relay.handle_matrix_event(
            text_event(
                event_id="$fwd_en",
                sender="@discord_444:example.org",
                body=forwarded_en,
            )
        )
    )
    job = relay._queue.get_nowait()
    assert job["text"] == "[D] Alice: ↷ 转发\n▎ Hello world"
    tjob = relay._translate.get_nowait()
    assert tjob["text"] == "Hello world"
    store.close()


def test_telegram_forward_and_systemic_messages_localized_without_translation(tmp_path):
    from dataclasses import replace

    from qq_bridge.config import TranslateConfig

    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    relay.cfg = replace(
        relay.cfg,
        ignore_notices=False,
        translate=TranslateConfig(
            enabled=True,
            url="http://127.0.0.1:29340/translate",
            token="tok",
            label="大肥魚譯",
        ),
    )

    # 1. Captionless forwarded Telegram media -> localized Chinese, NO translation queued
    media_ev = {
        "room_id": ROOM,
        "sender": "@telegram_1:example.org",
        "type": "m.room.message",
        "event_id": "$tg-fwd-media",
        "content": {
            "msgtype": "m.image",
            "url": "mxc://example.org/img",
            "filename": "photo.jpg",
            "body": "Forwarded message from NGWU YOH\n\n> ",
            "info": {"mimetype": "image/jpeg"},
        },
    }
    asyncio.run(relay.handle_matrix_event(media_ev))
    media_job = relay._queue.get_nowait()
    assert media_job["kind"] == "media"
    assert relay._translate.empty()

    # 2. Standalone forwarded header text -> localized Chinese, NO translation queued
    asyncio.run(
        relay.handle_matrix_event(
            text_event(
                event_id="$tg-fwd-only",
                sender="@telegram_1:example.org",
                body="Forwarded message from NGWU YOH",
            )
        )
    )
    job = relay._queue.get_nowait()
    assert job["text"] == "[T] Alice: 转发自 NGWU YOH 的消息"
    assert relay._translate.empty()

    # 3. Forwarded Telegram message with English body -> header localized, ONLY body translated
    asyncio.run(
        relay.handle_matrix_event(
            text_event(
                event_id="$tg-fwd-en",
                sender="@telegram_1:example.org",
                body="Forwarded message from NGWU YOH\n\n> Hello from Telegram",
            )
        )
    )
    job_en = relay._queue.get_nowait()
    assert job_en["text"] == "[T] Alice: 转发自 NGWU YOH 的消息\n\n> Hello from Telegram"
    tjob = relay._translate.get_nowait()
    assert tjob["text"] == "Hello from Telegram"
    assert relay._translate.empty()

    # 4. Systemic emote ("pinned a message") -> localized Chinese, NO translation queued
    asyncio.run(
        relay.handle_matrix_event(
            text_event(
                event_id="$sys-pin",
                sender="@telegram_1:example.org",
                body="pinned a message",
                msgtype="m.emote",
            )
        )
    )
    job_pin = relay._queue.get_nowait()
    assert job_pin["text"] == "[T] * Alice 置顶了一条消息"
    assert relay._translate.empty()

    # 5. Plain m.text from Matrix user saying "pinned a message" stays untouched
    asyncio.run(
        relay.handle_matrix_event(
            text_event(
                event_id="$plain-pin",
                sender="@alice:example.org",
                body="pinned a message",
                msgtype="m.text",
            )
        )
    )
    job_plain = relay._queue.get_nowait()
    assert job_plain["text"] == "[M] Alice: pinned a message"
    assert relay._translate.get_nowait()["text"] == "pinned a message"
    store.close()
