from qq_bridge.formatting import (
    CustomEmoji,
    chunk,
    extract_custom_emojis,
    extract_face_ids,
    format_reaction_key,
    render_qq_text,
    replace_faces,
    strip_leading_mentions,
    strip_reply_fallback,
    utf16_length,
)


def record_text(raw, mentions, domain, **options):
    """The text of a forwarded record, its marks checked and left out, and its HTML."""
    from qq_bridge.forwarded import read_record, render_part

    record = read_record(raw, mentions, domain, **options)
    body, markup = render_part(record.lines, record.title, 1, 1)
    start, *lines, end = body.split("\n")
    assert (start, end) == (f"轉發的聊天記錄 · {record.title}", "（轉發到此為止）")
    return "\n".join([f"[{record.title}]", *lines]), markup


def test_mention_becomes_pill():
    body, html = render_qq_text(
        "你好 <@7A3B9C1D5E2F4A6B8C0D1E3F5A7B9C2D>",
        [{"member_openid": "7A3B9C1D5E2F4A6B8C0D1E3F5A7B9C2D", "username": "小明"}],
        "example.org",
    )
    assert body == "你好 @小明"
    assert "matrix.to/#/@qq_7a3b9c1d5e2f4a6b8c0d1e3f5a7b9c2d:example.org" in html
    assert "@小明" in html


def test_bot_mention_is_left_out():
    mentions = [
        {"member_openid": "B0T", "username": "Glyph Atlas Matrix", "is_you": True},
        {"member_openid": "OTHER", "username": "Helper", "bot": True},
        {"member_openid": "M1", "username": "小明"},
    ]
    body, html = render_qq_text("<@B0T> 是 <@OTHER>，<@M1>", mentions, "example.org")
    assert body == "是 ，@小明"
    assert "Glyph Atlas" not in html and "Helper" not in html
    assert render_qq_text("<@B0T>", mentions, "example.org") == ("", "")
    assert render_qq_text("看这个 <@B0T>\n\n下一段", mentions, "example.org")[0] == "看这个 \n\n下一段"


def test_mention_all():
    body, html = render_qq_text("<@all> 开会", [], "example.org")
    assert body == "@全体成员 开会"
    assert "<strong>@全体成员</strong>" in html


def test_unknown_mention_uses_openid_prefix():
    body, _ = render_qq_text("<@DEADBEEF>", [], "example.org")
    assert body == "@DEADBEEF"


def test_newlines_become_breaks():
    body, html = render_qq_text("one\ntwo", [], "example.org")
    assert body == "one\ntwo"
    assert html == "one<br/>two"


def test_html_is_escaped():
    _, html = render_qq_text("<script>x</script> & <@all>", [], "example.org")
    assert "&lt;script&gt;" in html
    assert "&amp;" in html


def test_strip_reply_fallback():
    body = "> <@alice:example.org> hello\n\nworld"
    assert strip_reply_fallback(body) == "world"


def test_strip_reply_fallback_leaves_quotes_in_text():
    body = ">not a fallback\nstill here"
    assert strip_reply_fallback(body) == body


def test_a_message_that_is_a_quote_is_kept():
    body = "> 자음\n> \n> ㄱ  1획\n> ㅋ  2획  *ㄱ에 1획을 더한 글자\n\n"
    assert strip_reply_fallback(body) == body


def test_a_crlf_or_indented_reply_fallback_is_dropped():
    assert strip_reply_fallback("> <@a:b.org> hi\r\n\r\nreply") == "reply"
    assert strip_reply_fallback(" > <@a:b.org> hi\n\nreply") == "reply"


def test_an_emote_reply_fallback_is_dropped():
    assert strip_reply_fallback("> * <@alice:example.org> waves\n\nhi") == "hi"


def test_chunk_keeps_all_text():
    text = "a" * 100 + "\n" + "b" * 100
    parts = chunk(text, limit=120)
    assert "".join(parts).replace("\n", "") == text.replace("\n", "")
    assert all(len(part) <= 120 for part in parts)


def test_strip_leading_mentions():
    assert strip_leading_mentions("<@ABC> !qq bind test") == "!qq bind test"
    assert strip_leading_mentions(" <@ABC>  <@DEF> hello") == "hello"
    assert strip_leading_mentions("@机器人1906093836 !qq id") == "!qq id"
    assert strip_leading_mentions("!qq id") == "!qq id"


def test_is_edit():
    from qq_bridge.relay import is_edit

    assert is_edit({"m.new_content": {"body": "new"}}) is True
    assert is_edit({"m.relates_to": {"rel_type": "m.replace", "event_id": "$orig"}}) is True
    assert is_edit({"body": "hello"}) is False
    assert is_edit({"body": "hi", "m.relates_to": {"rel_type": "m.thread"}}) is False


def test_face_markup_becomes_emoji():
    raw = '<faceType=1,faceId="0",ext="eyJ0ZXh0IjoiIn0=">'
    assert replace_faces(raw) == "😲"


def test_face_markup_uses_ext_text():
    raw = '<faceType=4,faceId="",ext="eyJ0ZXh0IjoiW+a7oeWktOmXruWPt10ifQ==">'
    assert replace_faces(raw) == "[满头问号]"


def test_face_name_without_brackets_gains_them():
    raw = '<faceType=6,faceId="14",ext="eyJ0ZXh0Ijoi5pac55y856yRIn0=">'
    assert replace_faces(raw) == "[斜眼笑]"


def test_unknown_face_is_labelled():
    assert replace_faces('<faceType=6,faceId="999",ext="eyJ0ZXh0IjoiIn0=">') == "[表情]"


def test_face_survives_render():
    body, _ = render_qq_text('<faceType=1,faceId="0",ext="eyJ0ZXh0IjoiIn0="> 你好', [], "example.org")
    assert body == "😲 你好"


def test_face_ids_are_collected():
    raw = 'a <faceType=1,faceId="0",ext="eyJ0ZXh0IjoiIn0="> b <faceType=1,faceId="12",ext="">'
    assert extract_face_ids(raw) == [0, 12]


