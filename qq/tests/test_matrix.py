"""Matrix transaction handling in the application service."""

import asyncio
import json
from types import SimpleNamespace

from qq_bridge.matrix import AppService
from qq_bridge.store import Store


class FakeRequest:
    def __init__(self, body, txn_id="txn"):
        self.headers = {"Authorization": "Bearer hs-token"}
        self.query = {}
        self.match_info = {"txn_id": txn_id}
        self.body = body

    async def json(self):
        if isinstance(self.body, Exception):
            raise self.body
        return self.body


def build(tmp_path, queue):
    store = Store(tmp_path / "state.sqlite3")
    service = AppService(SimpleNamespace(hs_token="hs-token"), store, queue)
    return service, store


def test_malformed_body_leaves_transaction_unconsumed(tmp_path):
    queue = asyncio.Queue()
    service, store = build(tmp_path, queue)
    bad = asyncio.run(
        service.transaction(FakeRequest(json.JSONDecodeError("bad", "", 0)))
    )
    retry = asyncio.run(
        service.transaction(FakeRequest({"events": [{"event_id": "$e"}]}))
    )
    assert bad.status == 400
    assert retry.status == 200
    assert queue.qsize() == 1
    store.close()


def test_invalid_events_field_is_rejected_without_consuming(tmp_path):
    queue = asyncio.Queue()
    service, store = build(tmp_path, queue)
    for body in ([], {"events": "no"}, {"events": [42]}):
        response = asyncio.run(service.transaction(FakeRequest(body)))
        assert response.status == 400
    retry = asyncio.run(
        service.transaction(FakeRequest({"events": [{"event_id": "$e"}]}))
    )
    assert retry.status == 200
    assert queue.qsize() == 1
    store.close()


def test_replayed_transaction_is_queued_once(tmp_path):
    queue = asyncio.Queue()
    service, store = build(tmp_path, queue)
    body = {"events": [{"event_id": "$e"}]}
    first = asyncio.run(service.transaction(FakeRequest(body)))
    second = asyncio.run(service.transaction(FakeRequest(body)))
    assert (first.status, second.status) == (200, 200)
    assert queue.qsize() == 1
    store.close()


class FakeContent:
    def __init__(self, pieces):
        self.pieces = pieces

    async def iter_chunked(self, size):
        for piece in self.pieces:
            yield piece


class FakeResponse:
    def __init__(self, pieces, content_length=None):
        self.content = FakeContent(pieces)
        self.content_length = content_length

    async def read(self):
        return b"".join(self.content.pieces)


def test_download_cap_stops_reading_past_the_limit():
    import pytest
    from qq_bridge.matrix import MediaTooLarge, _read_capped

    assert asyncio.run(_read_capped(FakeResponse([b"ab", b"cd"]), 4)) == b"abcd"
    with pytest.raises(MediaTooLarge):
        asyncio.run(_read_capped(FakeResponse([b"ab", b"cd", b"e"]), 4))
    with pytest.raises(MediaTooLarge):
        asyncio.run(_read_capped(FakeResponse([], content_length=5), 4))


def test_matrix_client_joined_members():
    from qq_bridge.matrix import MatrixClient, MatrixError

    calls = []

    class FakeMatrixClient(MatrixClient):
        def __init__(self, result):
            self._result = result

        async def request(self, method, path, **kwargs):
            calls.append((method, path))
            if isinstance(self._result, Exception):
                raise self._result
            return self._result

    client = FakeMatrixClient(
        {"joined": {"@discord_444:example.org": {"display_name": "小隹"}}}
    )
    assert asyncio.run(client.joined_members("!room:example.org")) == {
        "@discord_444:example.org": {"display_name": "小隹"}
    }
    assert calls == [
        ("GET", "/_matrix/client/v3/rooms/%21room%3Aexample.org/joined_members")
    ]

    forbidden = FakeMatrixClient(MatrixError(403, "forbidden"))
    assert asyncio.run(forbidden.joined_members("!room:example.org")) == {}


def test_read_capped_spooled_rolls_to_disk_and_enforces_cap():
    import pytest
    from qq_bridge.matrix import MediaTooLarge, _read_capped_spooled

    spool, total, head = asyncio.run(
        _read_capped_spooled(
            FakeResponse([b"%PDF-1.7\n", b"0123456789", b"abcdef"]),
            64,
            spool_threshold=4,
        )
    )
    try:
        assert spool._rolled is True
        assert total == 25
        assert head == b"%PDF-1.7\n0123456"
        assert spool.read() == b"%PDF-1.7\n0123456789abcdef"
    finally:
        spool.close()

    with pytest.raises(MediaTooLarge):
        asyncio.run(
            _read_capped_spooled(
                FakeResponse([b"ab", b"cd", b"e"]),
                4,
                spool_threshold=2,
            )
        )
    with pytest.raises(MediaTooLarge):
        asyncio.run(
            _read_capped_spooled(
                FakeResponse([], content_length=5),
                4,
                spool_threshold=2,
            )
        )


