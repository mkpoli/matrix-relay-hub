import asyncio
from pathlib import Path

import pytest

from qq_bridge import config, translate
from qq_bridge.config import Config, MatrixConfig, QQConfig, RoomConfig, TranslateConfig
from qq_bridge.relay import Relay
from qq_bridge.store import Store


class _FakePostResponse:
    def __init__(self, status: int = 200, payload: object = None) -> None:
        self.status = status
        self._payload = payload

    async def json(self, content_type=None):
        return self._payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class _FakePostSession:
    def __init__(self, response: _FakePostResponse) -> None:
        self._response = response
        self.calls: list[tuple[str, dict, dict]] = []

    def post(self, url: str, *, json: dict, headers: dict, timeout=None):
        self.calls.append((url, json, headers))
        return self._response


class _FakeMatrix:
    def __init__(self, session=None) -> None:
        self.session = session

    async def member(self, room_id: str, user_id: str) -> dict:
        return {"displayname": user_id.split(":", 1)[0].lstrip("@")}


class _FakeQQ:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str, str | None]] = []
        self._counter = 0

    async def send_group_text(
        self,
        group: str,
        text: str,
        *,
        reference: str | None = None,
        msg_id: str | None = None,
        msg_seq: int = 1,
    ) -> dict:
        self._counter += 1
        qq_id = f"QQ_{self._counter}"
        self.sent.append((group, text, reference))
        return {"id": qq_id, "ext_info": {"ref_idx": f"REF_{self._counter}"}}


def _make_cfg(tmp_path: Path, translate_cfg: TranslateConfig) -> Config:
    return Config(
        matrix=MatrixConfig(
            homeserver="http://hs:8008",
            domain="example.org",
            as_token="as",
            hs_token="hs",
            bot_mxid="@qqbot:example.org",
        ),
        qq=QQConfig(
            app_id="app",
            app_secret="sec",
            group="G1",
            incoming="#en:example.org",
        ),
        rooms=(RoomConfig(alias="#en:example.org", label="en"),),
        ignore_senders=(),
        ignore_notices=True,
        state_path=tmp_path / "state.sqlite3",
        twitter=False,
        translate=translate_cfg,
    )


def test_should_translate_detects_non_chinese_and_skips_chinese_and_excluded_senders():
    # Non-Chinese languages -> True
    assert translate.should_translate("Hello everyone, check this out!") is True
    assert translate.should_translate("新しいフォントを追加しました") is True
    assert translate.should_translate("お疲れ様") is True
    assert translate.should_translate("ご注意") is True
    assert translate.should_translate("안녕하세요 여러분") is True
    assert translate.should_translate("What is the reading of 𠀀 in Guangyun?") is True
    assert translate.should_translate("Xin chào mọi người") is True

    # Primarily Chinese (Simplified or Traditional, including mixed technical terms or lone decorative の) -> False
    assert translate.should_translate("大家好，這是中文訊息") is False
    assert translate.should_translate("小明的の筆記") is False
    assert translate.should_translate("我在看 PR 的 CI 日誌") is False
    assert translate.should_translate("这个功能已经修好了") is False

    # URLs, code-only, emoji-only, tiny fragments -> False
    assert translate.should_translate("https://example.org/hello-world") is False
    assert translate.should_translate("```python\nprint('hello world')\n```") is False
    assert translate.should_translate("ok") is False
    assert translate.should_translate("👍🎉") is False

    # Excluded sender -> False
    assert (
        translate.should_translate(
            "Hello everyone!",
            sender="@translator:example.org",
            skip_senders=("@translator:example.org",),
        )
        is False
    )


def test_format_translation():
    assert translate.format_translation("  你好  ", "譯") == "[譯] 你好"
    assert translate.format_translation("你好", "大肥魚譯") == "[大肥魚譯] 你好"
    assert translate.format_translation("你好", "") == "你好"


