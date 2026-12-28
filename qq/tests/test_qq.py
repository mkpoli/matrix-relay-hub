import asyncio
import base64
import hashlib

import pytest

from qq_bridge.config import QQConfig
from qq_bridge.qq import DIRECT_UPLOAD_LIMIT, MD5_10M_BYTES, QQClient, QQError


def _client():
    return QQClient(QQConfig(app_id="", app_secret="", group="G", incoming="#in"), object())


def test_group_text_carries_a_passive_reply():
    client = _client()
    calls = []

    async def request(method, path, **kwargs):
        calls.append((method, path, kwargs))
        return {}

    client.request = request
    asyncio.run(
        client.send_group_text(
            "G", "hello", msg_id="Q7", msg_seq=2
        )
    )
    payload = calls[0][2]["json"]
    assert payload["msg_id"] == "Q7"
    assert payload["msg_seq"] == 2
    assert payload["content"] == "hello"


def test_group_media_carries_a_passive_reply():
    client = _client()
    calls = []

    async def request(method, path, **kwargs):
        calls.append((method, path, kwargs))
        return {}

    client.request = request
    asyncio.run(
        client.send_group_media("G", "FILE", msg_id="Q7", msg_seq=4)
    )
    payload = calls[0][2]["json"]
    assert payload["msg_id"] == "Q7"
    assert payload["msg_seq"] == 4
    assert payload["media"] == {"file_info": "FILE"}
    assert "content" not in payload


def test_group_media_carries_content_when_given():
    client = _client()
    calls = []

    async def request(method, path, **kwargs):
        calls.append((method, path, kwargs))
        return {}

    client.request = request
    asyncio.run(client.send_group_media("G", "FILE", content="[D] Alice:"))
    payload = calls[0][2]["json"]
    assert payload == {
        "msg_type": 7,
        "media": {"file_info": "FILE"},
        "content": "[D] Alice:",
    }


def test_group_media_carries_reference_when_given():
    client = _client()
    calls = []

    async def request(method, path, **kwargs):
        calls.append((method, path, kwargs))
        return {}

    client.request = request
    asyncio.run(
        client.send_group_media(
            "G", "FILE", content="[D] mkpoli → ItMarki:", reference="REF1"
        )
    )
    payload = calls[0][2]["json"]
    assert payload == {
        "msg_type": 7,
        "media": {"file_info": "FILE"},
        "content": "[D] mkpoli → ItMarki:",
        "message_reference": {"message_id": "REF1"},
    }


def test_group_text_without_a_reply_has_no_passive_fields():
    client = _client()
    calls = []

    async def request(method, path, **kwargs):
        calls.append((method, path, kwargs))
        return {}

    client.request = request
    asyncio.run(client.send_group_text("G", "hello"))
    payload = calls[0][2]["json"]
    assert "msg_id" not in payload
    assert "msg_seq" not in payload