def test_sticker_ids_are_not_collected():
    raw = '<faceType=6,faceId="0",ext="eyJ0ZXh0IjoiIn0=">'
    assert extract_face_ids(raw) == []


def test_face_with_image_becomes_inline_emoticon():
    raw = '<faceType=1,faceId="0",ext="eyJ0ZXh0IjoiIn0=">'
    body, html = render_qq_text(raw, [], "example.org", {0: "mxc://example.org/face"})
    assert body == "😲"
    assert 'data-mx-emoticon' in html
    assert 'src="mxc://example.org/face"' in html
    assert 'alt="😲"' in html
    assert html.endswith("😲")


def test_face_without_image_stays_text():
    raw = '<faceType=1,faceId="0",ext="eyJ0ZXh0IjoiIn0=">'
    body, html = render_qq_text(raw, [], "example.org")
    assert body == "😲"
    assert "<img" not in html


def test_sticker_with_an_image_has_no_text_fallback():
    raw = '<faceType=6,faceId="0",ext="eyJ0ZXh0IjoiIn0=">'
    body, html = render_qq_text(raw, [], "example.org", sticker_image=True)
    assert body == ""
    assert html == ""


def test_sticker_without_a_name_is_not_an_emoji():
    raw = '<faceType=6,faceId="0",ext="eyJ0ZXh0IjoiIn0=">'
    assert replace_faces(raw) == "[表情]"


def test_sticker_name_is_kept_without_an_image():
    raw = '<faceType=6,faceId="0",ext="eyJ0ZXh0IjoiW+Wkp+iDhl0ifQ==">'
    body, html = render_qq_text(raw, [], "example.org")
    assert body == "[大胆]"
    assert html == "[大胆]"


def test_sticker_does_not_borrow_a_system_face_image():
    raw = (
        '<faceType=6,faceId="0",ext="eyJ0ZXh0IjoiIn0="> '
        '<faceType=1,faceId="0",ext="eyJ0ZXh0IjoiIn0=">'
    )
    body, html = render_qq_text(
        raw, [], "example.org", {0: "mxc://example.org/face"}
    )
    assert body == "[表情] 😲"
    assert html.count("<img") == 1
    assert 'alt="😲"' in html


def test_sticker_text_does_not_eat_surrounding_text():
    raw = '看这个 <faceType=6,faceId="0",ext="eyJ0ZXh0IjoiIn0="> 好耶'
    body, html = render_qq_text(raw, [], "example.org", sticker_image=True)
    assert body == "看这个  好耶"
    assert "😲" not in body
    assert "<img" not in html


def test_format_reaction_key_handles_emojis_shortcodes_and_mxc():
    assert format_reaction_key("👍") == "👍"
    assert format_reaction_key("  ❤️\n ") == "❤️"
    assert format_reaction_key("  ") == ""
    assert format_reaction_key(None) == ""
    assert format_reaction_key(":party_blob:") == ":party_blob:"
    assert format_reaction_key("mxc://example.org/abc") == "[custom emoji]"
    assert (
        format_reaction_key(
            "mxc://example.org/abc",
            relates={"shortcode": ":party_blob:"},
        )
        == ":party_blob:"
    )
    assert (
        format_reaction_key(
            "mxc://example.org/abc",
            content={"shortcode": "blob"},
        )
        == ":blob:"
    )
    assert (
        format_reaction_key(
            "mxc://example.org/abc",
            content={"com.beeper.reaction.shortcode": ":kusa_lol:"},
        )
        == ":kusa_lol:"
    )
    assert (
        format_reaction_key(
            "mxc://example.org/abc",
            content={"fi.mau.discord.reaction": {"name": "kusa_lol", "id": "123"}},
        )
        == ":kusa_lol:"
    )
    assert format_reaction_key("x" * 150) == ("x" * 100) + "..."


def test_extract_custom_emojis_inline_discord_payload():
    html_body = (
        'tte，何時加的→<img data-mx-emoticon '
        'src="mxc://glyphatlas.org/H4m00AqFfV3mR7dDaaExFXPOxZgmq24Q" '
        'alt=":fumo_reimu_lying:" title=":fumo_reimu_lying:" height="32"/>'
    )
    text, emojis, emoji_only = extract_custom_emojis(html_body)
    assert text == "tte，何時加的→:fumo_reimu_lying:"
    assert emojis == [
        CustomEmoji(
            mxc="mxc://glyphatlas.org/H4m00AqFfV3mR7dDaaExFXPOxZgmq24Q",
            shortcode=":fumo_reimu_lying:",
            animated=False,
        )
    ]
    assert emoji_only is False


def test_extract_custom_emojis_emoji_only_and_animated():
    html_body = (
        '<img data-mx-emoticon data-mau-animated-emoji '
        'src="mxc://example.org/a1" alt=":spin:" title=":spin:" height="32"/> '
        '<img data-mx-emoticon data-mau-animated-emoji '
        'src="mxc://example.org/a1" alt=":spin:" title=":spin:" height="32"/>'
    )
    text, emojis, emoji_only = extract_custom_emojis(html_body)
    assert text == ":spin: :spin:"
    assert emojis == [
        CustomEmoji(mxc="mxc://example.org/a1", shortcode=":spin:", animated=True)
    ]
    assert emoji_only is True


def test_extract_custom_emojis_ignores_mx_reply_and_author_icon():
    html_body = (
        '<mx-reply><blockquote><a href="https://matrix.to/#/!r/$e">In reply to</a> '
        '<img data-mx-emoticon src="mxc://example.org/quoted" alt=":old:"/>'
        "</blockquote></mx-reply>"
        '<p class="discord-embed-author">'
        '<img data-mx-emoticon height="24" src="mxc://example.org/avatar" title="Author icon" alt="">'
        "<span>Author</span></p>"
        'hello <img data-mx-emoticon src="mxc://example.org/new" alt=":wave:"/>'
    )
    text, emojis, emoji_only = extract_custom_emojis(html_body)
    assert emojis == [
        CustomEmoji(mxc="mxc://example.org/new", shortcode=":wave:", animated=False)
    ]
    assert ":old:" not in text
    assert ":wave:" in text
    assert emoji_only is False


