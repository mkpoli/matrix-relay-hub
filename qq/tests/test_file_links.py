import asyncio
import gzip
from dataclasses import replace
from types import SimpleNamespace

import aiohttp
import pytest
from aiohttp import web

from qq_bridge import refusal
from qq_bridge.fit import QQ_FILE, TOO_LARGE, UNAVAILABLE, UNREADABLE, Prepared
from qq_bridge.matrix import AppService, MatrixClient
from qq_bridge.qq import QQError
from qq_bridge.store import Store

from test_relay import ROOM, FakeQQ, _run_media, make_relay

FILE = {"msgtype": "m.file", "body": "越南岱族漢岱音系研究.caj", "url": "mxc://example.org/abc", "info": {"size": 8_400_000}}


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "state.sqlite3")


@pytest.mark.parametrize("language, line", [
    ("en", "[file “越南岱族漢岱音系研究.caj” (CAJ, 8.4 MB): not accepted by QQ]\nDownload (for 7 days): https://x/t"),
    ("zh", "[文件「越南岱族漢岱音系研究.caj」（CAJ，8.4 MB）：QQ沒有接收]\n下載（7天內有效）：https://x/t"),
    ("ja", "[ファイル「越南岱族漢岱音系研究.caj」（CAJ，8.4 MB）：QQが受け付けませんでした]\nダウンロード（7日間有効）：https://x/t"),
    ("ko", "[파일 “越南岱族漢岱音系研究.caj” (CAJ, 8.4 MB): QQ에서 받지 않았습니다]\n다운로드(7일간 유효): https://x/t"),
    ("vi", "[tệp “越南岱族漢岱音系研究.caj” (CAJ, 8.4 MB): QQ không nhận]\nTải về (trong 7 ngày): https://x/t"),
])
def test_the_line_names_the_file_in_the_language_of_the_room(language, line):
    assert refusal.notice(FILE, UNREADABLE, language, "https://x/t") == line


def test_the_line_says_only_what_is_known():
    assert refusal.notice({"msgtype": "m.image", "body": "look at this"}, TOO_LARGE) == "[image too large for QQ]"
    assert refusal.notice({"msgtype": "m.image"}, UNAVAILABLE, "zh") == "[圖片原文件取不到]"
    named = refusal.notice({"msgtype": "m.file", "filename": "a\n" + "b" * 300 + ".pdf"}, UNREADABLE)
    assert "\n" not in named and "….pdf” (PDF)" in named and len(named) < 160


@pytest.mark.parametrize("language", refusal.LANGUAGES)
def test_every_language_has_every_reason(language):
    assert set(refusal._REASONS[language]) == set(refusal._REASONS["en"])


def test_a_link_stays_the_same_and_ends(store, monkeypatch):
    token = store.link_file("$a", "mxc://example.org/abc", "a.pdf", 7)
    assert len(token) == 32 and store.link_file("$a", "mxc://example.org/abc", "a.pdf", 7) == token
    assert store.link_file("$b", "mxc://example.org/abc", "a.pdf", 7) != token
    assert store.linked_file(token)["filename"] == "a.pdf"
    store.supersede("$a", "edited")
    assert store.linked_file(token)
    store.supersede("$a", "redacted")
    assert store.linked_file(token) is None and store.linked_file("x") is None
    other = store.link_file("$c", "mxc://example.org/d", "a.pdf", 7)
    monkeypatch.setattr("qq_bridge.store.time.time", lambda: 4_000_000_000)
    assert store.linked_file(other) is None