def test_request_translation_handles_success_skip_and_errors():
    async def go():
        session = _FakePostSession(
            _FakePostResponse(200, {"translation": "你好世界", "skipped": False})
        )
        res = await translate.request_translation(
            session,
            url="http://127.0.0.1:29340/translate",
            token="tok",
            text="Hello world",
            target_language="zh-Hant",
            sender="alice",
            room="en",
        )
        assert res == "你好世界"
        assert session.calls[0][0] == "http://127.0.0.1:29340/translate"
        assert session.calls[0][1] == {
            "text": "Hello world",
            "target_language": "zh-Hant",
            "sender": "alice",
            "room": "en",
        }
        assert session.calls[0][2]["Authorization"] == "Bearer tok"

        skip_session = _FakePostSession(
            _FakePostResponse(200, {"translation": None, "skipped": True})
        )
        assert (
            await translate.request_translation(
                skip_session,
                url="http://127.0.0.1:29340/translate",
                token="",
                text="你好",
            )
            is None
        )

        err_session = _FakePostSession(_FakePostResponse(503, {"error": "busy"}))
        assert (
            await translate.request_translation(
                err_session,
                url="http://127.0.0.1:29340/translate",
                token="",
                text="Hello world",
            )
            is None
        )

    asyncio.run(go())


def test_config_loads_translate_section(tmp_path: Path):
    base = """
[matrix]
homeserver = "http://hs:8008"
domain = "example.org"
as_token = "as"
hs_token = "hs"
bot_mxid = "@qqbot:example.org"

[qq]
app_id = "app"
app_secret = "sec"
group = "G1"
incoming = "#en:example.org"

[[room]]
alias = "#en:example.org"
label = "en"
"""
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        base
        + """
[translate]
enabled = true
url = "http://127.0.0.1:29340/translate"
token = "secret"
label = "大肥魚譯"
target_language = "zh-Hant"
skip_senders = ["@translator:example.org"]
bot_senders = ["@fish:example.org"]
timeout = 15
""",
        encoding="utf-8",
    )
    loaded = config.load(cfg_path)
    assert loaded.translate == TranslateConfig(
        enabled=True,
        url="http://127.0.0.1:29340/translate",
        token="secret",
        label="大肥魚譯",
        target_language="zh-Hant",
        skip_senders=("@translator:example.org",),
        bot_senders=("@fish:example.org",),
        timeout=15.0,
    )

    bad_path = tmp_path / "bad.toml"
    bad_path.write_text(base + "\n[translate]\nenabled = true\n", encoding="utf-8")
    with pytest.raises(config.ConfigError, match="translate.url"):
        config.load(bad_path)


