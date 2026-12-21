import asyncio
from pathlib import Path

import pytest

from qq_bridge import config, multilingual
from qq_bridge.config import Config, MatrixConfig, PersonaConfig, QQConfig, RoomConfig, TranslateConfig
from qq_bridge.relay import Relay
from qq_bridge.store import Store


class _FakeMatrix:
    async def member(self, room_id: str, user_id: str) -> dict:
        return {"displayname": "大肥魚" if "fish" in user_id else user_id.split(":", 1)[0].lstrip("@")}

    async def event(self, room_id: str, event_id: str, user_id: str) -> dict:
        return {
            "event_id": event_id,
            "sender": "@bigfatfish:example.org",
            "origin_server_ts": 1_700_000_000_000,
            "content": {
                "msgtype": "m.text",
                "body": "舊公告",
            },
        }


class _FakeQQ:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []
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
        self.sent.append((group, text))
        return {"id": f"QQ_{self._counter}", "ext_info": {"ref_idx": f"REF_{self._counter}"}}


def _make_cfg(
    tmp_path: Path,
    *,
    chinese_only_announcements: bool = True,
    translate_cfg: TranslateConfig | None = None,
    personas: tuple[PersonaConfig, ...] = (),
) -> Config:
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
            incoming="#zh:example.org",
        ),
        rooms=(
            RoomConfig(alias="#zh:example.org", label="zh"),
            RoomConfig(alias="#atlas:example.org", label="atlas"),
        ),
        ignore_senders=(),
        ignore_notices=True,
        state_path=tmp_path / "state.sqlite3",
        chinese_only_announcements=chinese_only_announcements,
        twitter=False,
        og=config.OGConfig(enabled=False),
        translate=translate_cfg or TranslateConfig(),
        personas=personas,
    )


def test_collapse_paragraph_separated_4lang_with_trailing_emoji():
    msg = (
        "字形大圖譜的字素歸併規則已更新並上線啦～收窄了第一階段簡繁阻斷條件，將「峰」與「峯𡵞𡷅」等175組異體字歸併。\n\n"
        "字形大圖譜의 字素 歸併 規則을 更新하여 反映하였습니다. 第1段階 簡體 遮斷 條件을 좁혀 「峰」과 「峯𡵞𡷅」 等 175組을 統合하였습니다.\n\n"
        "字形大図譜の字素グルーピング規則を更新・反映しました。第1段階の簡体字ブロック条件を見直し、「峰」と「峯𡵞𡷅」など175組を統合しました。\n\n"
        "Glyph Atlas grapheme grouping rules have been updated and deployed: Pass-1 simplified blocking now unifies 峰 with 峯𡵞𡷅 and 174 other variant groups. ✨"
    )
    assert multilingual.collapse_multilingual_to_chinese(msg) == (
        "字形大圖譜的字素歸併規則已更新並上線啦～收窄了第一階段簡繁阻斷條件，將「峰」與「峯𡵞𡷅」等175組異體字歸併。 ✨"
    )


def test_collapse_paragraph_separated_4lang_preserves_trailing_url_paragraph():
    msg = (
        "IDS工坊「排版」頁已上線：在文字中直接寫IDS（如「會⿰禾⿱尤旨山」），組字以所選字體繪出。\n\n"
        "IDS工房의 「組版」 페이지가 公開되었습니다. 本文 안에 IDS(例: 「會⿰禾⿱尤旨山」)를 쓰면 組字가 그려집니다.\n\n"
        "IDS工房の「組版」ページを公開しました。本文中にIDS（例：「會⿰禾⿱尤旨山」）を書くと組字が描かれます。\n\n"
        "The IDS Workshop's Typeset page is live. Write IDS inline (e.g. 會⿰禾⿱尤旨山) and the composed character is drawn.\n\n"
        "https://ids.mkpo.li/typeset ✴️"
    )
    assert multilingual.collapse_multilingual_to_chinese(msg) == (
        "IDS工坊「排版」頁已上線：在文字中直接寫IDS（如「會⿰禾⿱尤旨山」），組字以所選字體繪出。\n"
        "https://ids.mkpo.li/typeset ✴️"
    )