def test_the_file_is_served_to_whoever_has_the_address(store):
    async def scenario():
        async def media(request):
            assert request.headers["Authorization"] == "Bearer as-token"
            if request.match_info["media"] == "packed":
                packed = web.Response(body=gzip.compress(b"text" * 5000), headers={"Content-Encoding": "gzip"})
                return packed
            return web.Response(body=b"PDF" * 50_000, content_type="text/html")

        home = web.Application()
        home.router.add_get("/_matrix/client/v1/media/download/{server}/{media}", media)
        runner = web.AppRunner(home)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        base = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"
        async with aiohttp.ClientSession() as session:
            cfg = SimpleNamespace(homeserver=base, as_token="as-token", hs_token="hs", file_links="https://x/qq-files", listen_host="127.0.0.1", listen_port=0)
            service = AppService(cfg, store, asyncio.Queue(), MatrixClient(cfg, session))
            await service.start()
            address = f"http://127.0.0.1:{service.runner.addresses[0][1]}/qq-files/"
            token = store.link_file("$a", "mxc://example.org/abc", '越"南.html', 7)
            async with session.get(address + token) as answer:
                assert answer.status == 200 and await answer.read() == b"PDF" * 50_000
                assert answer.headers["Content-Type"] == "application/octet-stream"
                assert answer.headers["Content-Disposition"] == "attachment; filename*=UTF-8''%E8%B6%8A%22%E5%8D%97.html"
                assert answer.headers["X-Robots-Tag"].startswith("noindex") and answer.headers["X-Content-Type-Options"] == "nosniff"
            async with session.get(address + "nothing") as answer:
                assert answer.status == 404
            packed = store.link_file("$b", "mxc://example.org/packed", "a.txt", 7)
            async with session.get(address + packed) as answer:
                assert await answer.read() == b"text" * 5000
            service._serving = 4
            async with session.get(address + token) as answer:
                assert answer.status == 503
            await service.stop()
        await runner.cleanup()

    asyncio.run(scenario())


def test_without_an_address_nothing_is_served(store):
    async def scenario():
        cfg = SimpleNamespace(hs_token="hs", file_links="", listen_host="127.0.0.1", listen_port=0)
        service = AppService(cfg, store, asyncio.Queue(), object())
        await service.start()
        address = f"http://127.0.0.1:{service.runner.addresses[0][1]}/qq-files/x"
        async with aiohttp.ClientSession() as session, session.get(address) as answer:
            assert answer.status == 404
        await service.stop()

    asyncio.run(scenario())


class RefusingQQ(FakeQQ):
    """QQ that refuses every upload for good."""

    async def upload_group_media(self, group, data, filename, file_type):
        raise QQError(850099, "refused", status=400)


def run_file(tmp_path, content, result=None):
    qq = RefusingQQ()
    relay, store = make_relay(tmp_path, qq)
    relay.cfg = replace(relay.cfg, matrix=replace(relay.cfg.matrix, file_links="https://x/qq-files"))
    relay._languages = {ROOM: "zh"}
    _run_media(relay, content, result or Prepared(b"x", "a.pdf", QQ_FILE))
    return qq, store


def test_a_file_refused_for_good_is_named_with_its_link(tmp_path):
    qq, store = run_file(tmp_path, FILE)
    [(_, line, _)] = qq.sent
    head, _, link = line.partition("\n")
    assert head.endswith("[文件「越南岱族漢岱音系研究.caj」（CAJ，8.4 MB）：QQ沒有接收]")
    assert store.linked_file(link.rpartition("/")[2])["mxc"] == FILE["url"]


@pytest.mark.parametrize("content, result", [
    ({"msgtype": "m.file", "filename": "a.pdf", "file": {"url": "mxc://example.org/secret", "key": {}}}, None),
    ({"msgtype": "m.file", "filename": "a.pdf", "url": "mxc://broken"}, None),
    ({"msgtype": "m.file", "filename": "a.pdf", "url": "mxc://example.org/gone"}, UNAVAILABLE),
])
def test_no_link_where_none_would_work(tmp_path, content, result):
    qq, store = run_file(tmp_path, content, result)
    [(_, line, _)] = qq.sent
    assert "a.pdf" in line and "http" not in line
    assert store.conn.execute("SELECT COUNT(*) FROM file_links").fetchone()[0] == 0
