"""A bot's welcome reaches QQ once and in Chinese, in one post or in several, with its mark or without."""

import asyncio

import pytest

from qq_bridge import multilingual
from qq_bridge.config import TranslateConfig
from qq_bridge.relay import Relay
from qq_bridge.store import Store
from test_multilingual import _FakeMatrix, _FakeQQ, _make_cfg

FISH = "@bigfatfish:example.org"
MARK = "io.github.mkpoli.fish_bot.welcome"
CHINESE = "歡迎楊文錦老師來到字形大圖譜！這裡大家聊歷史漢字與各式古文字、罕見字、古書影印本，還有社群一起做的字形工具，像 IDS 工坊、珍字集覽和文獻學書庫。"
# The three posts of 28 December, 5 and 12 seconds apart.
FIRST = (
    CHINESE + " 환영합니다, 楊文錦 님! 이곳에서는 역사 한자와 희귀 글자, 옛 책, 그리고 커뮤니티가 만드는 도구 이야기를 나눕니다. "
    "ようこそ、楊文錦さん！ここでは歴史的な漢字や珍しい字、古書、コミュニティのツールについて話しています。"
)
VIETNAMESE = (
    "Chào mừng 楊文錦 đến với cộng đồng Glyph Atlas — nơi mọi người trò chuyện về chữ Hán cổ, chữ hiếm, sách xưa và các công cụ của cộng đồng."
)
ENGLISH = (
    "Welcome, 楊文錦! Here we talk about historical Han and CJK glyphs, rare characters, old books and the tools we build together — "
    "ask anything, and call me 大肥魚 (「大肥魚，前情提要」 gets a catch-up) 🐳"
)
START = 1_798_443_031_000


def carried(tmp_path, posts, *, sender=FISH):
    """What QQ gets, and what is given to the translation, of posts of (seconds, content)."""

    async def go():
        translation = TranslateConfig(enabled=True, url="http://127.0.0.1:29340/translate", token="tok", label="譯", bot_senders=(FISH,))
        store = Store(tmp_path / "state.sqlite3")
        relay = Relay(_make_cfg(tmp_path, translate_cfg=translation), store, _FakeMatrix(), _FakeQQ())
        relay._labels["!zh:example.org"], relay._labels["!atlas:example.org"] = "zh", "atlas"
        relay._incoming = "!zh:example.org"
        for number, (seconds, content) in enumerate(posts):
            await relay.handle_matrix_event(
                {
                    "type": "m.room.message", "room_id": "!atlas:example.org", "event_id": f"${number}", "sender": sender,
                    "origin_server_ts": START + seconds * 1000, "content": {"msgtype": "m.text", **content},
                }
            )
        sent, translated = [], []
        while not relay._queue.empty():
            sent.append(relay._queue.get_nowait()["text"])
        while not relay._translate.empty():
            translated.append(relay._translate.get_nowait()["text"])
        store.close()
        return sent, translated

    return asyncio.run(go())


def test_the_welcome_of_28_december_arrives_once(tmp_path):
    sent, translated = carried(tmp_path, [(0, {"body": FIRST}), (7, {"body": VIETNAMESE}), (13, {"body": ENGLISH})])
    assert len(sent) == 1 and sent[0].endswith(CHINESE) and translated == []


def test_a_marked_welcome_arrives_in_chinese(tmp_path):
    whole = "\n".join([FIRST, VIETNAMESE, ENGLISH])
    sent, translated = carried(tmp_path, [(0, {"body": whole, MARK: {"zh": CHINESE}, "m.relates_to": {"m.in_reply_to": {"event_id": "$x"}}}), (900, {"body": ENGLISH, MARK: {"zh": ""}})])
    assert len(sent) == 1 and sent[0].endswith(CHINESE) and translated == []


def test_five_languages_in_lines_become_chinese():
    text = "\n".join([CHINESE, "환영합니다, 楊文錦 님! 이곳에서는 옛 책 이야기를 나눕니다.", "ようこそ、楊文錦さん！ここでは珍しい字について話しています。", VIETNAMESE, ENGLISH])
    assert multilingual.collapse_multilingual_to_chinese(text) == f"{CHINESE} 🐳"


@pytest.mark.parametrize(
    "posts",
    [
        [(0, {"body": FIRST}), (61, {"body": ENGLISH})],
        [(0, {"body": FIRST}), (5, {"body": ENGLISH, "m.relates_to": {"m.in_reply_to": {"event_id": "$x"}}})],
        [(0, {"body": "書影已經上線，請看。"}), (5, {"body": ENGLISH})],
        [(0, {"body": FIRST}), (5, {"body": "書影已經上線，請看。"})],
        [(0, {"body": FIRST}), (5, {"body": "這是英文原文。This is a long English paragraph explaining the historical background of the character variant."})],
        [(0, {"body": CHINESE, MARK: {"zh": CHINESE}}), (10, {"body": "The meeting starts at 20:00 UTC today. Please share your notes in the thread."})],
    ],
)
def test_other_posts_still_arrive(tmp_path, posts):
    assert len(carried(tmp_path, posts)[0]) == 2


def test_an_answer_that_quotes_other_languages_stays_whole(tmp_path):
    answer = {"body": FIRST, "m.relates_to": {"m.in_reply_to": {"event_id": "$x"}}}
    assert "ようこそ" in carried(tmp_path, [(0, answer)])[0][0]


def test_short_examples_are_no_versions():
    assert multilingual.chinese_of_a_bot_post("下面比較同一詞在三種語言裡的說法。おはようございます！안녕하세요, 감사합니다!") is None
    assert multilingual.has_no_chinese("Chào mừng Alice đến với nhóm!")


def test_a_member_s_post_stays_whole(tmp_path):
    sent, _ = carried(tmp_path, [(0, {"body": FIRST}), (5, {"body": ENGLISH, MARK: {"zh": ""}})], sender="@alice:example.org")
    assert len(sent) == 2 and "ようこそ" in sent[0]