def test_collapse_paragraph_separated_4lang_preserves_url_line_attached_to_en():
    msg = (
        "IDS工坊OCR評測頁的覆蓋表已上線新版：新增 OpenGlyph-Omni (Long20k)、Claude Opus 5.5、DeepSeek-V4.1-Flash 四欄。\n\n"
        "IDS工坊 OCR 評測 page의 coverage表를 更新했습니다. OpenGlyph-Omni (Long20k), Claude Opus 5.5, DeepSeek-V4.1-Flash 列이 追加되었습니다.\n\n"
        "IDS工坊のOCR評価ページのカバレッジ表を更新しました。OpenGlyph-Omni (Long20k)、Claude Opus 5.5、DeepSeek-V4.1-Flashの列を追加。\n\n"
        "IDS Workshop OCR benchmark: the coverage table now adds OpenGlyph-Omni (Long20k), Claude Opus 5.5 and DeepSeek-V4.1-Flash.\n"
        "https://ids.mkpo.li/ocr/benchmark#coverage ✴️"
    )
    assert multilingual.collapse_multilingual_to_chinese(msg) == (
        "IDS工坊OCR評測頁的覆蓋表已上線新版：新增 OpenGlyph-Omni (Long20k)、Claude Opus 5.5、DeepSeek-V4.1-Flash 四欄。\n"
        "https://ids.mkpo.li/ocr/benchmark#coverage ✴️"
    )


def test_collapse_line_separated_4lang_with_trailing_url():
    msg = (
        "珍字集覽的字表小更新：異體字標籤後面會用「→」指出原字，同形異字則用「≠」標出已編碼字。\n"
        "珍字集覽 字表 小更新: 異體字(이체자) 標籤 뒤에 「→」로 原字를, 同形異字(동형이자)는 「≠」로 보여 줍니다.\n"
        "珍字集覧の一覧を少し更新しました。異体字のタグには「→」で元の字を、同形異字には「≠」で既存の字を添えています。\n"
        "Small Rare Character Compendium update: variant tags now point to their source character with →, and homograph tags show ≠.\n"
        "https://rare.glyphatlas.org/zh-Hant?filter=variant ✴️"
    )
    assert multilingual.collapse_multilingual_to_chinese(msg) == (
        "珍字集覽的字表小更新：異體字標籤後面會用「→」指出原字，同形異字則用「≠」標出已編碼字。\n"
        "https://rare.glyphatlas.org/zh-Hant?filter=variant ✴️"
    )


def test_collapse_multiline_blocks_does_not_duplicate_url_already_in_zh():
    msg = (
        "【漢字檢索新增「略字」頁】https://han.mkpo.li/abbreviations\n"
        "收錄珍字集覽「略字・簡化字」類398條記錄。提案：渚。\n\n"
        "【漢字檢索에 「略字」 頁面 追加】https://han.mkpo.li/abbreviations\n"
        "珍字集覽 「略字・簡化字」 類 記錄 398件을 收錄. 提案: 渚.\n\n"
        "【漢字検索に「略字」ページを追加】https://han.mkpo.li/abbreviations\n"
        "珍字集覧の「略字・簡化字」に分類された398件を収録。提案：渚さん。\n\n"
        "[New on Han Input: Abbreviations] https://han.mkpo.li/abbreviations\n"
        "398 Rare Character Compendium records filed as abbreviations (略字). Proposed by 渚. ✴️"
    )
    assert multilingual.collapse_multilingual_to_chinese(msg) == (
        "【漢字檢索新增「略字」頁】https://han.mkpo.li/abbreviations\n"
        "收錄珍字集覽「略字・簡化字」類398條記錄。提案：渚。 ✴️"
    )