def test_gateway_closes_zombie_ws_on_missed_ack_and_handles_resume_and_server_ping():
    import json
    from types import SimpleNamespace
    import aiohttp

    class FakeWS:
        def __init__(self, script, *, auto_ack: bool = False):
            self.sent = []
            self.closed = False
            self._queue: asyncio.Queue = asyncio.Queue()
            self._script = list(script)
            self._auto_ack = auto_ack
            self.heartbeats_acked = 0
            self.two_heartbeats = asyncio.Event()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def receive_json(self, timeout=None):
            return self._script.pop(0)

        async def send_json(self, payload):
            self.sent.append(payload)
            if payload.get("op") in (2, 6):
                for item in self._script:
                    self._queue.put_nowait(item)
                self._script.clear()
            elif payload.get("op") == 1 and self._auto_ack:
                self.heartbeats_acked += 1
                self._queue.put_nowait(text_msg({"op": 11, "d": None}))
                if self.heartbeats_acked >= 2:
                    self.two_heartbeats.set()

        async def close(self):
            if not self.closed:
                self.closed = True
                self._queue.put_nowait(SimpleNamespace(type=aiohttp.WSMsgType.CLOSED, data=""))

        def __aiter__(self):
            return self

        async def __anext__(self):
            item = await self._queue.get()
            if item.type == aiohttp.WSMsgType.CLOSED:
                raise StopAsyncIteration
            return item

    def text_msg(obj):
        return SimpleNamespace(type=aiohttp.WSMsgType.TEXT, data=json.dumps(obj))

    # First connection: READY (s=1), server-initiated op:1 (must reply with d=1),
    # one normal event (s=2), then periodic op:1 (d=2) with NO op:11 ACK -> zombie close.
    ws1 = FakeWS(
        [
            {"op": 10, "d": {"heartbeat_interval": 30}},
            text_msg({"op": 0, "s": 1, "t": "READY", "d": {"session_id": "S1", "user": {"username": "Bot", "id": "1"}}}),
            text_msg({"op": 1, "d": None}),
            text_msg({"op": 0, "s": 2, "t": "GROUP_MESSAGE_CREATE", "d": {"id": "M1"}}),
        ]
    )
    # Second connection: RESUMED (must not be dispatched to handler), auto-ACKs
    # outbound heartbeats and stays open across multiple heartbeat intervals.
    ws2 = FakeWS(
        [
            {"op": 10, "d": {"heartbeat_interval": 30}},
            text_msg({"op": 0, "s": 3, "t": "RESUMED", "d": {}}),
        ],
        auto_ack=True,
    )

    sockets = [ws1, ws2]
    connect_calls = 0

    class FakeSession:
        def ws_connect(self, url, **kwargs):
            nonlocal connect_calls
            connect_calls += 1
            return sockets.pop(0)

    client = QQClient(QQConfig(app_id="a", app_secret="s", group="G", incoming="#in"), FakeSession())

    async def fake_token(force=False):
        return "TOK"

    async def fake_gw():
        return "wss://example.invalid/ws"

    client.access_token = fake_token
    client.gateway_url = fake_gw

    received = []

    async def handler(event_type, data):
        received.append((event_type, data))

    async def run_test():
        task = asyncio.create_task(client.run(handler))
        await asyncio.wait_for(ws2.two_heartbeats.wait(), timeout=2.0)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        await client.close()

    asyncio.run(run_test())
    assert connect_calls == 2
    assert ws1.closed is True
    assert ws2.closed is False
    # First connection sent identify (op 2), server-ping reply (d=1), then periodic heartbeat (d=2).
    assert ws1.sent[0]["op"] == 2
    heartbeats_ws1 = [msg for msg in ws1.sent if msg["op"] == 1]
    assert heartbeats_ws1 == [{"op": 1, "d": 1}, {"op": 1, "d": 2}]
    # Second connection resumed session S1 at seq 2 and survived multiple ACKed heartbeats.
    assert ws2.sent[0] == {"op": 6, "d": {"token": "QQBot TOK", "session_id": "S1", "seq": 2}}
    assert ws2.heartbeats_acked >= 2
    # RESUMED was handled internally; only GROUP_MESSAGE_CREATE reached handler.
    assert received == [("GROUP_MESSAGE_CREATE", {"id": "M1"})]


def test_upload_group_media_uses_direct_upload_within_limit():
    client = _client()
    calls = []

    async def request(method, path, **kwargs):
        calls.append((method, path, kwargs))
        return {"file_info": "DIRECT_INFO"}

    client.request = request
    info = asyncio.run(client.upload_group_media("G", b"hello", "a.pdf", 4))
    assert info == "DIRECT_INFO"
    assert len(calls) == 1
    assert calls[0][0] == "POST"
    assert calls[0][1] == "/v2/groups/G/files"
    assert calls[0][2]["json"]["file_name"] == "a.pdf"
    assert calls[0][2]["json"]["file_type"] == 4
    assert "file_data" in calls[0][2]["json"]


@pytest.mark.parametrize("file_type", [1, 2])
def test_pictures_and_videos_above_direct_limit_upload_directly(file_type):
    data = b"V" * (DIRECT_UPLOAD_LIMIT + 1024)
    client = QQClient(
        QQConfig(app_id="", app_secret="", group="G", incoming="#in"), object()
    )
    calls = []

    async def request(method, path, **kwargs):
        calls.append((path, kwargs["json"]))
        return {"file_info": "DIRECT_INFO"}

    client.request = request
    info = asyncio.run(client.upload_group_media("G", data, "clip", file_type))
    assert info == "DIRECT_INFO"
    assert [path for path, _ in calls] == ["/v2/groups/G/files"]
    assert calls[0][1]["file_type"] == file_type
    assert base64.b64decode(calls[0][1]["file_data"]) == data


