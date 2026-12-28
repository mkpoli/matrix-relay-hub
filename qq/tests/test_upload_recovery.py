"""Offline coverage for persistent QQ large-file upload failures."""

import asyncio

import pytest

from qq_bridge.fit import Prepared, QQ_FILE
from qq_bridge.formatting import chunk
from qq_bridge.qq import DIRECT_UPLOAD_LIMIT, QQClient, QQError
from qq_bridge.relay import PENDING_ATTEMPTS, Relay
from test_relay import FakeMatrix, FakeQQ, ROOM, _pending, _run_media_loops, make_relay


class UploadFailingQQ(FakeQQ):
    async def upload_group_media(self, group, data, filename, file_type):
        self.uploads.append((group, filename, file_type))
        raise QQError(850012, "large file upload bdh need retry", status=400)


def file_event(index=0):
    return {
        "room_id": ROOM,
        "sender": "@alice:example.org",
        "type": "m.room.message",
        "event_id": f"$upload-{index}",
        "content": {
            "msgtype": "m.file",
            "body": "paper.pdf",
            "filename": "paper.pdf",
            "url": "mxc://example.org/private-media",
            "info": {"mimetype": "application/pdf"},
        },
    }


def fake_preparation(relay):
    async def prepare(job):
        return Prepared(b"file", "paper.pdf", QQ_FILE)

    async def limits(group):
        return True

    relay._prepare_media = prepare
    relay._wait_limits = limits


async def drain(relay):
    await _run_media_loops(
        relay, lambda: relay.incoming.empty() and not relay._outstanding
    )
    assert relay.incoming.empty()
    assert not relay._outstanding


def test_four_persistent_upload_failures_use_safe_notices_instead_of_abandonment(tmp_path):
    qq = UploadFailingQQ()
    relay, store = make_relay(tmp_path, qq)
    fake_preparation(relay)
    events = [file_event(i) for i in range(4)]
    seqs = store.accept_transaction("files", events)

    async def go():
        for item in zip(seqs, events):
            relay.incoming.put_nowait(item)
        await drain(relay)
        for _ in range(PENDING_ATTEMPTS + 1):
            relay._claim_pending(idle=0)
            await drain(relay)

    asyncio.run(go())
    assert (len(qq.uploads), store.dropped_pending, len(qq.sent)) == (4, 0, 4)
    assert qq.sent == [("G", "[M] Alice: [file “paper.pdf” (PDF): not accepted by QQ]", None)] * 4
    assert qq.media == []
    assert relay.matrix.uploaded == []
    assert not _pending(store)
    assert all(store.media_progress(ev["event_id"])["done"] for ev in events)
    store.close()


@pytest.mark.parametrize("as_persona", [False, True])
def test_upload_fallback_resumes_partial_caption_after_restart(tmp_path, as_persona):
    from dataclasses import replace
    from qq_bridge.config import PersonaConfig

    class TextFailingQQ(UploadFailingQQ):
        fail_text = True

        async def send_group_text(self, *args, **kwargs):
            if self.fail_text and len(self.sent) == 1:
                raise QQError(500, "busy", status=500)
            return await super().send_group_text(*args, **kwargs)

    qq = TextFailingQQ()
    relay, store = make_relay(tmp_path, qq)
    primary = FakeQQ() if as_persona else qq
    clients = {"alternate": qq} if as_persona else {}
    group = "G_ALT" if as_persona else "G"
    if as_persona:
        persona = PersonaConfig(name="alternate", matrix_users=("@alice:example.org",), app_id="test",
                                app_secret="fake", group=group, strip_prefix=True)
        relay = Relay(replace(relay.cfg, personas=(persona,)), store, FakeMatrix(), primary, persona_clients=clients)
        relay._labels = {ROOM: "Test"}
        relay._tagged = True
        relay._incoming = "!elsewhere:example.org"
    fake_preparation(relay)
    ev = file_event()
    ev["content"]["body"] = "x" * 2500
    ev["content"]["m.relates_to"] = {"m.in_reply_to": {"event_id": "$orig"}}
    store.add_message("ORIG", group, ROOM, "$orig", "REF", "qq")
    (seq,) = store.accept_transaction("caption", [ev])
    relay.incoming.put_nowait((seq, ev))
    asyncio.run(drain(relay))
    assert _pending(store) == [seq]
    progress = store.media_progress(ev["event_id"])
    assert progress["labels_sent"] == 1
    assert not progress["done"]
    assert qq.sent[0][2] == "REF"

    qq.fail_text = False
    restarted = Relay(relay.cfg, store, FakeMatrix(), primary, persona_clients=clients)
    restarted._tagged = relay._tagged
    restarted._incoming = relay._incoming
    restarted._labels = dict(relay._labels)
    fake_preparation(restarted)
    restarted._claim_pending(idle=0)
    asyncio.run(drain(restarted))
    expected = chunk(("[Test] " if as_persona else "[M] Alice: ") + "x" * 2500 + "\n[file “paper.pdf” (PDF): not accepted by QQ]")
    assert [text for _, text, _ in qq.sent] == expected
    assert all(sent[0] == group for sent in qq.sent)
    if as_persona:
        assert primary.sent == []
    assert not _pending(store)
    assert store.media_progress(ev["event_id"])["done"]
    asyncio.run(restarted.handle_matrix_event(ev))
    assert restarted._queue.empty()
    store.close()


