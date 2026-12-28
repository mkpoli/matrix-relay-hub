"""Bots' answers to messages that never went to QQ, and drawings that come once per language."""

import asyncio
from dataclasses import replace

import pytest

from qq_bridge.config import ConfigError, RoomConfig, TranslateConfig, load
from qq_bridge.relay import SAME_DRAWING_MS, Relay

from test_relay import FakeMatrix, FakeQQ, make_relay

FISH, IDS = "@bigfatfish:example.org", "@idsbot:example.org"
LANGUAGES = {"zh": "中文", "en": "English", "ko": "한국어", "ja": "日本語", "vi": "Tiếng Việt"}
START = 1798286447254  # 2026-12-26 21:00:47 in Japan
CAPTION = "⿳丿车一\nhttps://ids.mkpo.li/%E2%BF%B3%E4%B8%BF%E8%BD%A6%E4%B8%80"


def message(room, sender, event_id, at, *, reply_to=None, **content):
    if reply_to:
        content["m.relates_to"] = {"m.in_reply_to": {"event_id": reply_to}}
    return {"room_id": f"!{room}:example.org", "sender": sender, "type": "m.room.message", "event_id": event_id,
            "origin_server_ts": START + at, "content": {"msgtype": "m.text", **content}}


def report(room, at, **content):
    return message(room, FISH, f"$report_{room}", at, body=f"report {room} ⿳丿车一", **{"org.glyphatlas.digest": True, **content})


def drawing(room, at, reply_to, *, event_id=None, caption=CAPTION, size=39882, url="mxc://example.org/one"):
    return message(room, IDS, event_id or f"$drawing_{reply_to[1:]}", at, reply_to=reply_to, msgtype="m.image", body=caption,
                   filename="ids-f6d0f3.png", url=url, info={"mimetype": "image/png", "size": size, "w": 640, "h": 360})


@pytest.fixture
def relay(tmp_path):
    relay, store = make_relay(tmp_path, FakeQQ(), rooms=tuple(RoomConfig(alias=f"#{room}:example.org", label=label)
                                                              for room, label in LANGUAGES.items()))
    relay._labels = {f"!{room}:example.org": label for room, label in LANGUAGES.items()}
    relay._incoming = "!zh:example.org"
    relay.cfg = replace(relay.cfg, bots=(FISH, IDS))
    yield relay
    store.close()


def carried(relay, *events):
    """The events that go to QQ, in order."""
    async def go():
        for event in events:
            await relay.handle_matrix_event(event)
    asyncio.run(go())
    jobs = []
    while not relay._queue.empty():
        jobs.append(relay._queue.get_nowait()["event_id"])
    return jobs


def test_the_exchange_of_26_december(relay):
    assert carried(relay, report("en", 0), drawing("en", 1382, "$report_en"), report("zh", 5141), drawing("zh", 5437, "$report_zh"),
                   report("ja", 9177), report("ko", 14544), report("vi", 19551)) == ["$report_zh", "$drawing_report_zh"]


@pytest.mark.parametrize("room", ["en", "ko", "ja", "vi"])
def test_an_answer_to_a_report_that_was_left_out(relay, room):
    late = 3 * 3600_000
    assert carried(relay, report(room, 0), drawing(room, 900, f"$report_{room}"), message(room, FISH, "$more", late, reply_to=f"$report_{room}", body="more"),
                   message(room, IDS, "$chain", late + 1, reply_to="$more", body="⿰亻电")) == []


def test_it_is_remembered_after_a_restart(relay):
    carried(relay, report("en", 0))
    again = Relay(relay.cfg, relay.store, FakeMatrix(), FakeQQ())
    again._labels, again._incoming = relay._labels, relay._incoming
    assert carried(again, drawing("en", 1382, "$report_en")) == []


def test_a_member_who_answers_the_report_is_heard(relay):
    assert carried(relay, report("en", 0), message("en", "@alice:example.org", "$a", 60_000, reply_to="$report_en", body="Which character is that?"),
                   drawing("en", 61_000, "$a")) == ["$a", "$drawing_a"]


def test_a_picture_after_a_held_answer_belongs_to_it(relay):
    picture = {"msgtype": "m.image", "body": "ids.png", "url": "mxc://example.org/two"}
    assert carried(relay, report("ko", 0), message("ko", IDS, "$words", 1000, reply_to="$report_ko", body="⿳丿车一"),
                   message("ko", IDS, "$picture", 1500, **picture)) == []
    assert carried(relay, message("ko", IDS, "$later", 60_000, **picture)) == ["$later"]
    assert carried(relay, message("ko", IDS, "$picture", 1500, **picture)) == [], "delivered again"


