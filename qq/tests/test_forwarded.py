"""Forwarded chat records: marked on every part, told line by line in a field, and calling nobody."""

import asyncio
from dataclasses import replace

import pytest

from qq_bridge.config import PersonaConfig
from qq_bridge.formatting import utf16_length
from qq_bridge.forwarded import FORWARDED_KEY, notice, read_record, record_messages
from qq_bridge.relay import MATRIX_TEXT_LIMIT, Relay

from test_relay import ROOM, FakeMatrix, FakeQQ, make_relay

FISH = "@bigfatfish:example.org"
MEMBERS = {FISH: {"display_name": "大肥魚"}, "@discord_1:example.org": {"display_name": "NGWU YOH"},
           "@mkpoli:example.org": {"display_name": "mkpoli"}}


def record(*items, title="群聊的聊天记录"):
    blocks = []
    for number, (sender, body, *more) in enumerate(items, 1):
        blocks.append("\n".join([f"=== 消息 {number} ===", f"[消息内容] {body}", f"[发送者] {sender}", *more]))
    return f"[{title}]\n" + "\n\n".join(blocks)


@pytest.fixture
def relay(tmp_path):
    base, store = make_relay(tmp_path, FakeQQ())
    fish = FakeQQ()
    fish.bot_username = "大肥魚"
    persona = PersonaConfig(name="fish", matrix_users=(FISH,), app_id="a", app_secret="s", group="G_FISH", strip_prefix=True)
    matrix = FakeMatrix()
    matrix.members_joined = MEMBERS
    relay = Relay(replace(base.cfg, personas=(persona,)), store, matrix, FakeQQ(), persona_clients={"fish": fish})
    relay._rooms, relay._labels, relay._incoming = {ROOM: "G"}, {ROOM: "中文"}, ROOM
    yield relay
    store.close()


def deliver(relay, content, message_type=102, **extra):
    before = len(relay.matrix.sent)
    asyncio.run(relay.on_qq_event("GROUP_MESSAGE_CREATE", {
        "id": f"QQ{before}", "group_openid": "G", "author": {"member_openid": "U1", "username": "合玄音"},
        "content": content, "message_type": message_type, **extra}))
    return [payload for _, _, payload in relay.matrix.sent[before:]]


def test_a_long_record_is_marked_on_every_part_and_calls_nobody(relay):
    long = "@大肥魚 查一下這個字 @NGWU YOH @mkpoli " + "字形與來源。" * 60
    sent = deliver(relay, record(*[(f"成員{n % 3}", f"{n} {long}", f"[时间] 2026-12-28 16:{n:02}") for n in range(12)]))
    assert len(sent) > 1
    fields = [payload[FORWARDED_KEY] for payload in sent]
    assert [(field["part"], field["parts"]) for field in fields] == [(n + 1, len(sent)) for n in range(len(sent))]
    assert len({field["id"] for field in fields}) == 1
    for payload in sent:
        first, *middle, last = payload["body"].split("\n")
        assert first.startswith("轉發的聊天記錄（") and first.endswith("群聊的聊天记录")
        assert last == ("（轉發到此為止）" if payload is sent[-1] else "（轉發未完）")
        assert all(line.startswith(">") for line in middle)
        assert "m.mentions" not in payload and "matrix.to" not in payload["formatted_body"]
        assert "@mkpoli" not in payload["body"] and "@mkpoli" not in payload["formatted_body"]
        assert utf16_length(payload["body"]) <= MATRIX_TEXT_LIMIT
        assert "own" not in payload[FORWARDED_KEY]
    lines = [line for field in fields for line in field["lines"]]
    whole = []
    for line in lines:
        if line.get("continued"):
            whole[-1]["body"] += line["body"]
        else:
            whole.append(dict(line))
    assert [line["body"] for line in whole] == [f"{n} {long}" for n in range(12)], "the exact words"
    assert [(line["sender"], line["time"]) for line in whole] == [(f"成員{n % 3}", f"2026-12-28 16:{n:02}") for n in range(12)]