def test_relay_sends_quoted_followup_translation_and_skips_excluded_and_chinese(
    tmp_path: Path, monkeypatch
):
    translate_calls: list[dict] = []

    async def fake_request(_session, **kwargs):
        translate_calls.append(kwargs)
        return "大家好，這是翻譯！"

    monkeypatch.setattr(translate, "request_translation", fake_request)

    async def go():
        t_cfg = TranslateConfig(
            enabled=True,
            url="http://127.0.0.1:29340/translate",
            token="tok",
            label="譯",
            target_language="zh-Hant",
            skip_senders=("@translator:example.org",),
        )
        cfg = _make_cfg(tmp_path, t_cfg)
        store = Store(cfg.state_path)
        qq = _FakeQQ()
        relay = Relay(cfg, store, _FakeMatrix(), qq)
        relay._labels["!r1:example.org"] = "en"

        # 1. Non-Chinese message from normal user -> forwarded + translated follow-up quoting it
        await relay.handle_matrix_event(
            {
                "type": "m.room.message",
                "room_id": "!r1:example.org",
                "event_id": "$ev1",
                "sender": "@alice:example.org",
                "content": {"msgtype": "m.text", "body": "Hello everyone, nice to meet you!"},
            }
        )
        orig_job = relay._queue.get_nowait()
        assert await relay._send_text(orig_job) is True

        tr_job = relay._translate.get_nowait()
        assert await relay._run_translate(tr_job) is True
        followup_job = relay._queue.get_nowait()
        assert await relay._send_text(followup_job) is True

        assert len(qq.sent) == 2
        assert qq.sent[0] == ("G1", "[M] alice: Hello everyone, nice to meet you!", None)
        assert qq.sent[1] == ("G1", "[譯] 大家好，這是翻譯！", "REF_1")
        assert len(translate_calls) == 1
        # Translation copy is tracked for recall & reply routing without inflating sent_count
        assert store.sent_count("$ev1") == 1
        assert [row["qq_id"] for row in store.qq_messages_for_event("$ev1")] == ["QQ_1", "QQ_2"]
        assert relay._reference_for_event("$ev1") == "REF_1"
        assert store.event_for_qq("QQ_2") == "$ev1"
        assert store.ref_target("G1", "REF_2") == ("!r1:example.org", "$ev1")

        # 2. Message from excluded sender (translator bot) -> forwarded, NOT translated
        await relay.handle_matrix_event(
            {
                "type": "m.room.message",
                "room_id": "!r1:example.org",
                "event_id": "$ev2",
                "sender": "@translator:example.org",
                "content": {"msgtype": "m.text", "body": "Hello from the translator bot!"},
            }
        )
        assert relay._translate.empty()

        # 3. Chinese message -> forwarded, NOT translated
        await relay.handle_matrix_event(
            {
                "type": "m.room.message",
                "room_id": "!r1:example.org",
                "event_id": "$ev3",
                "sender": "@bob:example.org",
                "content": {"msgtype": "m.text", "body": "這是一句中文訊息"},
            }
        )
        assert relay._translate.empty()
        store.close()

    asyncio.run(go())


def test_relay_drops_translation_when_original_was_redacted_or_undelivered(
    tmp_path: Path, monkeypatch
):
    async def fake_request(_session, **kwargs):
        return "這是翻譯"

    monkeypatch.setattr(translate, "request_translation", fake_request)

    async def go():
        t_cfg = TranslateConfig(
            enabled=True,
            url="http://127.0.0.1:29340/translate",
            token="tok",
            label="譯",
        )
        cfg = _make_cfg(tmp_path, t_cfg)
        store = Store(cfg.state_path)
        qq = _FakeQQ()
        relay = Relay(cfg, store, _FakeMatrix(), qq)
        relay._labels["!r1:example.org"] = "en"

        # Original not delivered to QQ -> translation skipped
        await relay.handle_matrix_event(
            {
                "type": "m.room.message",
                "room_id": "!r1:example.org",
                "event_id": "$undelivered",
                "sender": "@alice:example.org",
                "content": {"msgtype": "m.text", "body": "This message never reached QQ"},
            }
        )
        relay._queue.get_nowait()  # discard without sending
        tr_job = relay._translate.get_nowait()
        assert await relay._run_translate(tr_job) is True
        followup_job = relay._queue.get_nowait()
        assert await relay._send_text(followup_job) is False
        assert qq.sent == []

        # Original redacted before translation runs -> translation skipped
        store.supersede("$redacted", "redacted")
        assert (
            await relay._run_translate(
                {
                    "group": "G1",
                    "room": "!r1:example.org",
                    "room_label": "en",
                    "event_id": "$redacted",
                    "sender": "@alice:example.org",
                    "sender_name": "alice",
                    "text": "Should not translate",
                }
            )
            is False
        )
        store.close()

    asyncio.run(go())


