import asyncio
import io
import os
import shutil
import subprocess

import pytest
from PIL import Image

from qq_bridge.fit import QQ_AUDIO, QQ_AUDIO_LIMIT, QQ_FILE, QQ_IMAGE, QQ_VIDEO, TARGET, Unfit, fit_image, prepare

needs_ffmpeg = pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="ffmpeg missing"
)


def _noise_png(width, height, mode="RGB"):
    image = Image.frombytes(mode, (width, height), os.urandom(width * height * len(mode)))
    out = io.BytesIO()
    image.save(out, "PNG")
    return out.getvalue()


def _ffmpeg(*args):
    result = subprocess.run(
        ["ffmpeg", "-v", "error", "-y", *args, "-f", "mp4", "-"],
        capture_output=True,
        check=True,
    )
    return result.stdout


def test_small_image_is_sent_untouched():
    data = _noise_png(64, 64)
    prepared = asyncio.run(prepare(data, "m.image", "image/png", "a.png"))
    assert prepared.data == data
    assert prepared.filename == "a.png"
    assert prepared.file_type == QQ_IMAGE


def test_large_image_becomes_a_jpeg_under_the_limit():
    data = _noise_png(1200, 900)
    limit = len(data) // 4
    prepared = asyncio.run(prepare(data, "m.image", "image/png", "scan.png", limit=limit))
    assert len(prepared.data) <= limit
    assert prepared.filename == "scan.jpg"
    assert Image.open(io.BytesIO(prepared.data)).format == "JPEG"


def test_transparency_is_flattened_onto_white():
    image = Image.new("RGBA", (40, 40), (0, 0, 0, 0))
    out = io.BytesIO()
    image.save(out, "PNG")
    jpeg = fit_image(out.getvalue(), limit=10**6)
    assert Image.open(io.BytesIO(jpeg)).getpixel((20, 20)) == (255, 255, 255)


def test_undecodable_image_does_not_fit():
    with pytest.raises(Unfit, match="not accepted"):
        asyncio.run(prepare(b"x" * 100, "m.image", "", "a.png", limit=10))


def test_refused_image_is_reencoded_even_when_small():
    data = _noise_png(32, 32)
    prepared = asyncio.run(prepare(data, "m.image", "image/png", "a.png", force=True))
    assert prepared.filename == "a.jpg"


def test_oversized_file_does_not_fit():
    with pytest.raises(Unfit, match="too large"):
        asyncio.run(prepare(b"x" * 100, "m.file", "", "a.zip", limit=10))


def test_file_and_audio_above_direct_limit_fit_for_chunked_upload():
    file_data = b"f" * (TARGET + 2 * 1024 * 1024)
    prepared_file = asyncio.run(
        prepare(file_data, "m.file", "application/pdf", "paper.pdf")
    )
    assert prepared_file.data == file_data
    assert prepared_file.filename == "paper.pdf"
    assert prepared_file.file_type == QQ_FILE

    audio_data = b"a" * (TARGET + 1024 * 1024)
    prepared_audio = asyncio.run(
        prepare(audio_data, "m.audio", "audio/mpeg", "voice.mp3")
    )
    assert prepared_audio.data == audio_data
    assert prepared_audio.file_type == QQ_AUDIO

    with pytest.raises(Unfit, match="too large"):
        asyncio.run(
            prepare(b"a" * (QQ_AUDIO_LIMIT + 1), "m.audio", "audio/mpeg", "long.mp3")
        )


def test_huge_image_is_refused_before_decoding():
    image = Image.new("1", (8000, 6000))
    out = io.BytesIO()
    image.save(out, "PNG")
    with pytest.raises(Unfit, match="too large"):
        fit_image(out.getvalue())


def test_large_jpeg_decodes_at_reduced_scale():
    image = Image.new("RGB", (9000, 6000), "gray")
    out = io.BytesIO()
    image.save(out, "JPEG", quality=50)
    jpeg = fit_image(out.getvalue(), limit=10**6)
    assert max(Image.open(io.BytesIO(jpeg)).size) == 2560


def test_exif_rotation_is_applied():
    image = Image.new("RGB", (60, 20), "red")
    exif = Image.Exif()
    exif[0x0112] = 6  # rotate 90° clockwise to display
    out = io.BytesIO()
    image.save(out, "JPEG", exif=exif.tobytes())
    jpeg = fit_image(out.getvalue(), limit=10**6)
    assert Image.open(io.BytesIO(jpeg)).size == (20, 60)