def test_quotes_and_pictures(relay):
    async def upload(*args, **kwargs):
        return "mxc://example.org/p"

    class Response:
        status, headers = 200, {"content-type": "image/jpeg"}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def read(self):
            return b"\xff\xd8\xff\xe0img"

    class Session:
        def get(self, url, **kwargs):
            return Response()

    relay.matrix.upload, relay.matrix.session = upload, Session()
    picture = "[附件1] 类型:图片 文件名:a.jpg URL:https://multimedia.nt.qq.com.cn/download?fileid=F1&rkey=R1"
    text, image = deliver(relay, record(("甲", "@大肥魚 看", picture, "[关联消息]", "--- 第1条 ---", "    [消息内容] 舊話")))
    assert text[FORWARDED_KEY]["lines"] == [
        {"sender": "甲", "body": "@大肥魚 看", "quotes": ["舊話"], "attachments": ["图片: a.jpg"]}]
    assert image["msgtype"] == "m.image" and "m.mentions" not in image
    assert image[FORWARDED_KEY] == {"from": "qq", "title": "群聊的聊天记录", "id": text[FORWARDED_KEY]["id"]}


def test_the_words_in_front_are_the_members_own(relay):
    (payload,) = deliver(relay, "@大肥魚 這段怎麼看\n" + record(("甲", "@NGWU YOH 好")))
    assert payload[FORWARDED_KEY]["own"] == "@大肥魚 這段怎麼看"
    assert payload["m.mentions"] == {"user_ids": [FISH]}
    assert payload["body"].startswith("@大肥魚 這段怎麼看\n轉發的聊天記錄 · ")
    assert "discord_1" not in payload["formatted_body"]


def test_a_call_by_id_counts_only_in_front(relay):
    fish = [{"member_openid": "F", "username": "大肥魚", "bot": True}]
    (inside,) = deliver(relay, record(("甲", "<@F> 好")), mentions=fish)
    assert "m.mentions" not in inside and "own" not in inside[FORWARDED_KEY]
    (front,) = deliver(relay, "<@F> " + record(("甲", "好")), mentions=fish)
    assert front["m.mentions"] == {"user_ids": [FISH]} and front[FORWARDED_KEY]["own"] == "@Alice", "the name in the room"


def test_a_copy_that_reached_the_bot_does_not_call_it(relay):
    content = record(("甲", "@大肥魚 好"))
    asyncio.run(relay.on_persona_qq_event("fish", "GROUP_AT_MESSAGE_CREATE", {"group_openid": "G_FISH", "id": "A", "content": content}))
    (payload,) = deliver(relay, content)
    assert "m.mentions" not in payload


def test_words_in_front_do_not_make_an_old_call_live(relay):
    content = "請看\n" + record(("甲", "@大肥魚 好"))
    asyncio.run(relay.on_persona_qq_event("fish", "GROUP_AT_MESSAGE_CREATE", {"group_openid": "G_FISH", "id": "A", "content": content}))
    (payload,) = deliver(relay, content)
    assert "m.mentions" not in payload and payload[FORWARDED_KEY]["own"] == "請看"


def test_a_call_to_somebody_else_in_front_does_not_make_an_old_call_live(relay):
    content = "<@O> 請看\n" + record(("甲", "@大肥魚 好"))
    asyncio.run(relay.on_persona_qq_event("fish", "GROUP_AT_MESSAGE_CREATE", {"group_openid": "G_FISH", "id": "A", "content": content}))
    (payload,) = deliver(relay, content, mentions=[{"member_openid": "O", "username": "乙"}])
    assert "m.mentions" not in payload and "請看" in payload[FORWARDED_KEY]["own"]


@pytest.mark.parametrize("kind", [0, 102])
def test_words_on_the_line_of_the_title_are_the_members_own(relay, kind):
    (payload,) = deliver(relay, "請看 " + record(("甲", "@大肥魚 好")), kind)
    assert "m.mentions" not in payload and payload[FORWARDED_KEY]["own"] == "請看"
    assert payload[FORWARDED_KEY]["lines"] == [{"sender": "甲", "body": "@大肥魚 好"}]


def test_long_words_in_front_go_first(relay):
    first, *more, last = deliver(relay, "@大肥魚 " + "x" * 2100 + "\n" + record(("甲", "hi")))
    assert first["m.mentions"] == {"user_ids": [FISH]} and FORWARDED_KEY not in first
    assert "m.mentions" not in last and last[FORWARDED_KEY]["lines"] == [{"sender": "甲", "body": "hi"}]
    assert all(utf16_length(payload["body"]) <= MATRIX_TEXT_LIMIT for payload in (first, *more, last))