def test_upload_group_media_uses_chunked_upload_above_direct_limit():
    # Use a payload > MD5_10M_BYTES so md5_10m differs from full md5.
    data = b"A" * 5_000_000 + b"B" * 5_002_432 + b"C" * 200_000
    assert len(data) > DIRECT_UPLOAD_LIMIT
    assert len(data) > MD5_10M_BYTES

    puts = []

    class FakePutResponse:
        status = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def text(self):
            return ""

    class FakeSession:
        def put(self, url, *, data, timeout):
            puts.append((url, data))
            return FakePutResponse()

    client = QQClient(
        QQConfig(app_id="", app_secret="", group="G", incoming="#in"), FakeSession()
    )
    calls = []

    async def request(method, path, **kwargs):
        calls.append((method, path, kwargs))
        if path.endswith("/upload_prepare"):
            return {
                "upload_id": "U123",
                "block_size": "5000000",
                "parts": [
                    {"index": 1, "presigned_url": "https://cos.example/p0"},
                    {"index": 2, "presigned_url": "https://cos.example/p1"},
                    {"index": 3, "presigned_url": "https://cos.example/p2"},
                ],
            }
        if path.endswith("/upload_part_finish"):
            return {}
        if path.endswith("/files"):
            return {"file_info": "CHUNKED_INFO"}
        raise AssertionError(f"unexpected path: {path}")

    client.request = request
    info = asyncio.run(client.upload_group_media("G", data, "archive.pdf", 4))
    assert info == "CHUNKED_INFO"

    # 1 prepare + 3 part_finish + 1 merge
    assert [path for _, path, _ in calls] == [
        "/v2/groups/G/upload_prepare",
        "/v2/groups/G/upload_part_finish",
        "/v2/groups/G/upload_part_finish",
        "/v2/groups/G/upload_part_finish",
        "/v2/groups/G/files",
    ]
    prep_body = calls[0][2]["json"]
    assert prep_body == {
        "file_type": 4,
        "file_size": str(len(data)),
        "file_name": "archive.pdf",
        "md5": hashlib.md5(data).hexdigest(),
        "sha1": hashlib.sha1(data).hexdigest(),
        "md5_10m": hashlib.md5(data[:MD5_10M_BYTES]).hexdigest(),
    }
    assert prep_body["md5"] != prep_body["md5_10m"]

    assert [url for url, _ in puts] == [
        "https://cos.example/p0",
        "https://cos.example/p1",
        "https://cos.example/p2",
    ]
    assert b"".join(chunk for _, chunk in puts) == data
    assert [len(chunk) for _, chunk in puts] == [5_000_000, 5_000_000, 202_432]

    for idx, (_, chunk) in enumerate(puts):
        assert calls[1 + idx][2]["json"] == {
            "upload_id": "U123",
            "part_index": idx + 1,
            "block_size": str(len(chunk)),
            "md5": hashlib.md5(chunk).hexdigest(),
        }

    assert calls[-1][2]["json"] == {
        "file_type": 4,
        "file_name": "archive.pdf",
        "upload_id": "U123",
        "srv_send_msg": False,
    }