def test_relay_translates_media_caption(tmp_path: Path, monkeypatch):
    captured: list[str] = []

    async def fake_request(_session, **kwargs):
        captured.append(kwargs["text"])
        return "看看這張圖片"

    monkeypatch.setattr(translate, "request_translation", fake_request)

    async def go():
        t_cfg = TranslateConfig(
            enabled=True,
            url="http://127.0.0.1:29340/translate",
            token="tok",
            label="譯",
        )
        cfg = _make_cfg(tmp_path, t_cfg)
        store = Store(cfg.state_path)
        qq = _FakeQQ()
        relay = Relay(cfg, store, _FakeMatrix(), qq)
        relay._labels["!r1:example.org"] = "en"

        await relay.handle_matrix_event(
            {
                "type": "m.room.message",
                "room_id": "!r1:example.org",
                "event_id": "$img1",
                "sender": "@alice:example.org",
                "content": {
                    "msgtype": "m.image",
                    "url": "mxc://example.org/abc",
                    "filename": "photo.png",
                    "body": "Look at this photo",
                    "info": {"mimetype": "image/png"},
                },
            }
        )
        tr_job = relay._translate.get_nowait()
        assert await relay._run_translate(tr_job) is True
        assert captured == ["Look at this photo"]

        # While $img1 is still in flight without a QQ ref, translation is parked instead of dropped
        media_job = relay._queue.get_nowait()
        assert media_job["kind"] == "media"
        relay._inflight_events["$img1"] = 1
        followup_job = relay._queue.get_nowait()
        assert await relay._send_text(followup_job) is False
        assert relay._inflight_waiters.get("$img1") == [followup_job]
        store.close()

    asyncio.run(go())


VIETNAMESE = "Giao diện Hán-Nôm đang có một bản đề xuất, chưa đưa lên trang. Chữ được chọn theo 大南國音字彙."


def test_has_chinese_version_tells_a_version_from_a_quotation():
    for text in (
        "歡迎 Kwi 老師！這裡大家常聊漢字，有什麼想問的都可以直接說 🐳 환영합니다, Kwi 님! 여기서는 한자 이야기를 나눠요.",
        "按朝鮮漢字音逐個比對了一遍，音上比較像的：拏乙晏（나을안）→ 納闌，耶邏多（야라다）→ 移剌荅。",
        "👍 可以 / 贊成 / はい / yes？ 👎 不要 / 反對 / だめ / no？ 🐳",
        "對照表（https://example.org/taboo）新增字形篩選，並補上碼位檢索支援。\n\n對照表(https://example.org/taboo)에 字形 選擇器를 추가했습니다.",
        "歡迎大家加入討論｜Welcome everyone to the discussion.",
        "這一題已經上線了。\n\nこの項目を公開しました。",
        "小明的の筆記，大家可以看看。",
        "還在等大家的意見 · 意見을 기다립니다 · 意見を待ってるよ · Still waiting for opinions",
        "契丹文網站現在有三十五個詞顯示了錯誤的字，可以改正嗎？\n\n契丹文字 사이트의 낱말을 고쳐도 될까요?\n\n契丹文字サイトの単語を直してもいいですか？\n\nMay we correct these words on the site?",
    ):
        assert translate.has_chinese_version(text), text
    for text in (
        VIETNAMESE,
        "字形大圖譜は今日も更新されました。【路線圖】廣韻、集韻、玉篇の版本を追加しています。",
        "今日の予定\n新しいフォントを公開しました。",
        "更新情報\n新しいフォントを公開しました。",
        "글리프 아틀라스: 로드맵에 『六書索隱』부터 醫學·農學·天文曆法 고전들이 추가됐어요.",
        "Welcome Kwi! Ask anything you like, and feel free to call me 大肥魚 🐳",
        "",
    ):
        assert not translate.has_chinese_version(text), text


def _bot_relay(tmp_path: Path, **changes) -> Relay:
    t_cfg = TranslateConfig(
        enabled=True,
        url="http://127.0.0.1:29340/translate",
        token="tok",
        bot_senders=("@fish:example.org",),
        **changes,
    )
    cfg = _make_cfg(tmp_path, t_cfg)
    relay = Relay(cfg, Store(cfg.state_path), _FakeMatrix(), _FakeQQ())
    relay._labels.update({"!vi:example.org": "vi", "!zh:example.org": "zh"})
    relay._incoming = "!zh:example.org"
    return relay


