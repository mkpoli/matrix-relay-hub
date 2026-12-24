import asyncio
import socket

from qq_bridge import og


class _FakeContent:
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks

    async def iter_chunked(self, _size: int):
        for chunk in self._chunks:
            yield chunk


class _FakeResponse:
    def __init__(
        self,
        status: int = 200,
        *,
        headers: dict[str, str] | None = None,
        body: bytes = b"",
        charset: str | None = "utf-8",
        content_length: int | None = None,
    ) -> None:
        self.status = status
        self.headers = headers or {}
        self.charset = charset
        self.content_length = content_length if content_length is not None else len(body)
        self.content = _FakeContent([body] if body else [])

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class _FakeSession:
    def __init__(self, responses: dict[str, _FakeResponse]) -> None:
        self.responses = responses
        self.calls: list[str] = []

    def get(self, url: str, **_kwargs):
        self.calls.append(url)
        return self.responses[url]


def _allow_public_dns(monkeypatch, ip: str = "93.184.216.34") -> None:
    async def fake_resolve(host: str, port: int) -> bool:
        if not og._is_public_host_syntax(host):
            return False
        return og._is_public_ip(og.ipaddress.ip_address(ip))

    monkeypatch.setattr(og, "_resolve_public_host", fake_resolve)


def test_find_extracts_public_urls_and_skips_twitter_and_binaries():
    text = (
        "Check https://mkpo.li/posts/hello, "
        "https://en.wikipedia.org/wiki/Open_Graph_(protocol)! "
        "https://x.com/Alice/status/123 "
        "https://example.org/pic.png "
        "https://mkpo.li/posts/hello#section"
    )
    assert og.find(text) == [
        "https://mkpo.li/posts/hello",
        "https://en.wikipedia.org/wiki/Open_Graph_(protocol)",
    ]


def test_find_includes_twitter_when_skip_twitter_is_false():
    assert og.find("https://x.com/Alice/status/123", skip_twitter=False) == [
        "https://x.com/Alice/status/123"
    ]


def test_find_rejects_private_local_and_credentialed_urls():
    text = (
        "http://localhost:8008/admin "
        "http://127.0.0.1/test "
        "http://10.0.0.5/internal "
        "http://192.168.1.1/router "
        "http://100.64.0.1/tailscale "
        "http://[::1]/v6 "
        "http://[::ffff:127.0.0.1]/mapped "
        "http://synapse:8008/_matrix "
        "https://app.local/foo "
        "https://api.internal/bar "
        "https://user:pass@example.org/secret"
    )
    assert og.find(text) == []


def test_find_honors_allow_and_deny_domains():
    text = "https://docs.mkpo.li/a https://mkpo.li/b https://other.org/c https://skip.mkpo.li/d"
    assert og.find(
        text,
        allow_domains=("mkpo.li",),
        deny_domains=("skip.mkpo.li",),
    ) == ["https://docs.mkpo.li/a", "https://mkpo.li/b"]


def test_parse_reads_og_tags_and_resolves_relative_image():
    html = """
    <html><head>
      <meta property="og:site_name" content="My Project" />
      <meta property="og:title" content="Release v2.0" />
      <meta property="og:description" content="Fast   and\nclean preview." />
      <meta property="og:image" content="/assets/og.png" />
    </head><body><meta property="og:title" content="Ignored" /></body></html>
    """
    card = og.parse(html, "https://proj.example.org/blog/v2")
    assert card == og.Card(
        url="https://proj.example.org/blog/v2",
        title="Release v2.0",
        description="Fast and clean preview.",
        site_name="My Project",
        image="https://proj.example.org/assets/og.png",
    )


def test_parse_falls_back_to_title_and_meta_description():
    html = """
    <html><head>
      <title>Project Docs</title>
      <meta name="description" content="Documentation index" />
    </head></html>
    """
    card = og.parse(html, "https://docs.example.org/")
    assert card == og.Card(
        url="https://docs.example.org/",
        title="Project Docs",
        description="Documentation index",
        site_name="",
        image=None,
    )


