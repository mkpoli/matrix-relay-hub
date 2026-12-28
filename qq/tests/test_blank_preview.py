"""A link preview for QQ leaves out a picture that is one flat color."""

import asyncio
import io

import pytest
from PIL import Image, ImageDraw

from qq_bridge import og
from qq_bridge.fit import is_blank
from test_relay import FakeQQ, make_relay

# Page 1 of a Commons scan of 蠻司合誌, a blank cover: 960 x 1680, every pixel this color.
COVER = Image.new("RGB", (960, 1680), (227, 208, 165))
URL = "https://commons.wikimedia.org/wiki/File:CADAL01025929_紹興先正遺書·蠻司合誌.djvu"


def packed(image, kind="JPEG", **options):
    out = io.BytesIO()
    image.save(out, kind, **options)
    return out.getvalue()


def with_line():
    page = COVER.copy()
    ImageDraw.Draw(page).line((900, 40, 900, 400), fill=(60, 50, 40), width=3)
    return page


def icon():
    shape = Image.new("RGBA", (64, 64), (255, 255, 255, 0))
    ImageDraw.Draw(shape).ellipse((8, 8, 56, 56), fill=(255, 255, 255, 255))
    return shape


@pytest.mark.parametrize("data, blank", [
    (packed(COVER), True),
    (packed(Image.new("L", (200, 300), 255), "PNG"), True),
    (packed(with_line()), False),
    (packed(icon(), "PNG"), False),
    (packed(COVER, "GIF", save_all=True, append_images=[with_line()]), False),
    (b"not a picture", False),
])
def test_what_counts_as_blank(data, blank):
    assert is_blank(data) is blank


@pytest.mark.parametrize("page, pictures", [(COVER, 0), (with_line(), 1)])
def test_the_preview_of_a_blank_cover_is_text_only(tmp_path, monkeypatch, page, pictures):
    async def fake_download(_session, _url):
        return packed(page), "image/jpeg"

    monkeypatch.setattr(og, "download_image", fake_download)
    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    card = og.Card(url=URL, title="File:紹興先正遺書·蠻司合誌.djvu", description="", site_name="", image="https://thumb.wikimedia.org/page1-960px.jpg")
    assert asyncio.run(relay._send_og_card(card, "G")) is True
    assert len(qq.sent) == 1 and len(qq.media) == pictures
    store.close()
