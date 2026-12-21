import asyncio
import time
from pathlib import Path

from qq_bridge.config import Config, MatrixConfig, OGConfig, PersonaConfig, QQConfig, RoomConfig
from qq_bridge.fit import Prepared
from qq_bridge.relay import CONSECUTIVE_MEDIA_LABEL_WINDOW, Relay
from qq_bridge.store import Store


class _FakeMatrix:
    async def member(self, room_id: str, user_id: str) -> dict:
        return {
            "displayname": "大肥魚" if "fish" in user_id else user_id.split(":", 1)[0].lstrip("@")
        }

    async def members(self, room_id: str) -> dict:
        return {}


class _FakeQQ:
    def __init__(self) -> None:
        self.events: list[tuple[str, str, str]] = []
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
        self.events.append(("text", group, text))
        return {"id": f"QQ_{self._counter}", "ext_info": {"ref_idx": f"REF_{self._counter}"}}

    async def upload_group_media(
        self, group: str, data: bytes, filename: str, file_type: int
    ) -> str:
        return f"file:{filename}"

    async def send_group_media(
        self,
        group: str,
        file_info: str,
        *,
        content: str | None = None,
        reference: str | None = None,
        msg_id: str | None = None,
        msg_seq: int = 1,
    ) -> dict:
        self._counter += 1
        self.events.append(("media", group, file_info))
        return {"id": f"QQ_{self._counter}", "ext_info": {"ref_idx": f"REF_{self._counter}"}}


def _make_cfg(tmp_path: Path, *, personas: tuple[PersonaConfig, ...] = ()) -> Config:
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
            group="G_PRIMARY",
            incoming="#zh:example.org",
        ),
        rooms=(
            RoomConfig(alias="#zh:example.org", label="zh"),
            RoomConfig(alias="#atlas:example.org", label="圖譜"),
            RoomConfig(alias="#compendium:example.org", label="珍字"),
        ),
        ignore_senders=(),
        ignore_notices=True,
        state_path=tmp_path / "state.sqlite3",
        twitter=False,
        og=OGConfig(enabled=False),
        personas=personas,
    )


def _img_job(
    *,
    group: str,
    room: str,
    sender: str,
    event_id: str,
    filename: str,
    persona: str | None = None,
    strip_prefix: bool = False,
    caption: str | None = None,
    reply_to: str | None = None,
) -> dict:
    content: dict = {
        "msgtype": "m.image",
        "url": f"mxc://example.org/{event_id}",
        "filename": filename,
        "body": caption if caption is not None else filename,
        "info": {"mimetype": "image/png"},
    }
    if reply_to:
        content["m.relates_to"] = {"m.in_reply_to": {"event_id": reply_to}}
    return {
        "kind": "media",
        "group": group,
        "persona": persona,
        "strip_prefix": strip_prefix,
        "room": room,
        "event_id": event_id,
        "sender": sender,
        "content": content,
        "sticker": False,
        "reply_to": reply_to,
        "media_index": 0,
        "media_total": 1,
    }


def _prepared(name: str) -> Prepared:
    return Prepared(data=b"png", filename=name, file_type=1)


def test_persona_text_followed_by_multiple_images_omits_repeated_room_tag(tmp_path: Path):
    async def go():
        persona = PersonaConfig(
            name="fish",
            matrix_users=("@bigfatfish:example.org",),
            app_id="p_app",
            app_secret="p_sec",
            group="G_FISH",
            strip_prefix=True,
        )
        cfg = _make_cfg(tmp_path, personas=(persona,))
        store = Store(cfg.state_path)
        qq = _FakeQQ()
        fish_qq = _FakeQQ()
        relay = Relay(cfg, store, _FakeMatrix(), qq, persona_clients={"fish": fish_qq})
        relay._labels["!zh:example.org"] = "zh"
        relay._labels["!atlas:example.org"] = "圖譜"
        relay._labels["!compendium:example.org"] = "珍字"
        relay._incoming = "!zh:example.org"
        relay._tagged = True

        # 1. Text announcement from 大肥魚 in #atlas
        await relay.handle_matrix_event(
            {
                "type": "m.room.message",
                "room_id": "!atlas:example.org",
                "event_id": "$txt1",
                "sender": "@bigfatfish:example.org",
                "content": {"msgtype": "m.text", "body": "GPU訓練完成。"},
            }
        )
        text_job = relay._queue.get_nowait()
        assert await relay._send_text(text_job) is True

        # 2. Three consecutive images from 大肥魚 in #atlas -> NO repeated "[圖譜]" messages
        for idx in (1, 2, 3):
            await relay._deliver_media(
                _img_job(
                    group="G_FISH",
                    room="!atlas:example.org",
                    sender="@bigfatfish:example.org",
                    event_id=f"$img{idx}",
                    filename=f"shot{idx}.png",
                    persona="fish",
                    strip_prefix=True,
                ),
                _prepared(f"shot{idx}.png"),
            )

        assert fish_qq.events == [
            ("text", "G_FISH", "[圖譜] GPU訓練完成。"),
            ("media", "G_FISH", "file:shot1.png"),
            ("media", "G_FISH", "file:shot2.png"),
            ("media", "G_FISH", "file:shot3.png"),
        ]
        store.close()

    asyncio.run(go())