def test_parse_ignores_bare_title_without_social_or_description():
    html = "<html><head><title>Sign in</title></head></html>"
    assert og.parse(html, "https://example.org/login") is None


def test_format_card_formats_site_title_description_and_url():
    card = og.Card(
        url="https://www.example.org/post",
        title="Hello World",
        description="A short summary.",
        site_name="Example",
        image=None,
    )
    assert og.format_card(card) == (
        "🔗 Hello World · Example\n▎ A short summary.\nhttps://www.example.org/post"
    )


def test_format_card_uses_host_when_site_name_missing_and_avoids_repeats():
    card = og.Card(
        url="https://www.example.org/post",
        title="example.org",
        description="example.org",
        site_name="",
        image=None,
    )
    assert og.format_card(card) == "🔗 example.org\nhttps://www.example.org/post"


def test_rewrite_fetch_url_promotes_ids_workshop_hash_fragment():
    assert og._rewrite_fetch_url("https://ids.mkpo.li/#%E2%BF%B5%E6%88%8A%F0%A0%83%8C") == (
        "https://ids.mkpo.li/%E2%BF%B5%E6%88%8A%F0%A0%83%8C"
    )
    assert og._rewrite_fetch_url("https://ids.mkpo.li/#%E2%BF%B0a%2Fb") == (
        "https://ids.mkpo.li/?ids=%E2%BF%B0a%2Fb"
    )
    assert og._rewrite_fetch_url("https://example.org/#section") == "https://example.org/#section"


def test_ascii_url_and_encode_urls_in_text_for_qq_highlighting():
    raw = "https://commons.wikimedia.org/wiki/Category:輶軒使者絕代語釋別國方言"
    enc = og.ascii_url(raw)
    assert enc.isascii()
    assert "%E8%BC%B6%E8%BB%92" in enc
    assert og.ascii_url(enc) == enc
    msg = f"[M] [中文] 大肥魚: {raw} 看看"
    out = og.encode_urls_in_text(msg)
    assert out == f"[M] [中文] 大肥魚: {enc} 看看"

    # CJK fullwidth punctuation immediately after a URL must not be swallowed into the URL
    prose = (
        "链接换成 https://www.digital.archives.go.jp/file/1071072，"
        "版本下的小字只留必要说明；二是整个 roadmap"
    )
    assert og.encode_urls_in_text(prose) == prose
    assert og.find(prose) == ["https://www.digital.archives.go.jp/file/1071072"]

    # Non-ASCII URL followed immediately by CJK punctuation encodes only the URL
    mixed = f"參考 {raw}，這裡有圖）"
    assert og.encode_urls_in_text(mixed) == f"參考 {enc}，這裡有圖）"


def test_is_github_issue_or_pr_url():
    assert og.is_github_issue_or_pr_url("https://github.com/mkpoli/glyph-atlas/issues/2168")
    assert og.is_github_issue_or_pr_url("https://github.com/mkpoli/glyph-atlas/issues/2168#issuecomment-123")
    assert og.is_github_issue_or_pr_url("https://github.com/mkpoli/matrix-relay-hub/pull/74")
    assert og.is_github_issue_or_pr_url("https://www.github.com/mkpoli/matrix-relay-hub/pull/74/files")
    assert not og.is_github_issue_or_pr_url("https://github.com/mkpoli/han2ids/releases/tag/v0.13.0-zitools")
    assert not og.is_github_issue_or_pr_url("https://github.com/mkpoli/glyph-atlas")
    assert not og.is_github_issue_or_pr_url("https://rare.glyphatlas.org/R+18D8")


def test_fetch_follows_public_redirect_and_parses_html(monkeypatch):
    _allow_public_dns(monkeypatch)
    session = _FakeSession(
        {
            "https://short.example.org/a": _FakeResponse(
                302, headers={"location": "https://proj.example.org/post"}
            ),
            "https://proj.example.org/post": _FakeResponse(
                200,
                headers={"content-type": "text/html; charset=utf-8"},
                body=(
                    b'<html><head><meta property="og:title" content="Post">'
                    b'<meta property="og:image" content="/og.jpg"></head></html>'
                ),
            ),
        }
    )
    card = asyncio.run(og.fetch(session, "https://short.example.org/a"))
    assert card == og.Card(
        url="https://proj.example.org/post",
        title="Post",
        description="",
        site_name="",
        image="https://proj.example.org/og.jpg",
    )