@needs_ffmpeg
@pytest.mark.parametrize("size", ["499x281", "355x640"])
def test_odd_sized_video_transcodes(size):
    data = _ffmpeg(
        "-f", "lavfi", "-i", f"testsrc=s={size}:d=1", "-c:v", "libx264",
        "-pix_fmt", "yuv444p", "-movflags", "frag_keyframe+empty_moov",
    )
    prepared = asyncio.run(prepare(data, "m.video", "video/webm", "v.webm"))
    assert prepared.file_type == QQ_VIDEO


def test_animated_webp_becomes_a_gif_when_ffmpeg_cannot_read_it(monkeypatch):
    from PIL import ImageDraw

    async def unreadable(data, limit):
        raise Unfit("not accepted by QQ")

    monkeypatch.setattr("qq_bridge.fit.fit_video", unreadable)
    frames = [Image.new("RGBA", (160, 160), (0, 0, 0, 0)) for _ in range(4)]
    for index, frame in enumerate(frames):
        ImageDraw.Draw(frame).ellipse(
            (20 + index * 20, 40, 60 + index * 20, 80), fill=(88, 101, 242, 255)
        )
    out = io.BytesIO()
    frames[0].save(out, "WEBP", save_all=True, append_images=frames[1:], duration=60, loop=0)
    data = out.getvalue()
    prepared = asyncio.run(prepare(data, "m.image", "image/webp", "Wave", force=True))
    assert prepared.file_type == QQ_IMAGE
    assert prepared.filename == "Wave.gif"
    with Image.open(io.BytesIO(prepared.data)) as gif:
        assert gif.format == "GIF"
        assert gif.is_animated is True
        assert gif.n_frames == 4
        assert gif.info["duration"] == 60
        assert gif.convert("RGBA").getpixel((0, 0))[3] == 0


def test_fit_gif_clamps_long_durations_skips_apng_poster_and_keeps_one_shot():
    from qq_bridge.fit import fit_gif

    # Long frame delay (> 655,350 ms) would overflow GIF's 16-bit centisecond field.
    long_frames = [Image.new("RGB", (64, 64), color) for color in ("red", "blue")]
    out = io.BytesIO()
    long_frames[0].save(
        out, "WEBP", save_all=True, append_images=long_frames[1:], duration=700_000, loop=0
    )
    gif_data = fit_gif(out.getvalue())
    with Image.open(io.BytesIO(gif_data)) as gif:
        assert gif.n_frames == 2
        assert gif.info["duration"] == 655_350

    # APNG with default_image=True puts a poster at index 0 outside the animation.
    poster = Image.new("RGBA", (64, 64), (255, 0, 0, 255))
    anim = [
        Image.new("RGBA", (64, 64), (0, 0, 255, 255)),
        Image.new("RGBA", (64, 64), (0, 255, 0, 255)),
    ]
    out_apng = io.BytesIO()
    poster.save(
        out_apng, "PNG", save_all=True, append_images=anim, default_image=True, duration=80
    )
    apng_gif = fit_gif(out_apng.getvalue())
    with Image.open(io.BytesIO(apng_gif)) as gif:
        assert gif.n_frames == 2
        assert gif.convert("RGB").getpixel((0, 0)) == (0, 0, 255)

    # One-shot GIF (no loop metadata) must not become an infinite loop.
    out_once = io.BytesIO()
    long_frames[0].save(
        out_once, "GIF", save_all=True, append_images=long_frames[1:], duration=80
    )
    once_gif = fit_gif(out_once.getvalue())
    with Image.open(io.BytesIO(once_gif)) as gif:
        assert "loop" not in gif.info


def test_animation_ffmpeg_cannot_read_falls_back_to_a_frame(monkeypatch):
    async def unreadable(data, limit):
        raise Unfit("not accepted by QQ")

    monkeypatch.setattr("qq_bridge.fit.fit_video", unreadable)
    frames = [Image.frombytes("RGB", (200, 200), os.urandom(120_000)) for _ in range(4)]
    out = io.BytesIO()
    frames[0].save(out, "WEBP", save_all=True, append_images=frames[1:], duration=100)
    data = out.getvalue()
    prepared = asyncio.run(prepare(data, "m.image", "image/webp", "a.webp", limit=len(data) // 2))
    assert prepared.file_type == QQ_IMAGE and prepared.filename == "a.jpg"


@needs_ffmpeg
def test_webm_becomes_mp4():
    webm = subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=s=320x240:d=2",
         "-c:v", "libvpx", "-f", "webm", "-"],
        capture_output=True, check=True,
    ).stdout
    prepared = asyncio.run(prepare(webm, "m.video", "video/webm", "clip.webm"))
    assert prepared.file_type == QQ_VIDEO
    assert prepared.filename == "clip.mp4"
    assert prepared.data[4:8] == b"ftyp"