def test_upload_group_media_chunked_handles_instant_upload_and_put_error():
    data = b"Z" * (DIRECT_UPLOAD_LIMIT + 1024)

    class FailPutResponse:
        status = 503

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def text(self):
            return "unavailable"

    class FakeSession:
        def __init__(self):
            self.puts = 0

        def put(self, url, *, data, timeout):
            self.puts += 1
            return FailPutResponse()

    # Case 1: prepare returns file_info directly (instant upload).
    session = FakeSession()
    client = QQClient(
        QQConfig(app_id="", app_secret="", group="G", incoming="#in"), session
    )
    calls = []

    async def instant_request(method, path, **kwargs):
        calls.append(path)
        return {"file_info": "INSTANT_INFO"}

    client.request = instant_request
    assert asyncio.run(client.upload_group_media("G", data, "fast.pdf", 4)) == "INSTANT_INFO"
    assert calls == ["/v2/groups/G/upload_prepare"]
    assert session.puts == 0

    # Case 2: prepare sets skip_upload=True -> merges without PUT.
    calls.clear()

    async def skip_request(method, path, **kwargs):
        calls.append(path)
        if path.endswith("/upload_prepare"):
            return {"upload_id": "U_SKIP", "skip_upload": True, "parts": []}
        return {"file_info": "SKIP_INFO"}

    client.request = skip_request
    assert asyncio.run(client.upload_group_media("G", data, "skip.pdf", 4)) == "SKIP_INFO"
    assert calls == ["/v2/groups/G/upload_prepare", "/v2/groups/G/files"]
    assert session.puts == 0

    # Case 3: COS PUT 503 raises transient QQError(status=503).
    async def put_fail_request(method, path, **kwargs):
        return {
            "upload_id": "U_ERR",
            "block_size": str(len(data)),
            "parts": [{"index": 1, "presigned_url": "https://cos.example/err"}],
        }

    client.request = put_fail_request
    with pytest.raises(QQError) as exc_info:
        asyncio.run(client.upload_group_media("G", data, "err.pdf", 4))
    assert exc_info.value.status == 503
    assert session.puts == 1


def test_upload_part_finish_retries_40093001_and_marks_error_retryable(monkeypatch):
    data = b"R" * (DIRECT_UPLOAD_LIMIT + 1024)

    async def no_sleep(_):
        return None

    monkeypatch.setattr("qq_bridge.qq.asyncio.sleep", no_sleep)

    class OkPutResponse:
        status = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def text(self):
            return ""

    class FakeSession:
        def put(self, url, *, data, timeout):
            return OkPutResponse()

    client = QQClient(
        QQConfig(app_id="", app_secret="", group="G", incoming="#in"), FakeSession()
    )
    finish_attempts = 0

    async def flaky_finish(method, path, **kwargs):
        nonlocal finish_attempts
        if path.endswith("/upload_prepare"):
            return {
                "upload_id": "U_RETRY",
                "block_size": str(len(data)),
                "parts": [{"index": 1, "presigned_url": "https://cos.example/p0"}],
            }
        if path.endswith("/upload_part_finish"):
            finish_attempts += 1
            if finish_attempts < 2:
                raise QQError(40093001, "upload failed, retry", status=400)
            return {}
        return {"file_info": "RECOVERED_INFO"}

    client.request = flaky_finish
    assert (
        asyncio.run(client.upload_group_media("G", data, "flaky.pdf", 4))
        == "RECOVERED_INFO"
    )
    assert finish_attempts == 2

    # Persistent 40093001 propagates as a retryable QQError even with HTTP 400.
    finish_attempts = 0

    async def always_fail_finish(method, path, **kwargs):
        nonlocal finish_attempts
        if path.endswith("/upload_prepare"):
            return {
                "upload_id": "U_FAIL",
                "block_size": str(len(data)),
                "parts": [{"index": 1, "presigned_url": "https://cos.example/p0"}],
            }
        if path.endswith("/upload_part_finish"):
            finish_attempts += 1
            raise QQError(40093001, "upload failed, retry", status=400)
        raise AssertionError("should not merge after failed finish")

    client.request = always_fail_finish
    with pytest.raises(QQError) as exc_info:
        asyncio.run(client.upload_group_media("G", data, "fail.pdf", 4))
    assert finish_attempts == 3
    assert exc_info.value.code == 40093001
    assert exc_info.value.retryable is True


def test_chunked_merge_retries_850012_without_reuploading_chunks(monkeypatch):
    data = b"B" * (DIRECT_UPLOAD_LIMIT + 1024)
    sleeps: list[float] = []

    async def fake_sleep(delay):
        sleeps.append(delay)

    monkeypatch.setattr("qq_bridge.qq.asyncio.sleep", fake_sleep)

    class OkPutResponse:
        status = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def text(self):
            return ""

    class CountingSession:
        def __init__(self):
            self.puts = 0

        def put(self, url, *, data, timeout):
            self.puts += 1
            return OkPutResponse()

    session = CountingSession()
    client = QQClient(
        QQConfig(app_id="", app_secret="", group="G", incoming="#in"), session
    )
    merge_attempts = 0

    async def flaky_merge(method, path, **kwargs):
        nonlocal merge_attempts
        if path.endswith("/upload_prepare"):
            return {
                "upload_id": "U_BDH",
                "block_size": str(len(data)),
                "parts": [{"index": 1, "presigned_url": "https://cos.example/p0"}],
            }
        if path.endswith("/upload_part_finish"):
            return {}
        if path.endswith("/files"):
            merge_attempts += 1
            if merge_attempts < 3:
                raise QQError(850012, "large file upload, bdh need retry", status=400)
            return {"file_info": "BDH_RECOVERED"}
        raise AssertionError(path)

    client.request = flaky_merge
    assert (
        asyncio.run(client.upload_group_media("G", data, "big.pdf", 4))
        == "BDH_RECOVERED"
    )
    assert session.puts == 1
    assert merge_attempts == 3
    assert sleeps == [1.0, 2.0]