def test_fetch_blocks_redirect_to_private_host_or_denied_domain(monkeypatch):
    _allow_public_dns(monkeypatch)
    session_private = _FakeSession(
        {
            "https://short.example.org/a": _FakeResponse(
                302, headers={"location": "http://127.0.0.1/secret"}
            ),
        }
    )
    assert asyncio.run(og.fetch(session_private, "https://short.example.org/a")) is None
    assert session_private.calls == ["https://short.example.org/a"]

    session_denied = _FakeSession(
        {
            "https://short.example.org/b": _FakeResponse(
                302, headers={"location": "https://blocked.example.org/page"}
            ),
        }
    )
    assert (
        asyncio.run(
            og.fetch(
                session_denied,
                "https://short.example.org/b",
                deny_domains=("blocked.example.org",),
            )
        )
        is None
    )
    assert session_denied.calls == ["https://short.example.org/b"]


def test_fetch_rejects_non_html_content(monkeypatch):
    _allow_public_dns(monkeypatch)
    session = _FakeSession(
        {
            "https://example.org/download": _FakeResponse(
                200,
                headers={"content-type": "application/pdf"},
                body=b"%PDF-1.7",
            )
        }
    )
    assert asyncio.run(og.fetch(session, "https://example.org/download")) is None


def test_resolve_public_host_rejects_dns_returning_private_ip(monkeypatch):
    loop = asyncio.new_event_loop()
    try:

        async def fake_getaddrinfo(host, port, type=0):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.1", port))]

        monkeypatch.setattr(loop, "getaddrinfo", fake_getaddrinfo)
        assert loop.run_until_complete(og._resolve_public_host("rebind.example.org", 443)) is False
    finally:
        loop.close()


def test_download_image_accepts_raster_and_rejects_svg_and_oversized(monkeypatch):
    _allow_public_dns(monkeypatch)
    session = _FakeSession(
        {
            "https://example.org/og.png": _FakeResponse(
                200, headers={"content-type": "image/png"}, body=b"\x89PNG\r\n\x1a\n123"
            ),
            "https://example.org/og.svg": _FakeResponse(
                200, headers={"content-type": "image/svg+xml"}, body=b"<svg/>"
            ),
            "https://example.org/huge.jpg": _FakeResponse(
                200,
                headers={"content-type": "image/jpeg"},
                body=b"x" * 64,
                content_length=64,
            ),
        }
    )
    assert asyncio.run(og.download_image(session, "https://example.org/og.png")) == (
        b"\x89PNG\r\n\x1a\n123",
        "image/png",
    )
    assert asyncio.run(og.download_image(session, "https://example.org/og.svg")) is None
    assert (
        asyncio.run(og.download_image(session, "https://example.org/huge.jpg", max_bytes=32))
        is None
    )


def test_find_ignores_malformed_ports():
    text = (
        "https://example.org:bad/page "
        "https://example.org:99999/page "
        "https://example.org/ok"
    )
    assert og.find(text) == ["https://example.org/ok"]
    assert og.normalize_url_key("https://example.org:bad/page") == "https://example.org:bad/page"


def test_public_resolver_pins_public_and_blocks_private_ips():
    class FakeInnerResolver:
        def __init__(self, ips: list[str]) -> None:
            self.ips = ips

        async def resolve(self, host, port=0, family=socket.AF_INET):
            return [
                {
                    "hostname": host,
                    "host": ip,
                    "port": port,
                    "family": family,
                    "proto": 6,
                    "flags": 0,
                }
                for ip in self.ips
            ]

        async def close(self):
            return None

    public_resolver = og._PublicResolver(FakeInnerResolver(["93.184.216.34"]))
    result = asyncio.run(public_resolver.resolve("example.org", 443))
    assert [entry["host"] for entry in result] == ["93.184.216.34"]

    rebind_resolver = og._PublicResolver(FakeInnerResolver(["93.184.216.34", "127.0.0.1"]))
    try:
        asyncio.run(rebind_resolver.resolve("rebind.example.org", 443))
    except OSError:
        pass
    else:
        raise AssertionError("expected OSError when any resolved IP is non-public")