@pytest.mark.parametrize("code", [850027, 40093001, 500, 429])
def test_other_transient_upload_errors_remain_pending(tmp_path, code):
    class OtherErrorQQ(FakeQQ):
        async def upload_group_media(self, *args):
            raise QQError(code, "temporary failure", status=code if code < 600 else 400)

    qq = OtherErrorQQ()
    relay, store = make_relay(tmp_path, qq)
    fake_preparation(relay)
    ev = file_event()
    (seq,) = store.accept_transaction("other-error", [ev])
    relay.incoming.put_nowait((seq, ev))
    asyncio.run(drain(relay))
    assert _pending(store) == [seq]
    assert qq.sent == []
    assert store.media_progress(ev["event_id"]) is None
    store.close()


@pytest.mark.parametrize("after_label", [False, True])
def test_upload_failure_after_attribution_sends_notice_once(tmp_path, after_label):
    class ReencodeQQ(UploadFailingQQ):
        async def upload_group_media(self, *args):
            if after_label and not self.uploads:
                self.uploads.append(args)
                return "FIRST"
            return await super().upload_group_media(*args)

        async def send_group_media(self, *args, **kwargs):
            raise QQError(40034002, "format refused", status=400)

    qq = ReencodeQQ()
    relay, store = make_relay(tmp_path, qq)
    fake_preparation(relay)
    ev = file_event()
    if not after_label:
        store.note_media_progress(ev["event_id"], labels_sent=1, labels_done=True)
        relay._last_sent_event = ev["event_id"]
    (seq,) = store.accept_transaction("attributed", [ev])
    relay.incoming.put_nowait((seq, ev))
    asyncio.run(drain(relay))
    expected = ["[M] Alice:"] if after_label else []
    assert [text for _, text, _ in qq.sent] == expected + ["[file “paper.pdf” (PDF): not accepted by QQ]"]
    assert not _pending(store)
    assert store.media_progress(ev["event_id"])["done"]
    store.close()


def test_redaction_during_failed_upload_suppresses_fallback(tmp_path):
    qq = UploadFailingQQ()
    relay, store = make_relay(tmp_path, qq)
    fake_preparation(relay)
    ev = file_event()
    upload = qq.upload_group_media

    async def redact_then_fail(*args):
        store.supersede(ev["event_id"], "redacted")
        return await upload(*args)

    qq.upload_group_media = redact_then_fail
    (seq,) = store.accept_transaction("redacted", [ev])
    relay.incoming.put_nowait((seq, ev))
    asyncio.run(drain(relay))
    assert len(qq.uploads) == 1
    assert qq.sent == qq.media == []
    assert not _pending(store)
    store.close()


def test_850012_on_message_send_still_retries_delivery(tmp_path, monkeypatch):
    class SendFailingQQ(FakeQQ):
        async def send_group_media(self, *args, **kwargs):
            raise QQError(850012, "busy", status=400)

    qq = SendFailingQQ()
    relay, store = make_relay(tmp_path, qq)
    fake_preparation(relay)
    sleep = asyncio.sleep

    async def no_delay(delay):
        await sleep(0)

    monkeypatch.setattr("qq_bridge.relay.asyncio.sleep", no_delay)
    ev = file_event()
    (seq,) = store.accept_transaction("send-error", [ev])
    relay.incoming.put_nowait((seq, ev))
    asyncio.run(drain(relay))
    assert _pending(store) == [seq]
    assert qq.sent == [("G", "[M] Alice:", None)]
    assert not store.media_progress(ev["event_id"])["done"]
    store.close()


