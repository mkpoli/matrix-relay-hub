"""QQ shows a matrix.to link as a bare address, so the message it leads to is quoted in its place."""

from __future__ import annotations

import asyncio

import pytest

from test_relay import OTHER, ROOM, FakeMatrix, FakeQQ, edit_event, make_relay, text_event

VOTE = "$_3FBl8KD1iFLoLtIwxt5dagF8J3okYJs3oKvuTr1Ab0"
LINK = f"https://matrix.to/#/{ROOM}/{VOTE}"
QUOTE = "「大肥鱼 12-27 16:05：【要不要上線？】私用區轉換的喃那宋從5.20更新到5.21」"


class LinkedMatrix(FakeMatrix):
    def __init__(self, body="【要不要上線？】私用區轉換的喃那宋從5.20更新到5.21", **content):
        super().__init__()
        self.names["@bigfatfish:example.org"] = "大肥鱼"
        self.asked = []
        self.target = {"sender": "@bigfatfish:example.org", "origin_server_ts": 1798358700000,
                       "content": {"msgtype": "m.text", "body": body, **content}}

    async def event(self, room_id, event_id, user_id=None):
        self.asked.append((room_id, event_id))
        return self.target if event_id == VOTE else await super().event(room_id, event_id)


def sent_text(tmp_path, body, matrix=None):
    relay, store = make_relay(tmp_path, FakeQQ())
    relay.matrix = matrix or LinkedMatrix()
    asyncio.run(relay.handle_matrix_event(text_event(body)))
    text = relay._queue.get_nowait()["text"]
    store.close()
    return text


@pytest.mark.parametrize("link", [LINK, f"{LINK}?via=example.org&via=matrix.org", LINK.replace(ROOM, "%21room%3Aexample.org").replace("$", "%24")])
def test_a_link_to_a_message_of_the_room_becomes_a_quote(tmp_path, link):
    text = sent_text(tmp_path, f"同意的話請直接回覆那一則：{link}\n內容：https://github.com/a/b/pull/532")
    assert text.endswith(f"同意的話請直接回覆那一則：{QUOTE}\n內容：https://github.com/a/b/pull/532")


def test_what_stands_after_the_link_is_kept(tmp_path):
    assert sent_text(tmp_path, f"見{LINK}。謝謝").endswith(f"見{QUOTE}。謝謝")
    assert sent_text(tmp_path, f"see {LINK}.").endswith(f"see {QUOTE}.")


def test_a_link_to_another_room_stays_and_is_not_read(tmp_path):
    matrix = LinkedMatrix()
    link = LINK.replace(ROOM, OTHER)
    assert sent_text(tmp_path, f"見 {link}", matrix).endswith(f"見 {link}")
    assert not matrix.asked


def test_a_link_to_a_message_that_cannot_be_read_stays(tmp_path):
    missing = LINK.replace(VOTE, "$gone")
    assert sent_text(tmp_path, f"見 {missing}").endswith(f"見 {missing}")
    removed = LinkedMatrix()
    removed.target["content"] = {}
    assert sent_text(tmp_path, f"見 {LINK}", removed).endswith(f"見 {LINK}")


def test_a_name_in_the_quoted_message_calls_nobody(tmp_path):
    relay, store = make_relay(tmp_path, FakeQQ())
    relay.matrix = LinkedMatrix("@千千结 看这里")
    store.set_member("G", "OID_1", "千千结", None)
    store.set_member_last_ref("G", "OID_1", "REF_1")
    asyncio.run(relay.handle_matrix_event(text_event(f"見 {LINK}")))
    job = relay._queue.get_nowait()
    assert "@千千结 看这里" in job["text"] and job["reference"] is None
    store.close()


def test_an_edit_quotes_too(tmp_path):
    relay, store = make_relay(tmp_path, FakeQQ())
    relay.matrix = LinkedMatrix()
    store.add_message("Q1", "G", ROOM, "$orig", "REF1", "matrix")
    asyncio.run(relay.handle_matrix_event(edit_event(f"見 {LINK}")))
    assert relay._queue.get_nowait()["text"].endswith(f"見 {QUOTE}")
    store.close()


def test_a_link_in_a_caption_is_quoted(tmp_path):
    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    relay.matrix = LinkedMatrix()
    assert asyncio.run(relay._quote_message_links(ROOM, f"圖見 {LINK}")) == f"圖見 {QUOTE}"
    store.close()


def test_only_the_first_links_are_looked_up(tmp_path):
    relay, store = make_relay(tmp_path, FakeQQ())
    matrix = relay.matrix = LinkedMatrix()
    links = [f"{LINK}?via=s{number}.org" for number in range(8)]
    text = asyncio.run(relay._quote_message_links(ROOM, " ".join(links)))
    assert len(matrix.asked) == 5 and text.endswith(" ".join(links[5:]))
    store.close()


def test_a_retry_sends_the_rest_of_a_long_message(tmp_path):
    """The first part went out while the linked message could not be read; the rest follows when it can."""
    relay, store = make_relay(tmp_path, FakeQQ())
    relay.matrix = LinkedMatrix("x")
    store.add_message("Q1", "G", ROOM, "$e", "REF1", "matrix")
    event = text_event(f"{LINK}\n" + "A" * 1770 + "TAIL")
    asyncio.run(relay.handle_matrix_event(event))
    texts = []
    while not relay._queue.empty():
        texts.append(relay._queue.get_nowait()["text"])
    assert "".join(texts).endswith("TAIL")
    store.close()


def test_a_date_out_of_range_is_left_out(tmp_path):
    matrix = LinkedMatrix("hello")
    matrix.target["origin_server_ts"] = 253402300800000
    assert sent_text(tmp_path, LINK, matrix).endswith("「大肥鱼：hello」")


def test_an_edited_message_is_quoted_as_it_reads_now(tmp_path):
    matrix = LinkedMatrix("Meet at 10:00")
    matrix.target["unsigned"] = {"m.relations": {"m.replace": {"content": {"body": "* Meet at 11:00", "m.new_content": {"msgtype": "m.text", "body": "Meet at 11:00"}}}}}
    assert sent_text(tmp_path, LINK, matrix).endswith("16:05：Meet at 11:00」")


@pytest.mark.parametrize("kind", ["redacted", "edited"])
def test_the_old_text_of_a_deleted_or_edited_message_is_not_repeated(tmp_path, kind):
    """The homeserver still gives the old text: the link stays, and a reply to it repeats nothing either."""
    relay, store = make_relay(tmp_path, FakeQQ())
    relay.matrix = LinkedMatrix("the old text")
    store.supersede(VOTE, kind)
    asyncio.run(relay.handle_matrix_event(text_event(f"見 {LINK}")))
    assert relay._queue.get_nowait()["text"].endswith(f"見 {LINK}")
    assert "old text" not in asyncio.run(relay._reply_quote(ROOM, VOTE))
    store.close()


def test_a_known_edit_is_quoted_with_the_present_text(tmp_path):
    relay, store = make_relay(tmp_path, FakeQQ())
    matrix = relay.matrix = LinkedMatrix("the old text")
    matrix.target["unsigned"] = {"m.relations": {"m.replace": {"content": {"body": "* now", "m.new_content": {"msgtype": "m.text", "body": "now"}}}}}
    store.supersede(VOTE, "edited")
    asyncio.run(relay.handle_matrix_event(text_event(LINK)))
    assert relay._queue.get_nowait()["text"].endswith("16:05：now」")
    store.close()