def test_extract_custom_emojis_ignores_only_author_icon():
    html_body = (
        '<p class="discord-embed-author">'
        '<img data-mx-emoticon height="24" src="mxc://example.org/avatar" title="Author icon" alt="">'
        "<span>Author</span></p>"
    )
    assert extract_custom_emojis(html_body) == ("", [], False)


def test_extract_custom_emojis_deduplicates_adjacent_alt_and_keeps_links():
    html_body = (
        'see <a href="https://example.com/x">link</a> '
        'and <a href="https://matrix.to/#/!room:example.org/$ev">original</a> '
        'by <a href="https://matrix.to/#/@alice:example.org">Alice</a> '
        'and <a href="https://matrix.to/#/%40bob%3Aexample.org">Bob</a> '
        '<img data-mx-emoticon src="mxc://example.org/f" alt="[变形]"/>[变形]'
    )
    text, emojis, emoji_only = extract_custom_emojis(html_body)
    assert (
        text
        == "see link (https://example.com/x) and original (https://matrix.to/#/!room:example.org/$ev) by Alice and Bob [变形]"
    )
    assert len(emojis) == 1
    assert emoji_only is False


def test_chunk_measures_utf16_code_units():
    text = "😀" * 120
    parts = chunk(text, limit=100)
    assert "".join(parts) == text
    assert all(utf16_length(part) <= 100 for part in parts)


def test_chunk_leaves_a_character_that_would_pass_the_limit():
    text = "a" * 1999 + "😀"
    assert chunk(text, limit=2000) == ["a" * 1999, "😀"]


def test_qq_forwarded_chat_record_deduplicates_doubled_messages_and_groups_sender():
    raw = (
        "[群聊的聊天记录]\n"
        "=== 消息 1 ===\n"
        "[消息内容] 这个的主要问题是今昔文字镜作为一个glyph集\n"
        "[发送者] baysoftware\n\n"
        "=== 消息 2 ===\n"
        "[消息内容] 它的一些字真的只是glyph\n"
        "[发送者] baysoftware\n\n"
        "=== 消息 3 ===\n"
        "[消息内容] 这个的主要问题是今昔文字镜作为一个glyph集\n"
        "[发送者] baysoftware\n\n"
        "=== 消息 4 ===\n"
        "[消息内容] 它的一些字真的只是glyph\n"
        "[发送者] baysoftware\n"
    )
    body, html = record_text(raw, [], "example.org")
    assert body == (
        "[群聊的聊天记录]\n"
        "> baysoftware:\n"
        "> 这个的主要问题是今昔文字镜作为一个glyph集\n"
        "> 它的一些字真的只是glyph"
    )
    assert html == (
        "<p>轉發的聊天記錄 · 群聊的聊天记录</p>"
        "<blockquote><p><strong>baysoftware</strong>:<br/>"
        "这个的主要问题是今昔文字镜作为一个glyph集<br/>"
        "它的一些字真的只是glyph</p></blockquote><p>（轉發到此為止）</p>"
    )


def test_qq_forwarded_chat_record_formats_multiple_senders_and_inline_faces():
    raw = (
        "[群聊的聊天记录]\n"
        "=== 消息 1 ===\n"
        "[消息内容] 第一句\n第二行\n"
        "[发送者] Alice\n\n"
        "=== 消息 2 ===\n"
        '[消息内容] <faceType=1,faceId="0",ext="eyJ0ZXh0IjoiIn0="> 同意\n'
        "[发送者] Bob\n"
    )
    body, html = record_text(raw, [], "example.org")
    assert body == (
        "[群聊的聊天记录]\n"
        "> Alice:\n"
        "> 第一句\n"
        "> 第二行\n"
        ">\n"
        "> Bob: 😲 同意"
    )
    assert "<strong>Alice</strong>:<br/>第一句<br/>第二行" in html
    assert "<strong>Bob</strong>: 😲 同意" in html
    assert "=== 消息" not in body


def test_qq_forwarded_chat_record_preserves_distinct_messages_and_ignores_plain_text():
    distinct = (
        "[群聊的聊天记录]\n"
        "=== 消息 1 ===\n"
        "[消息内容] 早上好\n"
        "[发送者] Alice\n\n"
        "=== 消息 2 ===\n"
        "[消息内容] 晚安\n"
        "[发送者] Alice\n"
    )
    body, _ = record_text(distinct, [], "example.org")
    assert body == "[群聊的聊天记录]\n> Alice:\n> 早上好\n> 晚安"

    not_forward = "[群聊的聊天记录]\n这不是转发结构"
    plain, _ = render_qq_text(not_forward, [], "example.org")
    assert plain == not_forward


def test_qq_forwarded_chat_record_edge_cases():
    # Different timestamps prevent deduplicating genuine repeated messages.
    with_times = (
        "[群聊的聊天记录]\n"
        "=== 消息 1 ===\n[消息内容] hi\n[发送者] Alice\n[时间] 09:00\n\n"
        "=== 消息 2 ===\n[消息内容] hi\n[发送者] Alice\n[时间] 10:00\n"
    )
    body, _ = record_text(with_times, [], "example.org")
    assert body == "[群聊的聊天记录]\n> Alice (09:00): hi\n>\n> Alice (10:00): hi"

    # Literal [发送者] inside multiline content is preserved.
    literal_tag = (
        "[群聊的聊天记录]\n"
        "=== 消息 1 ===\n[消息内容] first\n[发送者] literal\n[发送者] Alice\n"
    )
    body, _ = record_text(literal_tag, [], "example.org")
    assert body == "[群聊的聊天记录]\n> Alice:\n> first\n> [发送者] literal"

    # Nested forward / literal `=== 消息 N ===` bails out instead of misattributing.
    nested = (
        "[群聊的聊天记录]\n"
        "=== 消息 1 ===\n[消息内容] [群聊的聊天记录]\n=== 消息 1 ===\n[消息内容] inner\n[发送者] Bob\n[发送者] Alice\n"
    )
    body, _ = record_text(nested, [], "example.org")
    assert "=== 消息 1 ===" in body

    # Multiline leading bot mentions are stripped before detecting the forward.
    bot_prefixed = (
        "<@B1>\n<@B2>\n[群聊的聊天记录]\n"
        "=== 消息 1 ===\n[消息内容] hi\n[发送者] Alice\n"
    )
    body, _ = record_text(
        bot_prefixed,
        [{"id": "B1", "is_you": True}, {"id": "B2", "bot": True}],
        "example.org",
    )
    assert body == "[群聊的聊天记录]\n> Alice: hi"

    # Attached sticker uses [图片] placeholder instead of duplicating [表情].
    sticker_fwd = (
        "[群聊的聊天记录]\n"
        '=== 消息 1 ===\n[消息内容] <faceType=6,faceId="0",ext="">\n[发送者] Alice\n'
    )
    body, _ = record_text(sticker_fwd, [], "example.org", sticker_image=True)
    assert body == "[群聊的聊天记录]\n> Alice: [图片]"