@pytest.mark.parametrize("skip_label", [False, True])
def test_upload_fallback_uses_the_original_persona_and_group(tmp_path, skip_label):
    primary = FakeQQ()
    persona = UploadFailingQQ()
    relay, store = make_relay(tmp_path, primary)
    fake_preparation(relay)
    relay._persona_clients["alternate"] = persona
    relay._last_sent_event = "$upload-0"

    async def go():
        await relay.handle_matrix_event(file_event())
        job = relay._queue.get_nowait()
        relay._images.get_nowait()
        job.update(persona="alternate", group="G_ALT", skip_label=skip_label)
        job["ready"].set_result(Prepared(b"file", "paper.pdf", QQ_FILE))
        await relay._send_media(job)

    asyncio.run(go())
    assert primary.sent == primary.uploads == []
    assert persona.sent == [
        ("G_ALT", ("" if skip_label else "[M] Alice: ") + "[file “paper.pdf” (PDF): not accepted by QQ]", None)
    ]
    assert relay.matrix.uploaded == []
    store.close()


@pytest.mark.parametrize("recover_at", [3, None])
def test_chunked_merge_budget_then_delivery_or_safe_fallback(tmp_path, monkeypatch, recover_at):
    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    fake_preparation(relay)
    data = b"x" * (DIRECT_UPLOAD_LIMIT + 1)
    client = QQClient(relay.cfg.qq, object())
    calls = []
    delays = []

    async def request(method, path, **kwargs):
        calls.append(path.rsplit("/", 1)[-1])
        assert "url" not in kwargs["json"]
        if calls[-1] == "upload_prepare":
            return {"upload_id": "U", "skip_upload": True}
        assert calls[-1] == "files"
        assert kwargs["json"]["srv_send_msg"] is False
        if recover_at and calls.count("files") == recover_at:
            return {"file_info": "RECOVERED"}
        raise QQError(850012, "large file upload bdh need retry", status=400)

    async def sleep(delay):
        delays.append(delay)

    client.request = request
    qq.upload_group_media = client.upload_group_media
    monkeypatch.setattr("qq_bridge.qq.asyncio.sleep", sleep)

    async def go():
        await relay.handle_matrix_event(file_event())
        job = relay._queue.get_nowait()
        relay._images.get_nowait()
        job["ready"].set_result(Prepared(data, "paper.pdf", QQ_FILE))
        await relay._send_media(job)

    asyncio.run(go())
    budget = [["upload_prepare"] + ["files"] * n for n in ([recover_at] if recover_at else [5, 5])]
    assert calls == sum(budget, [])
    assert delays == ([1.0, 2.0] if recover_at else [1.0, 2.0, 4.0, 8.0, 5.0, 1.0, 2.0, 4.0, 8.0])
    assert qq.sent == [("G", "[M] Alice:" if recover_at else "[M] Alice: [file “paper.pdf” (PDF): not accepted by QQ]", None)]
    assert qq.media == ([("G", "RECOVERED")] if recover_at else [])
    assert store.media_progress("$upload-0")["done"]
    store.close()


def test_a_sticker_is_offered_once_more(tmp_path, monkeypatch):
    monkeypatch.setattr("qq_bridge.relay.STICKER_RETRY_PAUSE", 0)

    class BusyOnce(FakeQQ):
        tries = 0

        async def upload_group_media(self, *args, **kwargs):
            self.tries += 1
            if self.tries == 1:
                raise QQError(850012, "busy", status=400)
            return await super().upload_group_media(*args, **kwargs)

    qq = BusyOnce()
    relay, store = make_relay(tmp_path, qq)

    async def go():
        relay._enqueue_media({"kind": "media", "group": "G", "room": ROOM, "event_id": "$s", "sender": "@discord_9:example.org",
                              "content": {"msgtype": "m.image", "body": "sipping tea", "url": "mxc://x/y"}, "sticker": True})
        job = relay._queue.get_nowait()
        relay._images.get_nowait()
        job["ready"].set_result(Prepared(b"x", "s.png", 1))
        await relay._send_media(job)

    asyncio.run(go())
    assert qq.tries == 2 and not any("sipping" in str(sent) for sent in qq.sent)
    store.close()