def test_a_described_picture_after_a_held_answer_is_its_own(relay):
    assert carried(relay, report("en", 0), message("en", FISH, "$words", 1000, reply_to="$report_en", body="more"),
                   message("en", FISH, "$chart", 2000, msgtype="m.image", body="Today's weather", filename="chart.png",
                           url="mxc://example.org/c")) == ["$chart"]


def test_a_picture_after_another_message_is_its_own(relay):
    assert carried(relay, report("en", 0), message("en", FISH, "$news", 2000, body="Something else"),
                   message("en", FISH, "$picture", 2500, msgtype="m.image", body="news.png", url="mxc://example.org/n")) == ["$news", "$picture"]


def test_an_edit_of_a_held_answer_stays_out(relay):
    words = message("en", IDS, "$words", 1000, reply_to="$report_en", body="⿳丿车一")
    edit = message("en", IDS, "$edit", 2000, body="* ⿳丿车二", **{
        "m.new_content": {"msgtype": "m.text", "body": "⿳丿车二"}, "m.relates_to": {"rel_type": "m.replace", "event_id": "$words"}})
    relay.matrix.authors = {"$words": IDS}
    assert carried(relay, report("en", 0), words, edit) == []


def test_posts_in_every_language_bring_one_drawing(relay):
    """A post that is no report goes to QQ in each language, with a translation; the drawing is the same."""
    relay.cfg = replace(relay.cfg, translate=TranslateConfig(enabled=True, url="http://t", bot_senders=(FISH,)))
    relay._incoming = "!zh:example.org"
    events = []
    for index, room in enumerate(LANGUAGES):
        events += [message(room, FISH, f"$post_{room}", index * 4000, body="We read ⿳丿车一 as one character in this manuscript."),
                   drawing(room, index * 4000 + 900, f"$post_{room}", url=f"mxc://example.org/{room}")]
    assert carried(relay, *events) == ["$post_zh", "$drawing_post_zh", "$post_en", "$post_ko", "$post_ja", "$post_vi"]
    assert relay._translate.qsize() == 4


def test_another_drawing_or_a_later_one_goes_through(relay):
    asked = [message("zh", "@alice:example.org", f"$q{index}", index, body="⿳丿车一") for index in range(4)]
    assert carried(relay, *asked, drawing("zh", 1000, "$q0"), drawing("zh", 2000, "$q1", caption="⿳丿车一→「𰰜」U+30C1C"),
                   drawing("zh", 3000, "$q2", size=41000), drawing("zh", SAME_DRAWING_MS + 1001, "$q3"))[4:] == [
        "$drawing_q0", "$drawing_q1", "$drawing_q2", "$drawing_q3"]


def test_a_drawing_that_never_arrived_does_not_block_the_next(relay):
    first, second = drawing("zh", 0, "$q0"), drawing("en", 1000, "$q1")
    assert carried(relay, first) == ["$drawing_q0"]
    relay._inflight_events.clear()
    assert carried(relay, second) == ["$drawing_q1"]
    relay.store.add_message("Q1", "G", "!en:example.org", "$drawing_q1", "REF", "matrix")
    relay._inflight_events.clear()
    assert carried(relay, drawing("ja", 2000, "$q2")) == []


def test_a_failed_drawing_is_forgotten(relay):
    async def go():
        await relay.handle_matrix_event(drawing("zh", 0, "$q0"))
        await relay._deliver_media(relay._queue.get_nowait(), "too large")
    asyncio.run(go())
    assert relay.store.qq_messages_for_event("$drawing_q0"), "a notice went out in its place"
    assert carried(relay, drawing("en", 1000, "$q1")) == ["$drawing_q1"]


def test_an_older_event_that_comes_late_is_not_the_same(relay):
    assert carried(relay, drawing("zh", SAME_DRAWING_MS * 2, "$q0"), drawing("en", 0, "$q1")) == ["$drawing_q0", "$drawing_q1"]


def test_members_may_send_the_same_picture_twice(relay):
    pictures = [message("zh", "@alice:example.org", f"$p{index}", index, msgtype="m.image", body="a.png", url="mxc://example.org/a") for index in range(2)]
    assert carried(relay, *pictures) == ["$p0", "$p1"]


def test_config(tmp_path):
    base = """
[matrix]
homeserver = "http://hs"
domain = "example.org"
as_token = "as"
hs_token = "hs"
bot_mxid = "@qqbot:example.org"
[qq]
app_id = "1"
app_secret = "s"
group = "G"
incoming = "#in:example.org"
[[room]]
alias = "#in:example.org"
label = "in"
"""
    path = tmp_path / "config.toml"
    path.write_text(base)
    assert load(path).bots == ()
    path.write_text(f'bots = ["{IDS}"]\n' + base)
    assert load(path).bots == (IDS,)
    path.write_text('bots = ["idsbot"]\n' + base)
    with pytest.raises(ConfigError, match="bots"):
        load(path)