def test_consecutive_images_restore_label_after_interleaving_room_change_or_timeout(
    tmp_path: Path,
):
    async def go():
        cfg = _make_cfg(tmp_path)
        store = Store(cfg.state_path)
        qq = _FakeQQ()
        relay = Relay(cfg, store, _FakeMatrix(), qq)
        relay._labels["!zh:example.org"] = "zh"
        relay._labels["!atlas:example.org"] = "圖譜"
        relay._labels["!compendium:example.org"] = "珍字"
        relay._incoming = "!zh:example.org"
        relay._tagged = True

        # First image from Alice in #atlas sends attribution label.
        await relay._deliver_media(
            _img_job(
                group="G_PRIMARY",
                room="!atlas:example.org",
                sender="@alice:example.org",
                event_id="$a1",
                filename="a1.png",
            ),
            _prepared("a1.png"),
        )
        # Second consecutive image from Alice in #atlas omits redundant label.
        await relay._deliver_media(
            _img_job(
                group="G_PRIMARY",
                room="!atlas:example.org",
                sender="@alice:example.org",
                event_id="$a2",
                filename="a2.png",
            ),
            _prepared("a2.png"),
        )
        # Same sender in a DIFFERENT room (#compendium) restores room/speaker label.
        await relay._deliver_media(
            _img_job(
                group="G_PRIMARY",
                room="!compendium:example.org",
                sender="@alice:example.org",
                event_id="$a3",
                filename="a3.png",
            ),
            _prepared("a3.png"),
        )
        # Simulate another QQ user intervening (clears continuation context).
        relay._last_sent_context = None
        await relay._deliver_media(
            _img_job(
                group="G_PRIMARY",
                room="!compendium:example.org",
                sender="@alice:example.org",
                event_id="$a4",
                filename="a4.png",
            ),
            _prepared("a4.png"),
        )
        # Simulate timeout past CONSECUTIVE_MEDIA_LABEL_WINDOW.
        prev_group, prev_room, prev_sender, _ = relay._last_sent_context
        relay._last_sent_context = (
            prev_group,
            prev_room,
            prev_sender,
            time.monotonic() - CONSECUTIVE_MEDIA_LABEL_WINDOW - 5.0,
        )
        await relay._deliver_media(
            _img_job(
                group="G_PRIMARY",
                room="!compendium:example.org",
                sender="@alice:example.org",
                event_id="$a5",
                filename="a5.png",
            ),
            _prepared("a5.png"),
        )

        assert qq.events == [
            ("text", "G_PRIMARY", "[M] [圖譜] alice:"),
            ("media", "G_PRIMARY", "file:a1.png"),
            ("media", "G_PRIMARY", "file:a2.png"),
            ("text", "G_PRIMARY", "[M] [珍字] alice:"),
            ("media", "G_PRIMARY", "file:a3.png"),
            ("text", "G_PRIMARY", "[M] [珍字] alice:"),
            ("media", "G_PRIMARY", "file:a4.png"),
            ("text", "G_PRIMARY", "[M] [珍字] alice:"),
            ("media", "G_PRIMARY", "file:a5.png"),
        ]
        store.close()

    asyncio.run(go())