def test_is_homepage_url_matches_roots_and_locales_only():
    assert og.is_homepage_url("https://glyphatlas.org/")
    assert og.is_homepage_url("https://glyphatlas.org")
    assert og.is_homepage_url("https://glyphatlas.org/zh-Hant")
    assert og.is_homepage_url("https://rare.glyphatlas.org/zh-Hans/")
    assert og.is_homepage_url("https://glyphatlas.org/ko-Kore")
    assert og.is_homepage_url("https://glyphatlas.org/vi-Hani/")
    assert og.is_homepage_url("https://ids.mkpo.li/en")
    assert not og.is_homepage_url("https://glyphatlas.org/zh-Hant/crop/123")
    assert not og.is_homepage_url("https://glyphatlas.org/zh-Hant/roadmap")
    assert not og.is_homepage_url("https://ids.mkpo.li/#%E2%BF%B0%E6%9C%A8%E5%8A%9F")
    assert not og.is_homepage_url("https://glyphatlas.org/?q=test")


def test_is_static_og_image_url_matches_static_cards_only():
    assert og.is_static_og_image_url("https://glyphatlas.org/og-image.png")
    assert og.is_static_og_image_url("https://glyphatlas.org/og-default.png")
    assert og.is_static_og_image_url("https://glyphatlas.org/og-image.png?v=2")
    assert og.is_static_og_image_url("https://han.mkpo.li/og.png")
    assert og.is_static_og_image_url("https://ids.mkpo.li/og/default.png")
    assert og.is_static_og_image_url("https://rare.glyphatlas.org/social-card.png")
    assert og.is_static_og_image_url("https://rare.glyphatlas.org/en/card/home.png")
    assert og.is_static_og_image_url("https://rare.glyphatlas.org/zh-Hant/card/home.png")
    assert og.is_static_og_image_url("https://rare.glyphatlas.org/zh-Hant/card/sources.png")
    assert og.is_static_og_image_url("https://glyphatlas.org/og/zh-Hant/roadmap.jpg")
    assert og.is_static_og_image_url("https://glyphatlas.org/og/ko-Kore/about.jpg")
    assert og.is_static_og_image_url("https://glyphatlas.org/og/vi-Hani/timeline.jpg?v=2")
    assert not og.is_static_og_image_url(
        "https://rare.glyphatlas.org/en/R+19F6/card.png?v=2026-12-15T04%3A57%3A57.584Z"
    )
    assert not og.is_static_og_image_url("https://rare.glyphatlas.org/en/source/12/card.png?v=1")
    assert not og.is_static_og_image_url("https://glyphatlas.org/zh-Hant/crop/42/card.png")
    assert not og.is_static_og_image_url("https://glyphatlas.org/atlas/media/example.webp")
    assert not og.is_static_og_image_url("https://ids.mkpo.li/og/%E2%BF%B0%E6%9C%A8%E5%8A%9F.png")
    assert not og.is_static_og_image_url("https://glyphatlas.org/og.png?char=%E9%BE%8D")
    assert not og.is_static_og_image_url("https://glyphatlas.org/og/zh-Hant/roadmap.jpg?item=42")