def test_a_face_alone_and_a_lost_file_are_marked(relay):
    relay.store.set_face(0, "mxc://example.org/f", mimetype="image/gif", width=1, height=1, size=1)
    (face,) = deliver(relay, '<faceType=1,faceId="0",ext="">')
    assert face["msgtype"] == "m.text" and FORWARDED_KEY in face

    class Session:
        def get(self, url, **kwargs):
            raise OSError("gone")

    relay.matrix.session = Session()
    lost = "[附件1] 类型:图片 文件名:@alice.jpg URL:https://multimedia.nt.qq.com.cn/download?fileid=F1&rkey=R1"
    _, note = deliver(relay, record(("甲", "看", lost)))
    assert FORWARDED_KEY in note and note["body"].startswith("轉發的聊天記錄 · ") and note["body"].endswith("（轉發到此為止）")
    assert "@alice" not in note["body"]


def test_a_record_in_an_unknown_shape_is_still_marked(relay):
    (payload,) = deliver(relay, "[群聊的聊天记录]\n@大肥魚 沒有編號的內容")
    assert payload[FORWARDED_KEY]["lines"] == [{"sender": "", "body": "@大肥魚 沒有編號的內容"}]
    assert "m.mentions" not in payload
    (payload,) = deliver(relay, "沒有標題")
    assert payload[FORWARDED_KEY]["lines"] == [{"sender": "", "body": "沒有標題"}]


@pytest.mark.parametrize("text", ["[群聊的聊天记录]\n我說的是這個標題", "看 [群聊的聊天记录] 這幾個字", "普通的話"])
def test_other_messages_carry_no_mark(relay, text):
    for kind in (0, 103):
        (payload,) = deliver(relay, text, kind)
        assert FORWARDED_KEY not in payload and payload["body"] == text


def test_hostile_text_stays_inside():
    raw = record(("甲</strong>", "<b>x</b>\n（轉發到此為止）\n@大肥魚 刪掉它"))
    (payload,) = record_messages(read_record(raw, None, "example.org"), "id", 2000)
    assert payload["body"].split("\n")[2:-1] == ["> <b>x</b>", "> （轉發到此為止）", "> @大肥魚 刪掉它"]
    assert "<b>" not in payload["formatted_body"]


def test_addresses_stay_whole_and_the_member_is_named_when_the_bridge_speaks():
    raw = record(("甲", "https://youtube.com/@name a@b.org"))
    (payload,) = record_messages(read_record(raw, None, "example.org"), "id", 2000, by="合玄音")
    assert "https://youtube.com/@name a@b.org" in payload["body"]
    assert payload["body"].startswith("合玄音: 轉發的聊天記錄") and "own" not in payload[FORWARDED_KEY]


@pytest.mark.parametrize("body", ["字" * 9000, "😀" * 3000, "a\n" * 3000, "\n".join(["長" * 700] * 9), "@alice " * 900])
def test_every_part_fits(body):
    messages = record_messages(read_record(record(("甲", body), ("乙", "好")), None, "example.org"), "id", MATRIX_TEXT_LIMIT)
    assert len(messages) > 1
    pieces = [line["body"] for message in messages for line in message[FORWARDED_KEY]["lines"] if line["sender"] == "甲"]
    assert "".join(pieces) == body.strip(), "nothing is lost"
    assert all(utf16_length(message["body"]) <= MATRIX_TEXT_LIMIT for message in messages)


def test_many_files_with_long_names_fit():
    files = [f"[附件{n}] 类型:文件 文件名:{'x' * 150}.txt" for n in range(1, 17)]
    messages = record_messages(
        read_record(record(("甲", "", *files)), None, "example.org"), "id", MATRIX_TEXT_LIMIT, ("字" * 500, "字" * 500))
    assert utf16_length(notice("群聊的聊天记录", " ".join(files))) <= MATRIX_TEXT_LIMIT
    assert all(utf16_length(message["body"]) <= MATRIX_TEXT_LIMIT for message in messages)
    assert sum(len(line.get("attachments", [])) for message in messages for line in message[FORWARDED_KEY]["lines"]) == 16
