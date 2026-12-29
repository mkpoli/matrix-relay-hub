"""Shrink Matrix media until QQ's group upload accepts it.

Pictures and videos go up as direct `file_data`, which caps near 10 MiB (on
2026-11-13 a 10,215,531-byte JPEG was accepted and a 10,507,538-byte one refused
with 40093011). QQ's chunked upload flow carries audio up to 20 MB and files up
to 200 MB; its merge step refuses pictures and videos with 40034002 (on
2026-12-18 a 7,299,931-byte MP4 and a 6,753,618-byte PNG were refused there and
accepted directly). QQ refuses WebM (40034002) and accepts JPEG, PNG, GIF, WebP,
MP4 and MOV.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import logging
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path, PurePath

from PIL import Image, ImageOps, ImageSequence, UnidentifiedImageError

log = logging.getLogger(__name__)

QQ_UPLOAD_LIMIT = 10 * 1024 * 1024
# Headroom so a file that lands just under the limit is not refused for rounding.
TARGET = QQ_UPLOAD_LIMIT - 128 * 1024
# Chunked upload limits (bot.q.qq.com rich media spec: 20 MB audio, 200 MB file).
QQ_AUDIO_LIMIT = 20 * 1000 * 1000
QQ_FILE_LIMIT = 200 * 1000 * 1000

QQ_IMAGE, QQ_VIDEO, QQ_AUDIO, QQ_FILE = 1, 2, 3, 4
QQ_FILE_TYPES = {"m.image": QQ_IMAGE, "m.video": QQ_VIDEO, "m.audio": QQ_AUDIO, "m.file": QQ_FILE}
QQ_VIDEO_TYPES = {"video/mp4", "video/quicktime"}

# Pixels decoded at once (after JPEG's reduced-scale decode): 32 MP of RGBA is
# 128 MB, which a 1 GB host can spare beside the homeserver.
MAX_PIXELS = 32_000_000
IMAGE_SIDES = (2560, 2048, 1600, 1280)
IMAGE_QUALITIES = (88, 80, 70)
GIF_SIDES = (512, 320)
MAX_GIF_FRAMES = 300
MAX_GIF_TOTAL_PIXELS = 64_000_000

AUDIO_KBPS = 64
# QQ plays silk, WAV, MP3 and FLAC as a voice.
QQ_SOUND_SUFFIXES = {".silk", ".slk", ".wav", ".mp3", ".flac"}
# Of these a Matrix voice message reaches the other networks as one.
VOICE_TYPES = {"audio/ogg", "audio/mpeg", "audio/mp4"}
SOUND_TIMEOUT = 180
MIN_VIDEO_KBPS = 120
MAX_FPS = 30
TEMP_PREFIX = "qq-fit-"

TOO_LARGE = "too large for QQ"
TOO_LONG = "too long for QQ"
UNREADABLE = "not accepted by QQ"
UNAVAILABLE = "could not be fetched"


class Unfit(Exception):
    """The media cannot be made into something QQ accepts; str() is the reason."""


@dataclass(frozen=True)
class Prepared:
    data: bytes
    filename: str
    file_type: int


def _renamed(filename: str, suffix: str) -> str:
    stem = PurePath(filename).stem or "file"
    return f"{stem}{suffix}"


def sweep_temp() -> None:
    """Remove work directories left by a process that was killed mid-transcode."""
    for path in Path(tempfile.gettempdir()).glob(f"{TEMP_PREFIX}*"):
        shutil.rmtree(path, ignore_errors=True)


PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def _is_animated(data: bytes) -> bool:
    try:
        with Image.open(io.BytesIO(data)) as image:
            return bool(getattr(image, "is_animated", False))
    except (
        UnidentifiedImageError,
        OSError,
        Image.DecompressionBombError,
        ValueError,
        SyntaxError,
    ):
        return False


def _is_apng(data: bytes) -> bool:
    return data.startswith(PNG_SIGNATURE) and _is_animated(data)


def fit_image(data: bytes, limit: int = TARGET) -> bytes:
    """Re-encode a still image (an animation's first frame) as a JPEG under `limit`."""
    try:
        image = Image.open(io.BytesIO(data))
        exif = image.getexif()
        # JPEG decodes straight to a smaller scale; other formats shrink in place.
        image.draft("RGB", (IMAGE_SIDES[0], IMAGE_SIDES[0]))
        if image.width * image.height > MAX_PIXELS:
            raise Unfit(TOO_LARGE)
        image.thumbnail((IMAGE_SIDES[0], IMAGE_SIDES[0]), Image.Resampling.LANCZOS)
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as exc:
        log.info("cannot decode image: %s", exc)
        raise Unfit(UNREADABLE) from exc
    if exif:
        image.info["exif"] = exif.tobytes()
        image = ImageOps.exif_transpose(image)
    if image.mode in ("RGBA", "LA", "PA") or "transparency" in image.info:
        rgba = image.convert("RGBA")
        image = Image.new("RGB", rgba.size, "white")
        image.paste(rgba, mask=rgba.getchannel("A"))
    else:
        image = image.convert("RGB")
    for side in IMAGE_SIDES:
        image.thumbnail((side, side), Image.Resampling.LANCZOS)
        for quality in IMAGE_QUALITIES:
            out = io.BytesIO()
            image.save(out, "JPEG", quality=quality, optimize=True, progressive=True)
            if out.tell() <= limit:
                return out.getvalue()
    raise Unfit(TOO_LARGE)


async def _run(*args: str, timeout: float) -> tuple[int, bytes]:
    """Run a command; a timeout kills it and counts as a failure."""
    process = await asyncio.create_subprocess_exec(
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(process.communicate(), timeout)
    except BaseException as exc:
        with contextlib.suppress(ProcessLookupError):
            process.kill()
        await process.wait()
        if isinstance(exc, TimeoutError):
            log.info("%s timed out after %.0f s", args[0], timeout)
            return -1, b""
        raise
    if process.returncode:
        log.info("%s failed: %s", args[0], err.decode(errors="replace")[-500:])
    return process.returncode or 0, out


async def _probe(ffprobe: str, path: Path) -> tuple[float, bool]:
    code, out = await _run(
        ffprobe, "-v", "error",
        "-show_entries", "format=duration:stream=codec_type",
        "-of", "default=noprint_wrappers=1",
        str(path),
        timeout=120,
    )
    if code:
        return 0.0, False
    duration = 0.0
    audio = False
    for line in out.decode(errors="replace").splitlines():
        key, _, value = line.partition("=")
        if key == "duration":
            with contextlib.suppress(ValueError):
                duration = float(value)
        elif key == "codec_type" and value == "audio":
            audio = True
    if duration <= 0:
        # Browser recordings often carry no duration; read the last timestamp.
        code, out = await _run(
            ffprobe, "-v", "error", "-select_streams", "v:0",
            "-show_entries", "packet=pts_time", "-of", "csv=p=0",
            str(path),
            timeout=300,
        )
        times = []
        for line in out.decode(errors="replace").split():
            with contextlib.suppress(ValueError):
                times.append(float(line.strip(",")))
        duration = max(times, default=0.0)
    return duration, audio


async def _convert_sound(data: bytes, *codec: str) -> bytes | None:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        log.warning("ffmpeg is not installed; cannot convert a sound")
        return None
    with tempfile.TemporaryDirectory(prefix=TEMP_PREFIX) as tmp:
        source, target = Path(tmp, "source"), Path(tmp, "out")
        await asyncio.to_thread(source.write_bytes, data)
        code, _ = await _run(
            "nice", "-n", "10", ffmpeg, "-nostdin", "-v", "error", "-y",
            "-protocol_whitelist", "file", "-threads", "1", "-i", str(source),
            "-map", "0:a:0", "-vn", "-map_metadata", "-1", "-ac", "1", *codec, str(target),
            timeout=SOUND_TIMEOUT,
        )
        if code or not target.exists() or not target.stat().st_size:
            return None
        return await asyncio.to_thread(target.read_bytes)


async def to_opus(data: bytes) -> bytes | None:
    """A voice as Ogg Opus, or None when it cannot be read."""
    return await _convert_sound(data, "-c:a", "libopus", "-b:a", "32k", "-f", "ogg")


async def to_mp3(data: bytes) -> bytes | None:
    return await _convert_sound(data, "-c:a", "libmp3lame", "-b:a", f"{AUDIO_KBPS}k", "-f", "mp3")


def _video_height(kbps: float) -> int:
    if kbps >= 1200:
        return 720
    if kbps >= 500:
        return 480
    return 360


def _scale_filter(height: int) -> str:
    # Cap the short side (so portrait clips shrink like landscape ones) and keep
    # both sides even, which yuv420p requires.
    short = f"trunc(min(%s,{height})/2)*2"
    return (
        f"scale='if(gte(iw,ih),-2,{short % 'iw'})'"
        f":'if(gte(iw,ih),{short % 'ih'},-2)'"
    )


async def fit_video(data: bytes, limit: int = TARGET) -> bytes:
    """Transcode a video (or an animated image) to an H.264 MP4 under `limit`."""
    ffmpeg = shutil.which("ffmpeg")
    ffprobe = shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        log.warning("ffmpeg is not installed; cannot shrink video")
        raise Unfit(UNREADABLE)
    with tempfile.TemporaryDirectory(prefix=TEMP_PREFIX) as tmp:
        source = Path(tmp, "source")
        target = Path(tmp, "out.mp4")
        await asyncio.to_thread(source.write_bytes, data)
        duration, audio = await _probe(ffprobe, source)
        if duration <= 0:
            log.info("cannot read the video's duration")
            raise Unfit(UNREADABLE)
        audio_kbps = AUDIO_KBPS if audio else 0
        kbps = limit * 8 / 1000 / duration * 0.94 - audio_kbps
        # A shared single core encodes 720p at roughly real time; allow slack.
        timeout = 300 + 6 * duration
        for _ in range(3):
            if kbps < MIN_VIDEO_KBPS:
                log.info("video of %.0f s is too long to fit QQ", duration)
                raise Unfit(TOO_LONG)
            args = [
                "nice", "-n", "10", ffmpeg, "-nostdin", "-v", "error", "-y",
                "-threads", "1", "-i", str(source),
                "-map", "0:v:0", "-vf", _scale_filter(_video_height(kbps)),
                "-fpsmax", str(MAX_FPS),
                "-c:v", "libx264", "-preset", "veryfast", "-profile:v", "high",
                "-pix_fmt", "yuv420p",
                "-b:v", f"{kbps:.0f}k",
                "-maxrate", f"{kbps * 1.3:.0f}k",
                "-bufsize", f"{kbps * 2:.0f}k",
                "-threads", "1",
            ]
            if audio:
                args += ["-map", "0:a:0", "-c:a", "aac", "-b:a", f"{audio_kbps}k", "-ac", "2"]
            else:
                args += ["-an"]
            args += ["-movflags", "+faststart", str(target)]
            code, _ = await _run(*args, timeout=timeout)
            if code:
                raise Unfit(UNREADABLE)
            size = target.stat().st_size
            if size <= limit:
                return await asyncio.to_thread(target.read_bytes)
            log.info("transcode came out at %d bytes; retrying smaller", size)
            kbps *= limit / size * 0.9
    raise Unfit(TOO_LARGE)


def fit_gif(data: bytes, limit: int = TARGET) -> bytes:
    """Re-encode an animated image as an animated GIF under `limit`."""
    try:
        with Image.open(io.BytesIO(data)) as image:
            if not getattr(image, "is_animated", False):
                raise Unfit(UNREADABLE)
            n_frames = int(getattr(image, "n_frames", 1))
            if n_frames < 2 or n_frames > MAX_GIF_FRAMES:
                raise Unfit(TOO_LARGE if n_frames > MAX_GIF_FRAMES else UNREADABLE)
            if image.width * image.height > MAX_PIXELS:
                raise Unfit(TOO_LARGE)
            if image.width * image.height * n_frames > MAX_GIF_TOTAL_PIXELS:
                raise Unfit(TOO_LARGE)
            loop = image.info.get("loop")
            src_format = image.format
            skip_poster = bool(image.info.get("default_image"))
            raw_frames: list[Image.Image] = []
            durations: list[int] = []
            for index, frame in enumerate(ImageSequence.Iterator(image)):
                if skip_poster and index == 0:
                    continue
                rgba = frame.convert("RGBA")
                # WebP populates frame duration lazily on load(), so read it after convert().
                # GIF stores frame delay as a 16-bit centisecond integer (max 655,350 ms).
                duration = frame.info.get("duration") or image.info.get("duration") or 100
                durations.append(min(655_350, max(20, int(duration))))
                rgba.thumbnail((GIF_SIDES[0], GIF_SIDES[0]), Image.Resampling.LANCZOS)
                raw_frames.append(rgba)
    except (
        UnidentifiedImageError,
        OSError,
        Image.DecompressionBombError,
        ValueError,
        SyntaxError,
    ) as exc:
        log.info("cannot decode animated image: %s", exc)
        raise Unfit(UNREADABLE) from exc
    if len(raw_frames) < 2:
        raise Unfit(UNREADABLE)
    save_kwargs: dict = {
        "save_all": True,
        "duration": durations,
        "transparency": 255,
        "disposal": 2,
        "optimize": False,
    }
    if loop is not None:
        loop_count = int(loop)
        if src_format in ("PNG", "WEBP"):
            # APNG and animated WebP count total plays (0 = infinite, 1 = once, N = N plays),
            # whereas GIF counts repeats after the first play (0 = infinite,
            # omitted = once, N-1 = N plays).
            if loop_count == 0:
                save_kwargs["loop"] = 0
            elif loop_count > 1:
                save_kwargs["loop"] = loop_count - 1
        else:
            save_kwargs["loop"] = loop_count
    try:
        for side in GIF_SIDES:
            palette_frames: list[Image.Image] = []
            for frame in raw_frames:
                scaled = frame.copy()
                scaled.thumbnail((side, side), Image.Resampling.LANCZOS)
                alpha = scaled.getchannel("A")
                quantized = scaled.convert("RGB").quantize(
                    colors=255, method=Image.Quantize.MEDIANCUT
                )
                quantized.paste(
                    255, mask=alpha.point(lambda value: 255 if value < 128 else 0)
                )
                quantized.info.pop("loop", None)
                palette_frames.append(quantized)
            out = io.BytesIO()
            palette_frames[0].save(
                out,
                "GIF",
                append_images=palette_frames[1:],
                **save_kwargs,
            )
            if out.tell() <= limit:
                return out.getvalue()
    except (OSError, ValueError, OverflowError) as exc:
        log.info("cannot encode animated GIF: %s", exc)
        raise Unfit(UNREADABLE) from exc
    raise Unfit(TOO_LARGE)


def image_size(data: bytes) -> tuple[int, int]:
    """Return `(width, height)` for an image payload, or `(0, 0)` if unreadable."""
    try:
        with Image.open(io.BytesIO(data)) as image:
            return image.size
    except (
        UnidentifiedImageError,
        OSError,
        Image.DecompressionBombError,
        ValueError,
        SyntaxError,
    ):
        return 0, 0


def convert_animated_to_gif(
    data: bytes, limit: int = TARGET
) -> tuple[bytes, int, int] | None:
    """Convert an animated non-GIF image (APNG or animated WebP) to animated GIF.

    Returns ``(gif_bytes, width, height)``, or ``None`` when ``data`` is already
    a GIF, is static, or cannot be converted.
    """
    if data.startswith((b"GIF87a", b"GIF89a")):
        return None
    if not _is_animated(data):
        return None
    try:
        gif = fit_gif(data, limit)
    except Unfit as exc:
        log.info("keeping original animated image for Matrix: %s", exc)
        return None
    try:
        with Image.open(io.BytesIO(gif)) as image:
            width, height = image.size
    except (UnidentifiedImageError, OSError, ValueError):
        width, height = 0, 0
    return gif, width, height


async def _fit_animation(
    data: bytes,
    filename: str,
    limit: int,
    *,
    prefer_gif: bool = False,
    allow_gif: bool = True,
) -> Prepared:
    if prefer_gif and allow_gif:
        try:
            gif = await asyncio.to_thread(fit_gif, data, limit)
            return Prepared(gif, _renamed(filename, ".gif"), QQ_IMAGE)
        except Unfit:
            pass
    try:
        video = await fit_video(data, limit)
        return Prepared(video, _renamed(filename, ".mp4"), QQ_VIDEO)
    except Unfit:
        pass
    if not prefer_gif and allow_gif:
        try:
            # ffmpeg < 8.0 cannot decode animated WebP; convert to GIF to keep animation.
            gif = await asyncio.to_thread(fit_gif, data, limit)
            return Prepared(gif, _renamed(filename, ".gif"), QQ_IMAGE)
        except Unfit:
            pass
    log.info("sending the first frame of %s instead", filename)
    image = await asyncio.to_thread(fit_image, data, limit)
    return Prepared(image, _renamed(filename, ".jpg"), QQ_IMAGE)


async def prepare(
    data: bytes,
    msgtype: str,
    mimetype: str,
    filename: str,
    *,
    force: bool = False,
    limit: int | None = None,
) -> Prepared:
    """Return media QQ will take, or raise Unfit with the reason it cannot be.

    `force` re-encodes a file that is small enough but which QQ refused.
    """
    file_type = QQ_FILE_TYPES.get(msgtype, QQ_FILE)
    if file_type == QQ_IMAGE:
        effective_limit = TARGET if limit is None else limit
        # QQ displays APNG as a static image or rejects it; convert to animated GIF so
        # stickers keep transparency and loop inline. When `force` is set after QQ
        # refused the GIF, skip GIF and fall back to MP4 or a still JPEG.
        if await asyncio.to_thread(_is_apng, data):
            return await _fit_animation(
                data, filename, effective_limit, prefer_gif=not force, allow_gif=not force
            )
        if len(data) <= effective_limit and not force:
            return Prepared(data, filename, QQ_IMAGE)
        if await asyncio.to_thread(_is_animated, data):
            return await _fit_animation(data, filename, effective_limit)
        image = await asyncio.to_thread(fit_image, data, effective_limit)
        return Prepared(image, _renamed(filename, ".jpg"), QQ_IMAGE)
    if file_type == QQ_VIDEO:
        effective_limit = TARGET if limit is None else limit
        if len(data) <= effective_limit and mimetype in QQ_VIDEO_TYPES and not force:
            return Prepared(data, filename, QQ_VIDEO)
        video = await fit_video(data, effective_limit)
        return Prepared(video, _renamed(filename, ".mp4"), QQ_VIDEO)
    if force:
        raise Unfit(UNREADABLE)
    if file_type == QQ_AUDIO and PurePath(filename).suffix.lower() not in QQ_SOUND_SUFFIXES:
        if (sound := await to_mp3(data)) is not None:
            data, filename = sound, _renamed(filename, ".mp3")
    default_limit = QQ_AUDIO_LIMIT if file_type == QQ_AUDIO else QQ_FILE_LIMIT
    effective_limit = default_limit if limit is None else limit
    if len(data) > effective_limit:
        raise Unfit(TOO_LARGE)
    return Prepared(data, filename, file_type)


# How far the values of one color may lie apart in a picture that shows nothing, as a JPEG rounds them.
BLANK_SPREAD = 8
# A larger picture is not opened to find out.
BLANK_MAX_PIXELS = 20_000_000


def is_blank(data: bytes) -> bool:
    """Whether a still picture is one flat color, such as the empty cover of a scanned book.

    Very large pictures and those with more than 8 bits a color are not judged."""
    try:
        with Image.open(io.BytesIO(data)) as image:
            if (
                getattr(image, "n_frames", 1) > 1
                or image.width * image.height > BLANK_MAX_PIXELS
                or image.mode not in ("1", "L", "LA", "P", "RGB", "RGBA")
            ):
                return False
            bands = image.convert("RGBA").getextrema()
    except (OSError, ValueError, SyntaxError, MemoryError, Image.DecompressionBombError):
        return False
    return all(high - low <= BLANK_SPREAD for low, high in bands)