def test_fetch_previews_only_dynamic_images_for_configured_domains(monkeypatch):
    pages = {
        "https://glyphatlas.org/zh-Hant": (
            '<html><head>'
            '<meta property="og:title" content="Glyph Atlas">'
            '<meta property="og:description" content="Historical character crops">'
            '<meta property="og:image" content="https://glyphatlas.org/og-image.png">'
            '</head></html>'
        ).encode(),
        "https://glyphatlas.org/zh-Hant/history": (
            '<html><head>'
            '<meta property="og:title" content="History">'
            '<meta property="og:description" content="Historical character crops">'
            '<meta property="og:image" content="https://glyphatlas.org/og-image.png">'
            '</head></html>'
        ).encode(),
        "https://glyphatlas.org/zh-Hant/roadmap": (
            '<html><head>'
            '<meta property="og:title" content="收錄計畫">'
            '<meta property="og:description" content="Historical character crops">'
            '<meta property="og:image" content="https://glyphatlas.org/og/zh-Hant/roadmap.jpg">'
            '</head></html>'
        ).encode(),
        "https://glyphatlas.org/en/plain": (
            '<html><head>'
            '<meta property="og:title" content="Plain">'
            '<meta property="og:description" content="No image">'
            '</head></html>'
        ).encode(),
        "https://rare.glyphatlas.org/en/R+19F6": (
            '<html><head>'
            '<meta property="og:title" content="R+19F6">'
            '<meta property="og:description" content="Rare character record">'
            '<meta property="og:image" content="https://rare.glyphatlas.org/en/R+19F6/card.png?v=1">'
            '</head></html>'
        ).encode(),
    }

    class FakeContent:
        def __init__(self, body: bytes):
            self._body = body

        async def iter_chunked(self, _size):
            yield self._body

    class FakeResp:
        status = 200
        headers = {"content-type": "text/html; charset=utf-8"}
        charset = "utf-8"

        def __init__(self, body: bytes):
            self.content = FakeContent(body)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class FakeSession:
        def get(self, url, **_kwargs):
            return FakeResp(pages[url])

    async def fake_validate(u, **_kwargs):
        return u

    monkeypatch.setattr(og, "_validate_url", fake_validate)

    home_card = asyncio.run(
        og.fetch(
            FakeSession(),
            "https://glyphatlas.org/zh-Hant",
            dynamic_image_only_domains=("glyphatlas.org", "mkpo.li"),
        )
    )
    assert home_card is None

    # Subpage that only falls back to the generic project default OG image gets no preview
    history_card = asyncio.run(
        og.fetch(
            FakeSession(),
            "https://glyphatlas.org/zh-Hant/history",
            dynamic_image_only_domains=("glyphatlas.org", "mkpo.li"),
        )
    )
    assert history_card is None

    # Subpage with a static section OG card gets no preview
    roadmap_card = asyncio.run(
        og.fetch(
            FakeSession(),
            "https://glyphatlas.org/zh-Hant/roadmap",
            dynamic_image_only_domains=("glyphatlas.org", "mkpo.li"),
        )
    )
    assert roadmap_card is None

    # Subpage without an OG image gets no preview
    plain_card = asyncio.run(
        og.fetch(
            FakeSession(),
            "https://glyphatlas.org/en/plain",
            dynamic_image_only_domains=("glyphatlas.org", "mkpo.li"),
        )
    )
    assert plain_card is None

    # Subpage with a unique per-item OG card is previewed
    item_card = asyncio.run(
        og.fetch(
            FakeSession(),
            "https://rare.glyphatlas.org/en/R+19F6",
            dynamic_image_only_domains=("glyphatlas.org", "mkpo.li"),
        )
    )
    assert item_card is not None
    assert item_card.image == "https://rare.glyphatlas.org/en/R+19F6/card.png?v=1"


def test_find_and_fetch_skip_matrix_to_permalinks(monkeypatch):
    _allow_public_dns(monkeypatch)
    text = (
        "see https://matrix.to/#/!room:example.org/$event1 "
        "and https://www.matrix.to/#/@alice:example.org "
        "and https://mkpo.li/posts/hello"
    )
    assert og.find(text) == ["https://mkpo.li/posts/hello"]

    session = _FakeSession(
        {
            "https://example.org/jump": _FakeResponse(
                302, headers={"location": "https://matrix.to/#/!room/$ev"}
            )
        }
    )
    assert asyncio.run(og.fetch(session, "https://matrix.to/#/!room/$ev")) is None
    assert session.calls == []
    assert asyncio.run(og.fetch(session, "https://example.org/jump")) is None
    assert session.calls == ["https://example.org/jump"]