def test_qq_forwarded_chat_record_deduplicates_volatile_rkey_attachments_and_strips_urls():
    from qq_bridge.formatting import extract_forwarded_attachments, is_trusted_qq_media_url

    raw = (
        "[群聊的聊天记录]\n"
        "=== 消息 1 ===\n"
        "[消息内容] 又是没法避免，汉大第一版检字表字形和正文字头字形不符的情况，𠋾\n"
        "[发送者] 玄晖allen\n"
        "[附件1] 类型:图片 文件名:424C880940CE2A22930A4C581C9E268C.jpg 尺寸:1084x2087 大小:555.6KB "
        "URL:https://multimedia.nt.qq.com.cn/download?appid=1407&fileid=FILE1&rkey=KEY_A&spec=0\n"
        "[附件2] 类型:图片 文件名:E855CB976A8DD1EBA9F12C1D8ED78EFE.jpg 尺寸:1205x670 大小:125.2KB "
        "URL:https://multimedia.nt.qq.com.cn/download?appid=1407&fileid=FILE2&rkey=KEY_B&spec=0\n\n"
        "=== 消息 2 ===\n"
        "[消息内容] 又是没法避免，汉大第一版检字表字形和正文字头字形不符的情况，𠋾\n"
        "[发送者] 玄晖allen\n"
        "[附件1] 类型:图片 文件名:424C880940CE2A22930A4C581C9E268C.jpg 尺寸:1084x2087 大小:555.6KB "
        "URL:https://multimedia.nt.qq.com.cn/download?appid=1407&fileid=FILE1&rkey=KEY_C&spec=0\n"
        "[附件2] 类型:图片 文件名:E855CB976A8DD1EBA9F12C1D8ED78EFE.jpg 尺寸:1205x670 大小:125.2KB "
        "URL:https://multimedia.nt.qq.com.cn/download?appid=1407&fileid=FILE2&rkey=KEY_D&spec=0\n"
    )
    body, html = record_text(raw, [], "example.org")
    assert body == (
        "[群聊的聊天记录]\n"
        "> 玄晖allen: 又是没法避免，汉大第一版检字表字形和正文字头字形不符的情况，𠋾"
    )
    assert "multimedia.nt.qq.com.cn" not in body
    assert "multimedia.nt.qq.com.cn" not in html

    atts = extract_forwarded_attachments(raw)
    assert len(atts) == 2
    assert atts[0]["filename"] == "424C880940CE2A22930A4C581C9E268C.jpg"
    assert atts[0]["width"] == 1084 and atts[0]["height"] == 2087
    assert atts[0]["content_type"] == "image/jpeg"
    assert atts[0]["trusted_qq_media"] is True
    assert atts[1]["filename"] == "E855CB976A8DD1EBA9F12C1D8ED78EFE.jpg"

    # Untrusted URLs are never extracted for download (SSRF guard) and render as safe labels.
    assert is_trusted_qq_media_url("https://multimedia.nt.qq.com.cn/download?fileid=1")
    assert not is_trusted_qq_media_url("http://multimedia.nt.qq.com.cn/download?fileid=1")
    assert not is_trusted_qq_media_url("https://127.0.0.1/secret.jpg")
    assert not is_trusted_qq_media_url("https://evil.example.com/nt.qq.com.cn/a.jpg")
    untrusted_raw = (
        "[群聊的聊天记录]\n"
        "=== 消息 1 ===\n"
        "[消息内容] look\n"
        "[发送者] Eve\n"
        "[附件1] 类型:图片 文件名:x.jpg URL:https://127.0.0.1/secret.jpg\n"
    )
    assert extract_forwarded_attachments(untrusted_raw) == []
    ubody, _ = record_text(untrusted_raw, [], "example.org")
    assert "127.0.0.1" not in ubody
    assert "[图片: x.jpg]" in ubody

    # Mixed valid + URL-less trailing attachment does not leak rkey, malformed port does not crash,
    # query params do not collide, and attachments beyond cap 16 keep filename labels.
    from qq_bridge.formatting import normalize_media_url_key

    assert not is_trusted_qq_media_url("https://qpic.cn:badport/a.jpg")
    assert normalize_media_url_key("https://qpic.cn/f?id=one%26page%3Dtwo") != normalize_media_url_key(
        "https://qpic.cn/f?id=one&page=two"
    )
    mixed = (
        "[群聊的聊天记录]\n=== 消息 1 ===\n[消息内容] hi\n[发送者] Alice\n"
        "[附件1] 类型:图片 文件名:one.jpg URL:https://qpic.cn/one?rkey=secret\n"
        "[附件2] 类型:文件 文件名:missing.txt\n"
    )
    assert len(extract_forwarded_attachments(mixed)) == 1
    mbody, _ = record_text(mixed, [], "example.org")
    assert "rkey=secret" not in mbody and "[文件: missing.txt]" in mbody

    many = "[群聊的聊天记录]\n=== 消息 1 ===\n[消息内容] hi\n[发送者] Alice\n" + "".join(
        f"[附件{i}] 类型:图片 文件名:{i}.jpg URL:https://qpic.cn/{i}\n" for i in range(1, 18)
    )
    assert len(extract_forwarded_attachments(many)) == 16
    assert "[图片: 17.jpg]" in record_text(many, [], "example.org")[0]