@needs_ffmpeg
def test_large_video_is_transcoded_under_the_limit():
    data = _ffmpeg(
        "-f", "lavfi", "-i", "nullsrc=s=640x360:d=6,geq=random(1)*255:128:128",
        "-f", "lavfi", "-i", "sine=d=6",
        "-c:v", "libx264", "-preset", "ultrafast", "-b:v", "4000k",
        "-c:a", "aac", "-shortest", "-movflags", "frag_keyframe+empty_moov",
    )
    limit = len(data) // 3
    prepared = asyncio.run(prepare(data, "m.video", "video/mp4", "v.mp4", limit=limit))
    assert len(prepared.data) <= limit


@needs_ffmpeg
def test_video_too_long_for_the_limit_does_not_fit():
    data = _ffmpeg(
        "-f", "lavfi", "-i", "testsrc=s=160x120:d=20:r=5", "-c:v", "libx264",
        "-movflags", "frag_keyframe+empty_moov",
    )
    # 20 s in 100 kB leaves 40 kb/s, below the floor.
    with pytest.raises(Unfit, match="too long"):
        asyncio.run(prepare(data, "m.video", "video/webm", "v.webm", limit=100_000))


@needs_ffmpeg
def test_large_animated_gif_becomes_a_video():
    frames = [Image.frombytes("RGB", (200, 200), os.urandom(120_000)) for _ in range(10)]
    out = io.BytesIO()
    frames[0].save(out, "GIF", save_all=True, append_images=frames[1:], duration=100)
    data = out.getvalue()
    prepared = asyncio.run(prepare(data, "m.image", "image/gif", "cat.gif", limit=len(data) // 2))
    assert prepared.file_type == QQ_VIDEO
    assert prepared.filename == "cat.mp4"


def test_small_apng_converts_to_animated_gif_for_qq():
    poster = Image.new("RGBA", (64, 64), (255, 0, 0, 255))
    anim = [
        Image.new("RGBA", (64, 64), (0, 0, 255, 255)),
        Image.new("RGBA", (64, 64), (0, 255, 0, 0)),
    ]
    out = io.BytesIO()
    poster.save(out, "PNG", save_all=True, append_images=anim, default_image=True, duration=80, loop=0)
    apng = out.getvalue()

    prepared = asyncio.run(prepare(apng, "m.image", "image/apng", "wave.png"))
    assert prepared.file_type == QQ_IMAGE
    assert prepared.filename == "wave.gif"
    with Image.open(io.BytesIO(prepared.data)) as gif:
        assert gif.format == "GIF"
        assert gif.n_frames == 2
        assert gif.info["loop"] == 0

    # Finite APNG play counts map to GIF repeat counts (1 play -> omit loop; 3 plays -> loop=2).
    once_out = io.BytesIO()
    anim[0].save(once_out, "PNG", save_all=True, append_images=anim[1:], duration=80, loop=1)
    once_gif = asyncio.run(prepare(once_out.getvalue(), "m.image", "image/apng", "once.png"))
    with Image.open(io.BytesIO(once_gif.data)) as gif:
        assert "loop" not in gif.info

    thrice_out = io.BytesIO()
    anim[0].save(thrice_out, "PNG", save_all=True, append_images=anim[1:], duration=80, loop=3)
    thrice_gif = asyncio.run(prepare(thrice_out.getvalue(), "m.image", "image/apng", "three.png"))
    with Image.open(io.BytesIO(thrice_gif.data)) as gif:
        assert gif.info["loop"] == 2

    # Static PNG mislabeled image/apng stays untouched.
    static_out = io.BytesIO()
    Image.new("RGBA", (32, 32), (10, 20, 30, 255)).save(static_out, "PNG")
    static_png = static_out.getvalue()
    prepared_static = asyncio.run(prepare(static_png, "m.image", "image/apng", "still.png"))
    assert prepared_static.data == static_png
    assert prepared_static.filename == "still.png"


def test_unfit_or_forced_apng_falls_back_to_video_or_still(monkeypatch):
    def refuse_gif(data, limit):
        raise Unfit("too large for QQ")

    async def fake_video(data, limit):
        return b"\x00\x00\x00\x18ftypmp42"

    monkeypatch.setattr("qq_bridge.fit.fit_video", fake_video)

    frames = [Image.new("RGBA", (64, 64), color) for color in ("red", "blue")]
    out = io.BytesIO()
    frames[0].save(out, "PNG", save_all=True, append_images=frames[1:], duration=80)
    apng = out.getvalue()

    # force=True after QQ refuses the GIF skips GIF and falls back to MP4.
    forced = asyncio.run(prepare(apng, "m.image", "image/apng", "big.apng", force=True))
    assert forced.file_type == QQ_VIDEO
    assert forced.filename == "big.mp4"

    # Unfit GIF also falls back to MP4 without force=True.
    monkeypatch.setattr("qq_bridge.fit.fit_gif", refuse_gif)
    prepared = asyncio.run(prepare(apng, "m.image", "image/apng", "big.apng"))
    assert prepared.file_type == QQ_VIDEO
    assert prepared.filename == "big.mp4"


def test_png_probe_value_error_preserves_passthrough(monkeypatch):
    static_out = io.BytesIO()
    Image.new("RGBA", (16, 16), (1, 2, 3, 255)).save(static_out, "PNG")
    png = static_out.getvalue()

    def raise_metadata_limit(*args, **kwargs):
        raise ValueError("Decompressed Data Too Large")

    monkeypatch.setattr("qq_bridge.fit.Image.open", raise_metadata_limit)
    prepared = asyncio.run(prepare(png, "m.image", "image/png", "icc.png"))
    assert prepared.data == png
    assert prepared.filename == "icc.png"


def test_convert_animated_to_gif_handles_webp_apng_gif_static_and_unfit(monkeypatch):
    from qq_bridge.fit import convert_animated_to_gif

    frames = [Image.new("RGBA", (600, 300), color) for color in ("red", "blue")]

    webp_buf = io.BytesIO()
    frames[0].save(webp_buf, "WEBP", save_all=True, append_images=frames[1:], duration=80, loop=0)
    converted_webp = convert_animated_to_gif(webp_buf.getvalue())
    assert converted_webp is not None
    gif_bytes, width, height = converted_webp
    assert gif_bytes.startswith((b"GIF87a", b"GIF89a"))
    assert (width, height) == (512, 256)
    with Image.open(io.BytesIO(gif_bytes)) as img:
        assert img.is_animated is True
        assert img.n_frames == 2

    apng_buf = io.BytesIO()
    frames[0].save(apng_buf, "PNG", save_all=True, append_images=frames[1:], duration=80, loop=0)
    converted_apng = convert_animated_to_gif(apng_buf.getvalue())
    assert converted_apng is not None
    assert converted_apng[0].startswith((b"GIF87a", b"GIF89a"))
    assert converted_apng[1:] == (512, 256)

    # Already-GIF and static images are returned as None (untouched).
    assert convert_animated_to_gif(gif_bytes) is None
    static_buf = io.BytesIO()
    Image.new("RGBA", (64, 64), "green").save(static_buf, "PNG")
    assert convert_animated_to_gif(static_buf.getvalue()) is None

    # Unfit conversion falls back cleanly to None.
    def refuse_gif(_data, _limit):
        raise Unfit("too large for QQ")

    monkeypatch.setattr("qq_bridge.fit.fit_gif", refuse_gif)
    assert convert_animated_to_gif(apng_buf.getvalue()) is None


def test_fit_gif_webp_finite_loop_budget_and_syntax_error(monkeypatch):
    from qq_bridge.fit import convert_animated_to_gif, fit_gif

    frames = [Image.new("RGBA", (32, 32), color) for color in ("red", "blue")]

    # WebP loop=1 (play once) omits GIF loop; loop=2 (play twice) becomes GIF loop=1.
    once_buf = io.BytesIO()
    frames[0].save(once_buf, "WEBP", save_all=True, append_images=frames[1:], duration=80, loop=1)
    once_gif = fit_gif(once_buf.getvalue())
    with Image.open(io.BytesIO(once_gif)) as img:
        assert "loop" not in img.info

    twice_buf = io.BytesIO()
    frames[0].save(twice_buf, "WEBP", save_all=True, append_images=frames[1:], duration=80, loop=2)
    twice_gif = fit_gif(twice_buf.getvalue())
    with Image.open(io.BytesIO(twice_gif)) as img:
        assert img.info["loop"] == 1

    # Aggregate pixel budget rejects oversized multi-frame animations before decoding frames.
    monkeypatch.setattr("qq_bridge.fit.MAX_GIF_TOTAL_PIXELS", 1024)
    assert convert_animated_to_gif(once_buf.getvalue()) is None

    # Decoder SyntaxError (such as malformed APNG chunks) falls back cleanly instead of escaping.
    def raise_syntax(*_args, **_kwargs):
        raise SyntaxError("bad APNG chunk")

    monkeypatch.setattr("qq_bridge.fit.ImageSequence.Iterator", raise_syntax)
    monkeypatch.setattr("qq_bridge.fit.MAX_GIF_TOTAL_PIXELS", 64_000_000)
    assert convert_animated_to_gif(once_buf.getvalue()) is None