class _Put:
    status = 200

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def text(self):
        return ""


class _PutSession:
    def __init__(self):
        self.puts = {}

    def put(self, url, *, data, timeout):
        self.puts[url] = data
        return _Put()


def _chunk_client(parts, merges, block_size=5_000_000):
    """A client whose merges answer in turn: a file_info, or the code of a refusal."""
    session = _PutSession()
    client = QQClient(QQConfig(app_id="", app_secret="", group="G", incoming="#in"), session)
    client.prepared = 0

    async def request(method, path, **kwargs):
        if path.endswith("/upload_prepare"):
            client.prepared += 1
            return {"upload_id": f"U{client.prepared}", "block_size": str(block_size), "parts": parts}
        if path.endswith("/upload_part_finish"):
            return {}
        answer = merges.pop(0) if len(merges) > 1 else merges[0]
        if isinstance(answer, int):
            raise QQError(answer, "bdh need retry", status=400)
        return {"file_info": answer}

    client.request = request
    return client, session


@pytest.mark.parametrize("first", [0, 1])
def test_parts_hold_the_whole_file_in_order_whatever_number_they_start_at(first):
    data = bytes(range(256)) * 32_425  # 8.3 MB, the size of a file that was lost
    parts = [{"index": first + n, "presigned_url": f"https://cos.example/{n}"} for n in (1, 0)]
    client, session = _chunk_client(parts, ["INFO"])
    assert asyncio.run(client.upload_group_media("G", data, "a.caj", 4)) == "INFO"
    assert session.puts["https://cos.example/0"] + session.puts["https://cos.example/1"] == data


@pytest.mark.parametrize("count", [1, 3])
def test_parts_that_do_not_fit_the_file_are_refused_before_the_merge(count):
    data = b"Z" * 8_000_000
    parts = [{"index": n + 1, "presigned_url": f"https://cos.example/{n}"} for n in range(count)]
    client, session = _chunk_client(parts, ["INFO"])
    with pytest.raises(QQError) as caught:
        asyncio.run(client.upload_group_media("G", data, "a.pdf", 4))
    assert caught.value.code == "upload_prepare" and not session.puts


@pytest.mark.parametrize("indexes", [(2, 3), (1, 1), (1, 3)])
def test_parts_with_gaps_or_repeats_are_refused(indexes):
    parts = [{"index": index, "presigned_url": f"https://cos.example/{n}"} for n, index in enumerate(indexes)]
    client, session = _chunk_client(parts, ["INFO"])
    with pytest.raises(QQError):
        asyncio.run(client.upload_group_media("G", b"Z" * 8_000_000, "a.pdf", 4))
    assert not session.puts


def test_a_merge_that_keeps_failing_starts_a_fresh_upload_once(monkeypatch):
    async def no_sleep(delay):
        return None

    monkeypatch.setattr("qq_bridge.qq.asyncio.sleep", no_sleep)
    data = b"Z" * 6_000_000
    parts = [{"index": n + 1, "presigned_url": f"https://cos.example/{n}"} for n in range(2)]
    client, _ = _chunk_client(parts, [850012] * 5 + ["INFO"])
    assert asyncio.run(client.upload_group_media("G", data, "a.pdf", 4)) == "INFO"
    assert client.prepared == 2
    client, _ = _chunk_client(parts, [850012])
    with pytest.raises(QQError):
        asyncio.run(client.upload_group_media("G", data, "a.pdf", 4))
    assert client.prepared == 2
