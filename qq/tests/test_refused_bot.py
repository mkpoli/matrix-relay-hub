"""A bot that QQ does not let in: its posts wait, stay current, and go out in order afterwards."""

import asyncio
import time
from dataclasses import replace

import pytest

from qq_bridge import backfill
from qq_bridge.config import PersonaConfig, QQConfig
from qq_bridge.qq import SIGN_IN_PAUSE, QQClient, QQError, QQSignInError
from qq_bridge.relay import HOUR_MS, Relay

from test_relay import ROOM, FakeMatrix, FakeQQ, make_relay

FISH = "@fish:example.org"


class Fish(FakeQQ):
    refused = False

    async def access_token(self, force=False):
        if self.refused:
            raise QQSignInError(100007, "appid invalid")
        return "TOKEN"

    async def send_group_text(self, *args, **more):
        await self.access_token()
        return {**await super().send_group_text(*args, **more), "id": f"F{len(self.sent)}"}


@pytest.fixture
def relay(tmp_path):
    base, store = make_relay(tmp_path, FakeQQ())
    persona = PersonaConfig(name="fish", matrix_users=(FISH,), app_id="a", app_secret="s", group="G_FISH", strip_prefix=True)
    relay = Relay(replace(base.cfg, personas=(persona,), bots=(FISH,)), store, FakeMatrix(), base.qq, persona_clients={"fish": Fish()})
    relay._rooms, relay._labels, relay._incoming = {"#in:example.org": ROOM}, {ROOM: "中文"}, ROOM
    yield relay
    store.close()


def fish(relay):
    return relay._persona_clients["fish"]


def post(event_id, body, *, ago=0, sender=FISH, reply_to=None, **content):
    if reply_to:
        content["m.relates_to"] = {"m.in_reply_to": {"event_id": reply_to}}
    return {"room_id": ROOM, "sender": sender, "type": "m.room.message", "event_id": event_id,
            "origin_server_ts": int(time.time() * 1000) - ago, "content": {"msgtype": "m.text", "body": body, **content}}


def by_agent(event_id, body, **more):
    return post(event_id, body, **{"io.github.mkpoli.fish_say.relay": True}, **more)


def edit(target, body, **more):
    return post(f"{target}-edit", f"* {body}", **{"m.new_content": {"msgtype": "m.text", "body": body},
                                                  "m.relates_to": {"rel_type": "m.replace", "event_id": target}}, **more)


async def hear(relay, *events):
    """Hand events to the relay as the appservice does, and send what comes of them."""
    for event in events:
        seq = relay.store.accept_transaction(event["event_id"] + str(time.monotonic()), [event])[0]
        relay.incoming.put_nowait((seq, event))
    await work(relay)


async def work(relay):
    while not relay.incoming.empty():
        seq, event = relay.incoming.get_nowait()
        relay._claimed.discard(seq)
        relay._current, relay._outstanding[seq] = seq, 0
        await relay.handle_matrix_event(event)
        relay._current = None
        if not relay._outstanding.get(seq):
            relay._outstanding.pop(seq, None)
            relay._settle(seq)
    while not relay._queue.empty():
        job = relay._queue.get_nowait()
        await relay._send_text(job)
        relay._finish(job)


async def release(relay, rounds=1):
    for _ in range(rounds):
        try:
            await relay._release_next("fish")
        except QQError:
            pass
        await work(relay)


def said(relay):
    return [text for _, text, _ in fish(relay).sent]


def waits(relay):
    return [event["event_id"] for event in relay.store.waiting((FISH,))]


def pending(relay):
    return relay.store.conn.execute("SELECT count(*) FROM pending").fetchone()[0]