def test_matrix_client_upload_streams_file_object_with_content_length():
    import tempfile
    import aiohttp
    from aiohttp import web
    from aiohttp.test_utils import TestServer
    from qq_bridge.config import MatrixConfig
    from qq_bridge.matrix import MatrixClient

    payload = b"%PDF-1.7\n" + b"x" * 100_000
    seen: dict = {}

    async def handle_upload(request: web.Request) -> web.Response:
        seen["content_length"] = request.headers.get("Content-Length")
        seen["content_type"] = request.headers.get("Content-Type")
        seen["filename"] = request.query.get("filename")
        seen["user_id"] = request.query.get("user_id")
        seen["body"] = await request.read()
        return web.json_response({"content_uri": "mxc://example.org/streamed"})

    async def go() -> str:
        app = web.Application()
        app.router.add_post("/_matrix/media/v3/upload", handle_upload)
        async with TestServer(app) as server, aiohttp.ClientSession() as session:
            cfg = MatrixConfig(
                homeserver=str(server.make_url("")).rstrip("/"),
                domain="example.org",
                as_token="as-tok",
                hs_token="hs-tok",
                bot_mxid="@qqbot:example.org",
            )
            client = MatrixClient(cfg, session)
            with tempfile.SpooledTemporaryFile(max_size=4) as spool:
                spool.write(payload)
                spool.seek(0)
                assert spool._rolled is True
                return await client.upload(
                    spool,
                    "application/pdf",
                    "book.pdf",
                    "@qq_1:example.org",
                    content_length=len(payload),
                )

    mxc = asyncio.run(go())
    assert mxc == "mxc://example.org/streamed"
    assert seen["content_length"] == str(len(payload))
    assert seen["content_type"] == "application/pdf"
    assert seen["filename"] == "book.pdf"
    assert seen["user_id"] == "@qq_1:example.org"
    assert seen["body"] == payload


def test_read_capped_spooled_closes_spool_on_cancellation(monkeypatch):
    import io
    import tempfile
    from qq_bridge.matrix import _read_capped_spooled

    async def go() -> bool:
        waiting = asyncio.Event()

        class HangingContent:
            async def iter_chunked(self, size: int):
                yield b"ab"
                waiting.set()
                await asyncio.Event().wait()

        class HangingResp:
            content_length = None
            content = HangingContent()

        spool = io.BytesIO()
        monkeypatch.setattr(tempfile, "SpooledTemporaryFile", lambda **kwargs: spool)
        task = asyncio.create_task(_read_capped_spooled(HangingResp(), 100, spool_threshold=4))
        await waiting.wait()
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        return spool.closed

    assert asyncio.run(go()) is True


def test_read_capped_spooled_waits_for_worker_write_before_closing_on_cancel(monkeypatch):
    import tempfile
    import threading
    from qq_bridge.matrix import _read_capped_spooled

    entered = threading.Event()
    release = threading.Event()
    events: list[str] = []

    class SlowSpool:
        closed = False

        def write(self, data: bytes) -> int:
            events.append("write_start")
            entered.set()
            release.wait(timeout=2)
            events.append("write_end")
            return len(data)

        def seek(self, pos: int) -> int:
            return 0

        def close(self) -> None:
            events.append("close")
            self.closed = True

    class OneBigChunkResp:
        content_length = None

        async def read(self) -> bytes:
            return b"0123456789"

    async def go() -> SlowSpool:
        spool = SlowSpool()
        monkeypatch.setattr(tempfile, "SpooledTemporaryFile", lambda **kwargs: spool)
        task = asyncio.create_task(_read_capped_spooled(OneBigChunkResp(), 100, spool_threshold=4))
        while not entered.is_set():
            await asyncio.sleep(0.01)
        task.cancel()
        await asyncio.sleep(0.02)
        assert spool.closed is False
        release.set()
        try:
            await task
        except asyncio.CancelledError:
            pass
        return spool

    spool = asyncio.run(go())
    assert spool.closed is True
    assert events == ["write_start", "write_end", "close"]


def test_matrix_client_send_sticker():
    from qq_bridge.matrix import MatrixClient

    calls = []

    class FakeMatrixClient(MatrixClient):
        def __init__(self):
            pass

        async def request(self, method, path, **kwargs):
            calls.append((method, path, kwargs))
            return {"event_id": "$sticker1"}

    client = FakeMatrixClient()
    payload = {
        "body": "[拜谢]",
        "url": "mxc://example.org/face297",
        "info": {"mimetype": "image/gif", "w": 128, "h": 128, "size": 1234},
    }
    event_id = asyncio.run(
        client.send_sticker("!room:example.org", "@qq_u:example.org", payload)
    )
    assert event_id == "$sticker1"
    assert len(calls) == 1
    method, path, kwargs = calls[0]
    assert method == "PUT"
    assert path.startswith("/_matrix/client/v3/rooms/%21room%3Aexample.org/send/m.sticker/")
    assert kwargs == {"user_id": "@qq_u:example.org", "json_body": payload}