def test_trusted_qq_avatar_url_allowlist():
    from qq_bridge.formatting import is_trusted_qq_avatar_url

    assert is_trusted_qq_avatar_url("https://thirdqq.qlogo.cn/g?b=oidb&k=abc&s=100")
    assert is_trusted_qq_avatar_url("https://q.qlogo.cn/qqapp/123/ABC/100")
    assert is_trusted_qq_avatar_url("https://multimedia.nt.qq.com.cn/download?fileid=1")
    assert not is_trusted_qq_avatar_url("http://thirdqq.qlogo.cn/g?b=oidb")
    assert not is_trusted_qq_avatar_url("https://127.0.0.1/avatar.jpg")
    assert not is_trusted_qq_avatar_url("https://evil.example.com/qlogo.cn/a.jpg")


def test_qq_forwarded_chat_record_with_related_quotes_and_animated_images():
    from qq_bridge.formatting import extract_forwarded_attachments

    raw = (
        "[群聊的聊天记录]\n"
        "=== 消息 1 ===\n"
        "[发送者] Alice\n"
        "[附件1] 类型:动图 文件名:anim.bin 尺寸:240x240 大小:931.5KB "
        "URL:https://multimedia.nt.qq.com.cn/download?appid=1407&fileid=F1&rkey=AAA&spec=0\n\n"
        "=== 消息 2 ===\n"
        "[消息内容]  哇 太高科技了\n"
        "[发送者] Bob\n"
        "[关联消息]\n"
        "--- 第1条 ---\n"
        "    [消息内容] [图片]\n"
        "    [消息类型] 引用消息\n\n"
        "=== 消息 3 ===\n"
        "[发送者] Alice\n"
        "[附件1] 类型:动图 文件名:anim.bin 尺寸:240x240 大小:931.5KB "
        "URL:https://multimedia.nt.qq.com.cn/download?appid=1407&fileid=F1&rkey=BBB&spec=0\n\n"
        "=== 消息 4 ===\n"
        "[消息内容]  哇 太高科技了\n"
        "[发送者] Bob\n"
        "[关联消息]\n"
        "--- 第1条 ---\n"
        "    [消息内容] [图片]\n"
        "    [消息类型] 引用消息\n"
    )
    atts = extract_forwarded_attachments(raw)
    assert len(atts) == 1
    assert atts[0]["content_type"] == "image/gif"
    assert atts[0]["width"] == 240
    assert atts[0]["height"] == 240
    assert atts[0]["trusted_qq_media"] is True

    body, html_body = record_text(raw, [], "example.org")
    assert "URL:" not in body
    assert "multimedia.nt.qq.com.cn" not in body
    assert "=== 消息" not in body
    assert body == (
        "[群聊的聊天记录]\n"
        "> Alice: [动图]\n"
        ">\n"
        "> Bob:\n"
        "> ↩ [图片]\n"
        "> 哇 太高科技了"
    )
    assert "<em>↩ [图片]</em><br/>哇 太高科技了" in html_body

    # Literal `[关联消息]` inside `[消息内容]` (followed by `[发送者]`) stays intact.
    literal_related = (
        "[群聊的聊天记录]\n"
        "=== 消息 1 ===\n"
        "[消息内容] hello\n"
        "[关联消息]\n"
        "--- 第1条 ---\n"
        "    [消息内容] fake\n"
        "[发送者] Alice\n"
    )
    lbody, _ = record_text(literal_related, [], "example.org")
    assert "[关联消息]" in lbody
    assert "> Alice:" in lbody

    # Multiple related items, indented `[关联消息]`/`[图片]` continuation lines, face rendering,
    # >60-char truncation, HTML escaping, non-identical-quote dedupe, and `.webp` animated image.
    complex_raw = (
        "[群聊的聊天记录]\n"
        "=== 消息 1 ===\n"
        "[消息内容] reply\n"
        "[发送者] Alice\n"
        "[附件1] 类型:动图 文件名:sticker.webp URL:https://qpic.cn/s1\n"
        "[关联消息]\n"
        "--- 第1条 ---\n"
        "    [消息内容] <script>&</script> <faceType=1,faceId=\"14\",ext=\"\"/>\n"
        "    [图片]\n"
        "    [关联消息]\n"
        "    [消息类型] 引用消息\n"
        "--- 第2条 ---\n"
        "    [消息内容] " + ("长" * 70) + "\n"
        "    [消息类型] 引用消息\n\n"
        "=== 消息 2 ===\n"
        "[消息内容] reply\n"
        "[发送者] Alice\n"
        "[附件1] 类型:动图 文件名:sticker.webp URL:https://qpic.cn/s1\n"
        "[关联消息]\n"
        "--- 第1条 ---\n"
        "    [消息内容] different quote\n"
        "    [消息类型] 引用消息\n"
    )
    catts = extract_forwarded_attachments(complex_raw)
    assert len(catts) == 1 and catts[0]["content_type"] == "image/webp"
    cbody, chtml = record_text(complex_raw, [], "example.org")
    assert "↩ <script>&</script> 😊 [图片] [关联消息]" in cbody
    assert f"↩ {'长' * 59}…" in cbody
    assert "↩ different quote" in cbody
    assert "&lt;script&gt;&amp;&lt;/script&gt;" in chtml


def test_forwarded_record_with_card_type_metadata_extracts_images():
    from qq_bridge.formatting import extract_forwarded_attachments

    raw = (
        "[群聊的聊天记录]\n"
        "=== 消息 1 ===\n"
        "[消息内容] [卡片消息] 图文卡片\n"
        "摘要: [分享帖子] 这字写的相当有水平了！\n"
        "title: 这字写的相当有水平了！\n"
        "jump_url: https://pd.qq.com/qqweb/qunpro/hs?_wv=3\n"
        "tag: 腾讯频道\n"
        "[发送者] What is life\n"
        "[消息类型] 卡片消息\n"
        "[卡片消息] 图文卡片 摘要:[分享帖子] 这字写的相当有水平了！\n\n"
        "=== 消息 2 ===\n"
        "[消息内容] 秋天没了\n"
        "[发送者] 夢迴2010\n\n"
        "=== 消息 3 ===\n"
        "[发送者] 夢迴2010\n"
        "[附件1] 类型:图片 文件名:0DF2AF3A2755580E0ADC062FD42B77C4.jpg 尺寸:720x726 大小:34.8KB "
        "URL:https://multimedia.nt.qq.com.cn/download?appid=1407&fileid=abc&rkey=xyz&spec=0\n"
    )
    atts = extract_forwarded_attachments(raw)
    assert len(atts) == 1
    assert atts[0]["filename"] == "0DF2AF3A2755580E0ADC062FD42B77C4.jpg"
    assert atts[0]["trusted_qq_media"] is True
    body, _ = record_text(raw, [], "example.org")
    assert "What is life" in body
    assert "夢迴2010" in body
    assert "multimedia.nt.qq.com.cn" not in body