def test_collapse_preserves_shared_citation_footer_and_handles_han_heavy_english():
    msg = (
        "字形大圖譜：路線圖新增九部書：聖濟總錄、普濟方、醫宗金鑑、針灸甲乙經、針灸大成、遵生八牋、四民月令、耒耜經、四時纂要。\n\n"
        "字形大圖譜: 路線圖에 九部 書를 追加했습니다. 聖濟總錄·普濟方·醫宗金鑑·針灸甲乙經·針灸大成·遵生八牋·四民月令·耒耜經·四時纂要입니다.\n\n"
        "字形大図譜：ロードマップに九部の書を追加しました。聖濟總錄・普濟方・醫宗金鑑・針灸甲乙經・針灸大成・遵生八牋・四民月令・耒耜經・四時纂要です。\n\n"
        "Glyph Atlas: the Roadmap now carries nine new works—聖濟總錄, 普濟方, 醫宗金鑑, 針灸甲乙經, 針灸大成, 遵生八牋, 四民月令, 耒耜經 and 四時纂要 from NLC and CADAL.\n\n"
        "漢字吧《楝亭五種》宋本廣韻 · 21、43、63 · 2026-12-20\n"
        "https://www.hanzi8.com/book_guangyun_liantingwuzhong/p21"
    )
    assert multilingual.collapse_multilingual_to_chinese(msg) == (
        "字形大圖譜：路線圖新增九部書：聖濟總錄、普濟方、醫宗金鑑、針灸甲乙經、針灸大成、遵生八牋、四民月令、耒耜經、四時纂要。\n\n"
        "漢字吧《楝亭五種》宋本廣韻 · 21、43、63 · 2026-12-20\n"
        "https://www.hanzi8.com/book_guangyun_liantingwuzhong/p21"
    )


def test_collapse_handles_quoted_kana_in_chinese_and_english():
    msg = (
        "IDS工坊已上線：リ、ユ、コ、ス 等假名作為部件名時，現在會畫成對應的漢字部件，例如 ⿰リ帚 畫成帰。\n\n"
        "IDS工坊에 反映했습니다. リ, ユ, コ, ス 같은 假名을 部件名으로 쓰면 該當 漢字 部件으로 그립니다.\n\n"
        "IDS工坊に反映しました。リ、ユ、コ、スなどの仮名を部品名として使うと、対応する漢字部品で描画されます。\n\n"
        "Live on IDS Workshop: kana component names like リ, ユ, コ, ス now render as their corresponding Han components. ✨"
    )
    assert multilingual.collapse_multilingual_to_chinese(msg) == (
        "IDS工坊已上線：リ、ユ、コ、ス 等假名作為部件名時，現在會畫成對應的漢字部件，例如 ⿰リ帚 畫成帰。 ✨"
    )


def test_collapse_handles_multi_paragraph_per_language_broadcast():
    msg = (
        "切字和辨字都在本機跑，整本書跑下來不用逐頁消耗聊天額度。\n\n"
        "《廣韻》楝亭本509張書影已全部跑過，其中466張能定位欄位。\n\n"
        "切字와 辨字 모두 로컬에서 實行하므로 聊天 限度를 消耗하지 않습니다.\n\n"
        "《廣韻》 楝亭本 509張을 모두 處理하여 466張에서 欄位를 定位했습니다.\n\n"
        "切り出しと文字認識はどちらもローカルで実行するため、チャット枠を消費しません。\n\n"
        "『廣韻』楝亭本509ページをすべて処理し、466ページで欄を特定できました。\n\n"
        "Both cropping and recognition run locally, so processing a full book uses no chat quota.\n\n"
        "All 509 scans of the Lianting Guangyun have been processed, with columns located on 466 pages. ✨"
    )
    assert multilingual.collapse_multilingual_to_chinese(msg) == (
        "切字和辨字都在本機跑，整本書跑下來不用逐頁消耗聊天額度。\n\n"
        "《廣韻》楝亭本509張書影已全部跑過，其中466張能定位欄位。 ✨"
    )