def test_captioned_or_replied_consecutive_media_still_sends_label(tmp_path: Path):
    async def go():
        persona = PersonaConfig(
            name="fish",
            matrix_users=("@bigfatfish:example.org",),
            app_id="p_app",
            app_secret="p_sec",
            group="G_FISH",
            strip_prefix=True,
        )
        cfg = _make_cfg(tmp_path, personas=(persona,))
        store = Store(cfg.state_path)
        qq = _FakeQQ()
        fish_qq = _FakeQQ()
        relay = Relay(cfg, store, _FakeMatrix(), qq, persona_clients={"fish": fish_qq})
        relay._labels["!zh:example.org"] = "zh"
        relay._labels["!atlas:example.org"] = "圖譜"
        relay._incoming = "!zh:example.org"
        relay._tagged = True

        # First image establishes continuation context.
        await relay._deliver_media(
            _img_job(
                group="G_FISH",
                room="!atlas:example.org",
                sender="@bigfatfish:example.org",
                event_id="$f1",
                filename="f1.png",
                persona="fish",
                strip_prefix=True,
            ),
            _prepared("f1.png"),
        )
        # Second image has a real caption -> must NOT be skipped.
        await relay._deliver_media(
            _img_job(
                group="G_FISH",
                room="!atlas:example.org",
                sender="@bigfatfish:example.org",
                event_id="$f2",
                filename="f2.png",
                persona="fish",
                strip_prefix=True,
                caption="這是第二張對比圖",
            ),
            _prepared("f2.png"),
        )

        assert fish_qq.events == [
            ("text", "G_FISH", "[圖譜]"),
            ("media", "G_FISH", "file:f1.png"),
            ("text", "G_FISH", "[圖譜] 這是第二張對比圖"),
            ("media", "G_FISH", "file:f2.png"),
        ]
        store.close()

    asyncio.run(go())


def test_interleaving_during_upload_and_persona_at_message_restore_label(tmp_path: Path):
    async def go():
        persona = PersonaConfig(
            name="fish",
            matrix_users=("@bigfatfish:example.org",),
            app_id="p_app",
            app_secret="p_sec",
            group="G_FISH",
            strip_prefix=True,
        )
        cfg = _make_cfg(tmp_path, personas=(persona,))
        store = Store(cfg.state_path)
        qq = _FakeQQ()
        fish_qq = _FakeQQ()
        relay = Relay(cfg, store, _FakeMatrix(), qq, persona_clients={"fish": fish_qq})
        relay._labels["!zh:example.org"] = "zh"
        relay._labels["!atlas:example.org"] = "圖譜"
        relay._incoming = "!zh:example.org"
        relay._tagged = True

        # First image establishes continuation context.
        await relay._deliver_media(
            _img_job(
                group="G_FISH",
                room="!atlas:example.org",
                sender="@bigfatfish:example.org",
                event_id="$u1",
                filename="u1.png",
                persona="fish",
                strip_prefix=True,
            ),
            _prepared("u1.png"),
        )

        # Simulate a human @-mentioning the persona bot DURING upload of the second image.
        orig_upload = fish_qq.upload_group_media

        async def upload_with_interleave(group: str, data: bytes, filename: str, file_type: int) -> str:
            await relay.on_persona_qq_event(
                "fish",
                "GROUP_AT_MESSAGE_CREATE",
                {
                    "id": "QQ_HUMAN_1",
                    "group_openid": "G_FISH",
                    "content": "問個問題",
                    "author": {"member_openid": "U_HUMAN", "username": "千千結"},
                },
            )
            return await orig_upload(group, data, filename, file_type)

        fish_qq.upload_group_media = upload_with_interleave  # type: ignore[method-assign]
        await relay._deliver_media(
            _img_job(
                group="G_FISH",
                room="!atlas:example.org",
                sender="@bigfatfish:example.org",
                event_id="$u2",
                filename="u2.png",
                persona="fish",
                strip_prefix=True,
            ),
            _prepared("u2.png"),
        )

        assert fish_qq.events == [
            ("text", "G_FISH", "[圖譜]"),
            ("media", "G_FISH", "file:u1.png"),
            ("text", "G_FISH", "[圖譜]"),
            ("media", "G_FISH", "file:u2.png"),
        ]
        store.close()

    asyncio.run(go())