def test_strip_discord_embed_html_removes_only_discord_embeds():
    from qq_bridge.formatting import strip_discord_embed_html

    html_with_embed = (
        "<p>串臺了串臺了</p>\n"
        "<p>https://x.com/798145343h/status/2127982818429112794</p>\n"
        '<blockquote class="discord-embed" background-color="#1DA1F2">'
        "<p>embed body</p><blockquote>nested quote</blockquote>"
        "</blockquote>"
    )
    assert strip_discord_embed_html(html_with_embed) == (
        "<p>串臺了串臺了</p>\n"
        "<p>https://x.com/798145343h/status/2127982818429112794</p>"
    )
    normal_quote = "<blockquote><p>user quote</p></blockquote><p>reply</p>"
    assert strip_discord_embed_html(normal_quote) == normal_quote


def test_render_qq_text_with_mentions_resolves_discord_and_matrix_plain_mentions():
    from qq_bridge.formatting import (
        MentionTarget,
        has_plain_at_mention,
        render_qq_text_with_mentions,
        strip_bridge_suffix,
    )

    assert strip_bridge_suffix("小隹 (Discord)") == "小隹"
    assert strip_bridge_suffix("小隹") == "小隹"
    assert has_plain_at_mention("<@M1> hello") is False
    assert has_plain_at_mention("<@M1> <@M2> @小隹 hello") is True
    assert has_plain_at_mention("＠小隹") is True

    mentions = [
        {"id": "U1", "username": "玄晖allen"},
        {"id": "U2", "username": "Syzygy"},
        {"id": "U3", "username": "千千结"},
    ]
    targets = [
        MentionTarget(name="小隹", mxid="@discord_444:example.org"),
        MentionTarget(name="Alice", mxid="@discord_100:example.org", last_active=10.0),
        MentionTarget(name="Alice Smith", mxid="@discord_101:example.org", last_active=5.0),
        MentionTarget(name="a", mxid="@discord_short:example.org"),
    ]
    body, html_body, resolved = render_qq_text_with_mentions(
        "<@U1> <@U2> <@U3> @小隹 晚上开会",
        mentions,
        "example.org",
        mention_targets=targets,
    )
    assert body == "@玄晖allen @Syzygy @千千结 @小隹 晚上开会"
    assert '<a href="https://matrix.to/#/@qq_u1:example.org">@玄晖allen</a>' in html_body
    assert '<a href="https://matrix.to/#/@qq_u2:example.org">@Syzygy</a>' in html_body
    assert '<a href="https://matrix.to/#/@qq_u3:example.org">@千千结</a>' in html_body
    assert '<a href="https://matrix.to/#/@discord_444:example.org">@小隹</a>' in html_body
    assert resolved == ["@discord_444:example.org"]

    # Adjacent CJK, fullwidth ＠, no-space after native <@openid>, longest-prefix, and case-insensitive.
    body2, html2, resolved2 = render_qq_text_with_mentions(
        "<@U1>@小隹 叫一下＠小隹 和 @alice smith 还有 @alice",
        mentions,
        "example.org",
        mention_targets=targets,
    )
    assert body2 == "@玄晖allen@小隹 叫一下@小隹 和 @alice smith 还有 @alice"
    assert '<a href="https://matrix.to/#/@discord_444:example.org">@小隹</a>' in html2
    assert '<a href="https://matrix.to/#/@discord_101:example.org">@alice smith</a>' in html2
    assert '<a href="https://matrix.to/#/@discord_100:example.org">@alice</a>' in html2
    assert resolved2 == [
        "@discord_444:example.org",
        "@discord_101:example.org",
        "@discord_100:example.org",
    ]

    # Emails, URLs, explicit MXIDs, ASCII word continuations, single-char ASCII names, and forwarded logs must NOT match.
    body3, html3, resolved3 = render_qq_text_with_mentions(
        "mail test@Alice.org 名字@Alice.org https://example.org/?@Alice https://x.com/@Alice https://yt.com/@小隹 @Alice:elsewhere.org @Alice2 @a",
        [],
        "example.org",
        mention_targets=targets,
    )
    assert resolved3 == []
    assert "matrix.to" not in html3
    assert (
        body3
        == "mail test@Alice.org 名字@Alice.org https://example.org/?@Alice https://x.com/@Alice https://yt.com/@小隹 @Alice:elsewhere.org @Alice2 @a"
    )

    # Punctuation followed by whitespace or CJK still matches (`@Alice: hi`, `@Alice.`).
    _, _, resolved_punct = render_qq_text_with_mentions(
        "@Alice: hello @Alice. done",
        [],
        "example.org",
        mention_targets=targets,
    )
    assert resolved_punct == ["@discord_100:example.org"]

    fwd = (
        "[群聊的聊天记录]\n"
        "=== 消息 1 ===\n"
        "[发送者] 某人\n"
        "[消息内容] @小隹 旧消息\n"
    )
    assert "matrix.to" not in record_text(fwd, [], "example.org")[1]