def test_collapse_preserves_english_citation_footer():
    msg = (
        "字形大圖譜已新增明代刻本切圖。\n\n"
        "字形大圖譜에 明代 刻本 切圖를 追加했습니다.\n\n"
        "字形大図譜に明代刻本の切り出しを追加しました。\n\n"
        "Glyph Atlas has added crops from the Ming woodblock edition.\n\n"
        "Source: The Example Archive · December 2026 https://example.org/source"
    )
    assert multilingual.collapse_multilingual_to_chinese(msg) == (
        "字形大圖譜已新增明代刻本切圖。\n\n"
        "Source: The Example Archive · December 2026 https://example.org/source"
    )


def test_collapse_leaves_non_4lang_messages_unchanged():
    # Single-language Chinese
    zh_only = "大家好，今天更新了字形大圖譜的切圖資料。"
    assert multilingual.collapse_multilingual_to_chinese(zh_only) == zh_only

    # 4 Chinese paragraphs (not 4 languages)
    four_zh = "第一段中文說明。\n\n第二段中文說明。\n\n第三段中文說明。\n\n第四段中文說明。"
    assert multilingual.collapse_multilingual_to_chinese(four_zh) == four_zh

    # Bilingual ZH + EN only (not 4 languages)
    bilingual = "字形大圖譜已更新。\n\nGlyph Atlas has been updated with new headword crops."
    assert multilingual.collapse_multilingual_to_chinese(bilingual) == bilingual

    # Single-language English
    en_only = "Hello everyone, check out the new release on Glyph Atlas!"
    assert multilingual.collapse_multilingual_to_chinese(en_only) == en_only

    # Message ending with IDS operator (not treated as trailing emoji)
    ids_msg = "這個字的構字式結尾是 ⿰"
    assert multilingual.collapse_multilingual_to_chinese(ids_msg) == ids_msg


def test_config_loads_chinese_only_announcements_default_and_override(tmp_path: Path):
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
incoming = "#zh:example.org"