def test_posts_wait_and_go_out_in_order_one_group_at_a_time(relay):
    async def go():
        fish(relay).refused = True
        await hear(relay, by_agent("$1", "one", ago=90_000), by_agent("$2", "two", ago=60_000), by_agent("$3", "part of two", ago=59_000))
        assert waits(relay) == ["$1", "$2", "$3"] and pending(relay) == 0
        await release(relay)
        assert said(relay) == []
        fish(relay).refused = False
        await hear(relay, by_agent("$4", "a new one goes at once"))
        assert said(relay) == ["a new one goes at once"]
        await release(relay)
        assert said(relay)[1:] == ["one"]
        await release(relay)
        assert said(relay)[1:] == ["one", "two", "part of two"]
        assert waits(relay) == [] and pending(relay) == 0
        assert relay.qq.sent == []
    asyncio.run(go())


def test_the_post_that_finds_the_refusal_is_not_lost(relay):
    async def go():
        client = fish(relay)
        send = FakeQQ.send_group_text

        async def refuse(*args, **more):
            client.refused = True
            raise QQSignInError(100007, "appid invalid")
        client.send_group_text = refuse
        await hear(relay, by_agent("$1", "one", ago=60_000))
        await hear(relay, by_agent("$2", "two"))
        assert waits(relay) == ["$1", "$2"] and pending(relay) == 0
        client.send_group_text = lambda *args, **more: send(client, *args, **more)
        client.refused = False
        await release(relay)
        assert said(relay) == ["one"]
        await release(relay)
        assert said(relay) == ["one", "two"]
    asyncio.run(go())


def test_an_edit_that_comes_while_the_sign_in_is_tried(relay):
    async def go():
        fish(relay).refused = True
        await hear(relay, by_agent("$1", "old"))
        fish(relay).refused = False

        async def slow(force=False):
            if relay.store.waiting_event("$1")["content"]["body"] == "old":
                await relay.handle_matrix_event(edit("$1", "new"))
            return "TOKEN"
        fish(relay).access_token = slow
        await relay._release_next("fish")
        fish(relay).access_token = lambda force=False: asyncio.sleep(0, "TOKEN")
        await work(relay)
        assert said(relay) == ["new"]
    asyncio.run(go())


def test_a_reply_keeps_its_target(relay):
    async def go():
        await hear(relay, post("$q", "a question", sender="@alice:example.org"))
        fish(relay).refused = True
        await hear(relay, post("$a", "an answer", reply_to="$q"))
        assert relay.store.waiting_event("$a")["content"]["m.relates_to"] == {"m.in_reply_to": {"event_id": "$q"}}
        fish(relay).refused = False
        await release(relay)
        assert len(said(relay)) == 1 and "an answer" in said(relay)[0]
    asyncio.run(go())


def test_edits_and_withdrawals_reach_what_waits(relay):
    async def go():
        fish(relay).refused = True
        await hear(relay, by_agent("$1", "old"), by_agent("$2", "gone"), by_agent("$3", "a question that ended"), by_agent("$4", "stays"))
        await hear(relay, edit("$1", "new"), edit("$3", "✅", **{"org.glyphatlas.quiet_edit": True}), edit("$4", "of somebody else", sender="@eve:example.org"),
                   {"room_id": ROOM, "sender": FISH, "type": "m.room.redaction", "event_id": "$r", "redacts": "$2", "content": {}})
        fish(relay).refused = False
        await release(relay, 3)
        assert said(relay) == ["new", "stays"]
        assert relay.store.waiting((FISH,)) == []
    asyncio.run(go())