def test_render_qq_text_with_mentions_tiebreaks_by_priority_and_recency():
    from qq_bridge.formatting import MentionTarget, render_qq_text_with_mentions

    targets = [
        MentionTarget(name="小隹", mxid="@discord_suffix:example.org", priority=1, last_active=100.0),
        MentionTarget(name="小隹", mxid="@discord_exact:example.org", priority=0, last_active=1.0),
    ]
    _, _, resolved = render_qq_text_with_mentions(
        "@小隹 hi", [], "example.org", mention_targets=targets
    )
    assert resolved == ["@discord_exact:example.org"]

    same_prio = [
        MentionTarget(name="小隹", mxid="@discord_old:example.org", priority=0, last_active=10.0),
        MentionTarget(name="小隹", mxid="@discord_new:example.org", priority=0, last_active=50.0),
    ]
    _, _, resolved2 = render_qq_text_with_mentions(
        "@小隹 hi", [], "example.org", mention_targets=same_prio
    )
    assert resolved2 == ["@discord_new:example.org"]


def test_extract_qq_faces_face_only_and_dedup():
    from qq_bridge.formatting import QQFace, extract_qq_faces

    # Single face: 拜谢 (faceId=297)
    baixie = '<faceType=1,faceId="297",ext="eyJ0ZXh0Ijoi5ouc6LCiIn0=">'
    faces, face_only = extract_qq_faces(baixie)
    assert faces == [QQFace(297, "[拜谢]")]
    assert face_only is True

    # Repeated same face deduplicates while staying face_only
    faces2, face_only2 = extract_qq_faces(f"  {baixie} {baixie}  ")
    assert faces2 == [QQFace(297, "[拜谢]")]
    assert face_only2 is True

    # Multiple distinct faces
    smile = '<faceType=1,faceId="14",ext="eyJ0ZXh0Ijoi5b6u56yRIn0=">'
    faces3, face_only3 = extract_qq_faces(f"{baixie}{smile}")
    assert faces3 == [QQFace(297, "[拜谢]"), QQFace(14, "[微笑]")]
    assert face_only3 is True

    # Leading bot mention is stripped and still counts as face_only
    faces4, face_only4 = extract_qq_faces(
        f"<@BOT1> {baixie}",
        mentions=[{"id": "BOT1", "username": "bot", "bot": True}],
    )
    assert faces4 == [QQFace(297, "[拜谢]")]
    assert face_only4 is True


def test_extract_qq_faces_mixed_text_mentions_and_forwarded():
    from qq_bridge.formatting import QQFace, extract_qq_faces

    baixie = '<faceType=1,faceId="297",ext="eyJ0ZXh0Ijoi5ouc6LCiIn0=">'

    # Mixed text + face
    faces, face_only = extract_qq_faces(f"谢谢 {baixie}")
    assert faces == [QQFace(297, "[拜谢]")]
    assert face_only is False

    # Non-bot mention + face
    faces2, face_only2 = extract_qq_faces(
        f"<@USER1> {baixie}",
        mentions=[{"id": "USER1", "username": "Alice"}],
    )
    assert faces2 == [QQFace(297, "[拜谢]")]
    assert face_only2 is False

    # faceType=6 sticker is not a system face
    sticker = '<faceType=6,faceId="0",ext="eyJ0ZXh0IjoiIn0=">'
    assert extract_qq_faces(sticker) == ([], False)

    # faceType=4 with empty faceId cannot resolve a mirror image
    empty_id = '<faceType=4,faceId="",ext="eyJ0ZXh0IjoiW+a7oeWktOmXruWPt10ifQ==">'
    assert extract_qq_faces(f"{baixie}{empty_id}") == ([QQFace(297, "[拜谢]")], False)

    # Forwarded chat record returns empty so quoted faces stay inline
    forwarded = (
        "[转发聊天记录]\n"
        "=== 消息 1 ===\n"
        f"[消息内容] {baixie}\n"
        "[发送者] Alice\n"
    )
    assert extract_qq_faces(forwarded) == ([], False)


def test_extract_bracketed_qq_faces_known_and_face_only():
    from qq_bridge.formatting import QQFace, extract_bracketed_qq_faces

    assert extract_bracketed_qq_faces("[斜眼笑]") == ([QQFace(178, "[斜眼笑]")], True)
    assert extract_bracketed_qq_faces("[斜眼笑][微笑]") == (
        [QQFace(178, "[斜眼笑]"), QQFace(14, "[微笑]")],
        True,
    )
    assert extract_bracketed_qq_faces("  [斜眼笑]  [微笑]  ") == (
        [QQFace(178, "[斜眼笑]"), QQFace(14, "[微笑]")],
        True,
    )
    assert extract_bracketed_qq_faces("[斜眼笑] [斜眼笑]") == (
        [QQFace(178, "[斜眼笑]")],
        True,
    )
    assert extract_bracketed_qq_faces("[Doge] [ok]") == (
        [QQFace(179, "[doge]"), QQFace(124, "[OK]")],
        True,
    )


def test_extract_bracketed_qq_faces_mixed_and_unknown_safe():
    from qq_bridge.formatting import QQFace, extract_bracketed_qq_faces

    assert extract_bracketed_qq_faces("哈哈哈 [斜眼笑]") == (
        [QQFace(178, "[斜眼笑]")],
        False,
    )
    assert extract_bracketed_qq_faces("[图片]") == ([], False)
    assert extract_bracketed_qq_faces("[1]") == ([], False)
    assert extract_bracketed_qq_faces("[动画表情] [TODO]") == ([], False)
    assert extract_bracketed_qq_faces("[图片] [斜眼笑]") == (
        [QQFace(178, "[斜眼笑]")],
        False,
    )
    assert extract_bracketed_qq_faces("[OK](https://example.com)") == ([], False)
    assert extract_bracketed_qq_faces("[[斜眼笑]]") == ([], False)
    assert extract_bracketed_qq_faces(r"\[微笑]") == ([], False)
    assert extract_bracketed_qq_faces("`[微笑]`") == ([], False)
    assert extract_bracketed_qq_faces("```\n[微笑]\n```") == ([], False)
    assert extract_bracketed_qq_faces("~~~\n[微笑]\n~~~") == ([], False)
    assert extract_bracketed_qq_faces("````\n```\n[微笑]\n```\n````") == ([], False)
    assert extract_bracketed_qq_faces("`` `[微笑]` ``") == ([], False)
    assert extract_bracketed_qq_faces("~~~\n[微笑]\n```\n[大哭]") == ([], False)
    assert extract_bracketed_qq_faces("`unclosed [微笑]") == (
        [QQFace(14, "[微笑]")],
        False,
    )
    assert extract_bracketed_qq_faces("`[微笑]` [斜眼笑]") == (
        [QQFace(178, "[斜眼笑]")],
        False,
    )
    assert extract_bracketed_qq_faces("`x` [微笑] " * 4000) == (
        [QQFace(14, "[微笑]")],
        False,
    )
    assert extract_bracketed_qq_faces("[斜眼笑") == ([], False)
    assert extract_bracketed_qq_faces("[]") == ([], False)
    assert extract_bracketed_qq_faces("[ 斜眼笑 ]") == ([], False)