[[room]]
alias = "#zh:example.org"
label = "zh"
"""
    default_path = tmp_path / "default.toml"
    default_path.write_text(base, encoding="utf-8")
    assert config.load(default_path).chinese_only_announcements is True

    disabled_path = tmp_path / "disabled.toml"
    disabled_path.write_text("chinese_only_announcements = false\n" + base, encoding="utf-8")
    assert config.load(disabled_path).chinese_only_announcements is False

    bad_path = tmp_path / "bad.toml"
    bad_path.write_text('chinese_only_announcements = "yes"\n' + base, encoding="utf-8")
    with pytest.raises(config.ConfigError, match="chinese_only_announcements must be a boolean"):
        config.load(bad_path)

    # Verify config.example.toml places chinese_only_announcements at root scope.
    example = Path(__file__).resolve().parents[1] / "deploy" / "config.example.toml"
    example_text = example.read_text(encoding="utf-8").replace(
        "# chinese_only_announcements = true",
        "chinese_only_announcements = false",
    )
    example_copy = tmp_path / "example.toml"
    example_copy.write_text(example_text, encoding="utf-8")
    assert config.load(example_copy).chinese_only_announcements is False


def test_relay_collapses_4lang_announcement_and_skips_translation(tmp_path: Path):
    async def go():
        persona = PersonaConfig(
            name="fish",
            matrix_users=("@bigfatfish:example.org",),
            app_id="p_app",
            app_secret="p_sec",
            group="G_FISH",
            strip_prefix=True,
        )
        t_cfg = TranslateConfig(
            enabled=True,
            url="http://127.0.0.1:29340/translate",
            token="tok",
            label="譯",
        )
        cfg = _make_cfg(tmp_path, translate_cfg=t_cfg, personas=(persona,))
        store = Store(cfg.state_path)
        qq = _FakeQQ()
        fish_qq = _FakeQQ()
        relay = Relay(cfg, store, _FakeMatrix(), qq, persona_clients={"fish": fish_qq})
        relay._labels["!zh:example.org"] = "zh"
        relay._labels["!atlas:example.org"] = "atlas"
        relay._incoming = "!zh:example.org"
        relay._tagged = True

        body = (
            "IDS工坊已上線：リ、ユ、コ、ス 等假名作為部件名時，現在會畫成對應的漢字部件。\n\n"
            "IDS工坊에 反映했습니다. リ, ユ, コ, ス 같은 假名을 部件名으로 쓰면 該當 漢字 部件으로 그립니다.\n\n"
            "IDS工坊に反映しました。リ、ユ、コ、スなどの仮名を部品名として使うと、対応する漢字部品で描画されます。\n\n"
            "Live on IDS Workshop: kana component names like リ, ユ, コ, ス now render as their corresponding Han components. ✨"
        )
        await relay.handle_matrix_event(
            {
                "type": "m.room.message",
                "room_id": "!atlas:example.org",
                "event_id": "$ann1",
                "sender": "@bigfatfish:example.org",
                "content": {"msgtype": "m.text", "body": body},
            }
        )
        job = relay._queue.get_nowait()
        assert job["group"] == "G_FISH"
        assert (
            job["text"]
            == "[atlas] IDS工坊已上線：リ、ユ、コ、ス 等假名作為部件名時，現在會畫成對應的漢字部件。 ✨"
        )
        # Collapsed announcements skip QQ translation even when Chinese prose quotes kana.
        assert relay._translate.empty()
        store.close()

    asyncio.run(go())


def test_relay_respects_chinese_only_announcements_false(tmp_path: Path):
    async def go():
        cfg = _make_cfg(tmp_path, chinese_only_announcements=False)
        store = Store(cfg.state_path)
        qq = _FakeQQ()
        relay = Relay(cfg, store, _FakeMatrix(), qq)
        relay._labels["!atlas:example.org"] = "atlas"
        relay._incoming = "!zh:example.org"
        relay._tagged = True

        body = (
            "字形大圖譜已更新構形整理的編輯邏輯。\n\n"
            "字形大圖譜의 構形 整理 編輯 方式을 改善했습니다.\n\n"
            "字形大図譜の構形整理の挙動を更新しました。\n\n"
            "Glyph Atlas now overwrites prior conflicting placements atomically. ✨"
        )
        await relay.handle_matrix_event(
            {
                "type": "m.room.message",
                "room_id": "!atlas:example.org",
                "event_id": "$ann2",
                "sender": "@bigfatfish:example.org",
                "content": {"msgtype": "m.text", "body": body},
            }
        )
        job = relay._queue.get_nowait()
        assert "Glyph Atlas now overwrites" in job["text"]
        store.close()

    asyncio.run(go())


def test_relay_collapses_4lang_edit(tmp_path: Path):
    async def go():
        cfg = _make_cfg(tmp_path)
        store = Store(cfg.state_path)
        qq = _FakeQQ()
        relay = Relay(cfg, store, _FakeMatrix(), qq)
        relay._labels["!atlas:example.org"] = "atlas"
        relay._incoming = "!zh:example.org"
        relay._tagged = True

        new_body = (
            "字形大圖譜已更新構形整理的編輯邏輯（修正版）。\n\n"
            "字形大圖譜의 構形 整理 編輯 方式을 改善했습니다(修正版).\n\n"
            "字形大図譜の構形整理の挙動を更新しました（修正版）。\n\n"
            "Glyph Atlas now overwrites prior conflicting placements atomically (updated). ✨"
        )
        await relay.handle_matrix_event(
            {
                "type": "m.room.message",
                "room_id": "!atlas:example.org",
                "event_id": "$edit1",
                "sender": "@bigfatfish:example.org",
                "origin_server_ts": 1_700_000_005_000,
                "content": {
                    "msgtype": "m.text",
                    "body": f"* {new_body}",
                    "m.relates_to": {"rel_type": "m.replace", "event_id": "$orig1"},
                    "m.new_content": {"msgtype": "m.text", "body": new_body},
                },
            }
        )
        job = relay._queue.get_nowait()
        assert job["kind"] == "edit"
        assert job["text"] == "[M] [atlas] 大肥魚: 字形大圖譜已更新構形整理的編輯邏輯（修正版）。 ✨"
        store.close()

    asyncio.run(go())