def test_what_is_out_of_date_is_left_out(relay):
    async def go():
        await hear(relay, post("$q", "a question", sender="@alice:example.org"))
        fish(relay).refused = True
        await hear(relay, post("$wait", "收到，大肥魚去查一下，馬上回來～ 🐳", ago=HOUR_MS // 2, reply_to="$q"),
                   post("$unquoted", "unquoted answer", ago=5 * HOUR_MS),
                   post("$issue", "記下了，已交給負責tangut.mkpo.li的夥伴：\n#247: https://github.com/mkpoli/tangut-input/issues/247", ago=4 * HOUR_MS),
                   post("$late", "late answer", ago=25 * HOUR_MS, reply_to="$q"),
                   post("$stale", "stale unquoted", ago=25 * HOUR_MS),
                   post("$answer", "answer", ago=8 * HOUR_MS, reply_to="$q"),
                   by_agent("$old", "report", ago=40 * HOUR_MS))
        fish(relay).refused = False
        await release(relay, 8)
        assert [text.splitlines()[-1] for text in said(relay)] == [
            "report",
            "answer",
            "unquoted answer",
            "#247: https://github.com/mkpoli/tangut-input/issues/247",
        ]
        assert waits(relay) == []
    asyncio.run(go())


def test_what_was_said_just_now_comes_first_and_alone(relay):
    async def go():
        fish(relay).refused = True
        await hear(relay, by_agent("$1", "hours old", ago=5 * HOUR_MS), by_agent("$2", "just now", ago=60_000))
        fish(relay).refused = False
        await release(relay)
        assert said(relay) == ["just now"]
        await release(relay)
        assert said(relay) == ["just now", "hours old"]
    asyncio.run(go())


def test_a_picture_stays_behind_its_text_at_the_edge_of_the_time(relay):
    async def go():
        fish(relay).refused = True
        await hear(relay, by_agent("$t", "text", ago=HOUR_MS // 2 + 3000), by_agent("$p", "picture", ago=HOUR_MS // 2 - 3000))
        fish(relay).refused = False
        await release(relay)
        assert said(relay) == ["text", "picture"]
    asyncio.run(go())


def test_a_refused_sign_in_is_no_trouble():
    async def go():
        client = QQClient(QQConfig(app_id="a", app_secret="s", group="G", incoming="#in:example.org"), None)

        async def refuse(*args, **more):
            raise QQSignInError(100007, "appid invalid")
        client._request = refuse
        with pytest.raises(QQSignInError):
            await client.request("POST", "/v2/groups/G/messages")
        assert client.trouble is None
    asyncio.run(go())


def test_a_note_goes_only_without_its_answer_and_an_old_sticker_never(relay):
    async def go():
        note = "收到，已經轉告負責這件事的夥伴啦～ 🐳"
        await hear(relay, post("$q", "a question", sender="@alice:example.org"), post("$p", "another", sender="@alice:example.org"))
        fish(relay).refused = True
        await hear(relay, by_agent("$n", note, ago=3 * HOUR_MS, reply_to="$q"), {**post("$s", "wink", ago=3 * HOUR_MS), "type": "m.sticker"},
                   by_agent("$a", "the answer", ago=2 * HOUR_MS, reply_to="$q"), by_agent("$m", note, ago=HOUR_MS, reply_to="$p"))
        fish(relay).refused = False
        await release(relay, 4)
        assert [text.splitlines()[-1] for text in said(relay)] == ["the answer", note]
        assert waits(relay) == []
    asyncio.run(go())


def test_an_answer_counts_only_when_it_goes_out_and_is_remembered(relay):
    async def go():
        note = "收到，已經轉告負責這件事的夥伴啦～ 🐳"
        await hear(relay, *(post(q, "a question", sender="@alice:example.org") for q in ("$q", "$p")))
        fish(relay).refused = True
        await hear(relay, post("$late", "too late", ago=25 * HOUR_MS, reply_to="$q"), by_agent("$n", note, ago=HOUR_MS, reply_to="$q"),
                   by_agent("$between", "a report", ago=5 * HOUR_MS), by_agent("$m", note, ago=2 * HOUR_MS, reply_to="$p"),
                   by_agent("$a", "the answer", reply_to="$p"))
        fish(relay).refused = False
        await release(relay, 5)
        assert [text.splitlines()[-1] for text in said(relay)] == ["the answer", "a report", note]
        assert waits(relay) == []
    asyncio.run(go())


def test_an_error_from_qq_stops_what_waits(relay, monkeypatch, caplog):
    async def go():
        fish(relay).refused = True
        await hear(relay, by_agent("$1", "one"))
        fish(relay).refused, fish(relay).trouble = False, QQError(304045, "limit")
        monkeypatch.setattr("qq_bridge.relay.RELEASE_PAUSE", 0)
        loop = asyncio.create_task(relay._release_loop())
        await asyncio.sleep(0.05)
        assert waits(relay) == ["$1"] and caplog.text.count("no more held posts for fish") == 1
        fish(relay).trouble = None
        await asyncio.sleep(0.05)
        loop.cancel()
        assert waits(relay) == []
    asyncio.run(go())


@pytest.mark.parametrize("code, stops", [(304045, True), (40034105, True), (40054005, False), (40034002, False), (850012, False)])
def test_which_errors_are_trouble(code, stops):
    async def go():
        client = QQClient(QQConfig(app_id="a", app_secret="s", group="G", incoming="#in:example.org"), None)

        async def refuse(method, path, **more):
            raise QQError(code, "no", status=400)
        client._request = refuse
        for method in ("DELETE", "POST"):
            with pytest.raises(QQError):
                await client.request(method, "/v2/groups/G/messages")
            assert bool(client.trouble) == (stops and method == "POST")
    asyncio.run(go())


def test_a_stop_loses_nothing(relay):
    async def go():
        fish(relay).refused = True
        await hear(relay, by_agent("$1", "one", ago=90_000), by_agent("$2", "two"))
        fish(relay).refused = False
        await relay._release_next("fish")  # Stopped before it was sent.
        again = Relay(relay.cfg, relay.store, FakeMatrix(), FakeQQ(), persona_clients={"fish": Fish()})
        again._rooms, again._labels, again._incoming = relay._rooms, relay._labels, relay._incoming
        again._claim_pending(idle=0)
        await work(again)
        await release(again, 2)
        assert said(again) == ["one", "two"]
    asyncio.run(go())


def test_the_posts_missed_before_are_found_once(relay, capsys):
    async def go():
        start = "2020-01-01T00:00:00+09:00"
        await hear(relay, by_agent("$sent", "arrived"))
        history = [edit("$2", "after"), by_agent("$2", "before"), post("$x", "of a member", sender="@alice:example.org"), by_agent("$sent", "arrived"), by_agent("$1", "one", ago=5000)]

        class History(FakeMatrix):
            async def resolve_alias(self, alias):
                return ROOM

            async def iter_history(self, room_id, user_id):
                for event in history:
                    yield event
        await backfill.keep_missed(relay.cfg, relay.store, History(), start, dry_run=True)
        assert waits(relay) == []
        await backfill.keep_missed(relay.cfg, relay.store, History(), start)
        await backfill.keep_missed(relay.cfg, relay.store, History(), start)
        assert [(event["event_id"], event["content"]["body"]) for event in relay.store.waiting((FISH,))] == [("$1", "one"), ("$2", "after")]
        assert "io.github.mkpoli.fish_say.relay" in relay.store.waiting_event("$2")["content"]
    asyncio.run(go())


def test_a_refused_sign_in_is_not_tried_again_for_a_while(monkeypatch):
    answers, now = [{"code": 100007, "message": "appid invalid"}, {"access_token": "T", "expires_in": "7200"}], [1000.0]
    asked = []

    class Answer:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

        async def json(self, content_type=None):
            return answers[len(asked) - 1]

    class Session:
        def post(self, url, **_):
            asked.append(url)
            return Answer()
    monkeypatch.setattr("qq_bridge.qq.time.monotonic", lambda: now[0])

    async def go():
        client = QQClient(QQConfig(app_id="a", app_secret="s", group="G", incoming="#in"), Session())
        for _ in range(3):
            with pytest.raises(QQSignInError):
                await client.access_token(force=True)
        assert len(asked) == 1 and client.refused
        now[0] += SIGN_IN_PAUSE + 1
        assert await client.access_token() == "T" and not client.refused
    asyncio.run(go())