def test_format_discord_forward_reformats_mautrix_discord_blockquotes():
    from qq_bridge.formatting import format_discord_forward

    plain = (
        "> ↷ Forwarded\n"
        ">\n"
        "> 感覺成化內府本是有想過正字，但無奈力不從心\n"
        ">\n"
        "> https://matrix.to/#/!p6_lnZVhtbE6MQBaiOiuhmjRffza6M-b0s6khTG5Qog/$DIsgim9_bBBXKFQTEe6BUXFDVgfHO1gLC9lQ4JuKzYM"
    )
    assert format_discord_forward(plain) == (
        "↷ 转发\n▎ 感覺成化內府本是有想過正字，但無奈力不從心"
    )

    room_link_footer = (
        "> ↷ Forwarded\n"
        "> \n"
        "> line one\n"
        "> \n"
        "> line two\n"
        "> \n"
        "> https://matrix.to/#/!room:example.org • 2026-12-23 01:15 UTC"
    )
    assert format_discord_forward(room_link_footer) == (
        "↷ 转发\n▎ line one\n▎\n▎ line two"
    )

    unknown_channel = (
        "> ↷ Forwarded\n"
        ">\n"
        "> hello\n"
        ">\n"
        "> unknown channel • 2026-12-23 01:15 UTC"
    )
    assert format_discord_forward(unknown_channel) == "↷ 转发\n▎ hello"

    html_extracted = (
        "↷ Forwarded\n"
        "hello :wave:\n"
        "#中文 • 2026-12-23 01:15 UTC (https://matrix.to/#/!room/$ev)"
    )
    formatted_html = (
        "<blockquote><p>↷ Forwarded</p><p>hello <img data-mx-emoticon src='mxc://a/b' alt=':wave:'></p>"
        '<p><a href="https://matrix.to/#/!room/$ev">#中文 • 2026-12-23 01:15 UTC</a></p></blockquote>'
    )
    assert format_discord_forward(html_extracted, formatted_html) == (
        "↷ 转发\n▎ hello :wave:"
    )

    # Normal quotes and plain messages stay untouched
    assert format_discord_forward("> regular quote\n> second line") == (
        "> regular quote\n> second line"
    )
    assert format_discord_forward("plain text mentioning ↷ Forwarded") == (
        "plain text mentioning ↷ Forwarded"
    )
    # Unrelated blockquote later in HTML must not trigger forward stripping
    unrelated = "↷ Forwarded\n> ordinary quote\nhttps://example.org/post • 2026-12-23 01:15 UTC"
    unrelated_html = (
        "<p>↷ Forwarded</p><blockquote><p>ordinary quote</p></blockquote>"
        "<p>https://example.org/post • 2026-12-23 01:15 UTC</p>"
    )
    assert format_discord_forward(unrelated, unrelated_html) == unrelated


def test_localize_systemic_message():
    from qq_bridge.formatting import localize_systemic_message

    # Captionless Telegram forward -> Chinese only, nothing to translate
    assert localize_systemic_message("Forwarded message from NGWU YOH\n\n> ") == (
        "转发自 NGWU YOH 的消息",
        "",
        True,
    )
    assert localize_systemic_message("Forwarded message from NGWU YOH") == (
        "转发自 NGWU YOH 的消息",
        "",
        True,
    )
    # Telegram forward with Chinese body
    assert localize_systemic_message("Forwarded message from Kit Tsang\n\n> 這是產出來的字") == (
        "转发自 Kit Tsang 的消息\n\n> 這是產出來的字",
        "這是產出來的字",
        True,
    )
    # Telegram forward with English body -> header localized, only body translatable
    assert localize_systemic_message("Forwarded message from Kit Tsang\n\n> Hello world") == (
        "转发自 Kit Tsang 的消息\n\n> Hello world",
        "Hello world",
        True,
    )
    # Systemic bridge notices
    assert localize_systemic_message("pinned a message") == ("置顶了一条消息", "", True)
    assert localize_systemic_message('pinned "important notice"') == (
        "置顶了消息：important notice",
        "important notice",
        True,
    )
    assert localize_systemic_message("pinned a message", msgtype="m.text") == (
        "pinned a message",
        "pinned a message",
        False,
    )
    assert localize_systemic_message(
        "created a poll: Which dictionary?\nOption A\nOption B",
        msgtype="m.notice",
    ) == (
        "发起了投票：Which dictionary?\nOption A\nOption B",
        "Which dictionary?\nOption A\nOption B",
        True,
    )
    assert localize_systemic_message(
        "Forwarded message from Alice\n\n> 10 people :wave:",
        sender="@telegram_1:example.org",
        from_html=True,
    ) == (
        "转发自 Alice 的消息\n\n> 10 people :wave:",
        "> 10 people :wave:",
        True,
    )
    assert localize_systemic_message("unpinned a message") == ("取消置顶了一条消息", "", True)
    assert localize_systemic_message("changed the group title to Tangut Study") == (
        "将群名改为 Tangut Study",
        "",
        True,
    )
    assert localize_systemic_message("joined the group") == ("加入了群聊", "", True)
    assert localize_systemic_message("left the group") == ("退出了群聊", "", True)
    assert localize_systemic_message("created a poll: Best dictionary?") == (
        "发起了投票：Best dictionary?",
        "Best dictionary?",
        True,
    )
    # Ordinary user chat stays untouched
    assert localize_systemic_message("he pinned a message yesterday") == (
        "he pinned a message yesterday",
        "he pinned a message yesterday",
        False,
    )