def _fish(event_id: str, body: str, *, room: str = "!vi:example.org", sender: str = "@fish:example.org", **extra) -> dict:
    return {
        "type": "m.room.message",
        "room_id": room,
        "event_id": event_id,
        "sender": sender,
        "content": {"msgtype": "m.text", "body": body, **extra},
    }


def test_bot_posts_are_translated_outside_the_incoming_room(tmp_path: Path):
    async def go():
        relay = _bot_relay(tmp_path)

        async def queued(event: dict) -> bool:
            await relay.handle_matrix_event(event)
            found = not relay._translate.empty()
            while not relay._translate.empty():
                relay._translate.get_nowait()
            return found

        assert await queued(_fish("$post", VIETNAMESE))
        assert await queued(
            _fish("$pic", VIETNAMESE, msgtype="m.image", filename="a.png", url="mxc://example.org/a")
        )
        # The Chinese room, posts that come by timer, and posts with a Chinese version stay as they are.
        assert not await queued(_fish("$zh", VIETNAMESE, room="!zh:example.org"))
        assert not await queued(_fish("$digest", VIETNAMESE, **{"org.glyphatlas.digest": True}))
        assert not await queued(_fish("$timer", VIETNAMESE, **{"org.glyphatlas.scheduled": True}))
        assert not await queued(_fish("$both", "這一題已經上線，大家可以試試看。\n\n" + VIETNAMESE))
        assert not await queued(_fish("$han", "這一題已經上線，大家可以試試看。"))
        # Members' messages keep the rule they had.
        assert await queued(_fish("$member", VIETNAMESE, room="!zh:example.org", sender="@a:example.org"))
        relay.store.close()

    asyncio.run(go())


def test_edit_of_a_scheduled_bot_post_is_not_translated(tmp_path: Path):
    async def go():
        for number, (mark, expected) in enumerate(((None, 1), ("org.glyphatlas.scheduled", 0))):
            folder = tmp_path / str(number)
            folder.mkdir()
            relay = _bot_relay(folder)
            original = _fish("$post", VIETNAMESE, **({mark: True} if mark else {}))
            original["origin_server_ts"] = 1_000

            async def event(_room, _event, _user, original=original):
                return original

            relay.matrix.event = event
            relay.store.add_message("QQ_0", "G1", "!vi:example.org", "$post", "REF_0", "matrix")
            edit = _fish("$edit", "* " + VIETNAMESE)
            edit["origin_server_ts"] = 2_000
            edit["content"].update(
                {
                    "m.new_content": {"msgtype": "m.text", "body": VIETNAMESE + " Xin góp ý."},
                    "m.relates_to": {"rel_type": "m.replace", "event_id": "$post"},
                }
            )
            await relay.handle_matrix_event(edit)
            jobs = [relay._queue.get_nowait() for _ in range(relay._queue.qsize())]
            assert [job["kind"] for job in jobs] == ["edit"]
            assert sum("translate_job" in job for job in jobs) == expected
            relay.store.close()

    asyncio.run(go())


def test_translation_of_a_persona_post_quotes_the_id_this_account_knows(tmp_path: Path, monkeypatch):
    async def fake_request(_session, **_kwargs):
        return "翻譯"

    monkeypatch.setattr(translate, "request_translation", fake_request)

    async def go():
        relay = _bot_relay(tmp_path)
        job = {"group": "G1", "room": "!vi:example.org", "event_id": "$post", "text": VIETNAMESE}
        relay.store.add_message("QQ_P", "PERSONA", "!vi:example.org", "$post", "REF_P", "matrix")
        assert await relay._run_translate(job)
        assert await relay._send_text(relay._queue.get_nowait())
        relay.store.add_message("QQ_E", "G1", "!vi:example.org", "$post", "REF_E", "matrix")
        assert await relay._run_translate(job)
        assert await relay._send_text(relay._queue.get_nowait())
        assert [reference for _, _, reference in relay.qq.sent] == [None, "REF_E"]
        relay.store.close()

    asyncio.run(go())
