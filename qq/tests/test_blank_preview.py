"""A link preview for QQ leaves out a picture that is one flat color."""

import asyncio
import io
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

from qq_bridge import og
from qq_bridge.fit import is_blank
from test_relay import FakeQQ, make_relay

# Page 1 of the scan of 蠻司合誌 (CADAL01025929) as Wikimedia Commons serves it: a blank cover, every pixel the same color.
COVER_FILE = (Path(__file__).parent / "data" / "blank-cover.jpg").read_bytes()
COVER = Image.open(io.BytesIO(COVER_FILE)).convert("RGB")
URL = "https://commons.wikimedia.org/wiki/File:CADAL01025929_紹興先正遺書·蠻司合誌.djvu"


def packed(image, kind="JPEG", **options):
    out = io.BytesIO()
    image.save(out, kind, **options)
    return out.getvalue()


def with_line():
    page = COVER.copy()
    ImageDraw.Draw(page).line((900, 40, 900, 400), fill=(60, 50, 40), width=3)
    return page


def pale_page():
    """A nearly white page with one small line of light gray text."""
    page = Image.new("RGB", (960, 1680), (250, 249, 246))
    ImageDraw.Draw(page).text((430, 820), "- 1 -", fill=(205, 204, 200))
    return page


def deep_gray():
    """A 16-bit diagram, whose values all lie above what 8 bits hold."""
    diagram = Image.new("I;16", (128, 128), 1000)
    diagram.paste(50000, (30, 30, 90, 90))
    return diagram


def icon():
    shape = Image.new("RGBA", (64, 64), (255, 255, 255, 0))
    ImageDraw.Draw(shape).ellipse((8, 8, 56, 56), fill=(255, 255, 255, 255))
    return shape


@pytest.mark.parametrize("data, blank", [
    (COVER_FILE, True),
    (packed(Image.new("L", (200, 300), 255), "PNG"), True),
    (packed(with_line()), False),
    (packed(pale_page()), False),
    (packed(icon(), "PNG"), False),
    (packed(COVER, "GIF", save_all=True, append_images=[with_line()]), False),
    (packed(deep_gray(), "PNG"), False),
    (packed(Image.new("L", (5000, 5000), 128), "PNG"), False),
    (b"not a picture", False),
])
def test_what_counts_as_blank(data, blank):
    assert is_blank(data) is blank


@pytest.mark.parametrize("picture, sent", [(COVER_FILE, 0), (packed(with_line()), 1), (packed(pale_page()), 1)])
def test_only_the_blank_cover_is_left_out_of_the_preview(tmp_path, monkeypatch, picture, sent):
    async def fake_download(_session, _url):
        return picture, "image/jpeg"

    monkeypatch.setattr(og, "download_image", fake_download)
    qq = FakeQQ()
    relay, store = make_relay(tmp_path, qq)
    card = og.Card(url=URL, title="File:紹興先正遺書·蠻司合誌.djvu", description="", site_name="", image="https://thumb.wikimedia.org/page1-960px.jpg")
    assert asyncio.run(relay._send_og_card(card, "G")) is True
    assert len(qq.sent) == 1 and len(qq.media) == sent
    store.close()
