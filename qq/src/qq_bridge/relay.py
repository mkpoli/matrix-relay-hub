"""Relay logic between the QQ group and the Matrix rooms it mirrors."""

from __future__ import annotations

import asyncio
import contextlib
import datetime
import hashlib
import html
import json

import aiohttp
import logging
import re
import time
import uuid
from pathlib import Path, PurePath
from urllib.parse import unquote, urljoin, urlsplit

from . import forwarded, multilingual, og, refusal, translate, twitter
from .config import Config, PersonaConfig
from .fit import (
    QQ_AUDIO,
    QQ_FILE_TYPES,
    TOO_LARGE,
    UNAVAILABLE,
    UNREADABLE,
    VOICE_TYPES,
    Prepared,
    Unfit,
    convert_animated_to_gif,
    image_size,
    is_blank,
    prepare,
    sweep_temp,
    to_opus,
)
from .formatting import (
    CustomEmoji,
    MentionTarget,
    chunk,
    extract_bracketed_qq_faces,
    extract_custom_emojis,
    extract_custom_emojis_with_remainder,
    extract_face_ids,
    extract_forwarded_attachments,
    extract_qq_faces,
    format_discord_forward,
    localize_systemic_message,
    format_reaction_key,
    has_plain_at_mention,
    is_trusted_qq_avatar_url,
    is_trusted_qq_media_url,
    normalize_media_url_key,
    render_plain_mentions,
    render_qq_text_with_mentions,
    sticker_labels,
    strip_bridge_suffix,
    strip_discord_embed_html,
    strip_html_code_text,
    strip_leading_mentions,
    strip_reply_fallback,
    utf16_length,
)
from .matrix import (
    MEDIA_SPOOL_THRESHOLD,
    MatrixClient,
    MatrixError,
    MediaTooLarge,
    _read_capped,
    _read_capped_spooled,
)
from .qq import QQClient, QQError
from .ratelimit import RateLimiter
from .sources import is_network_bot, source_tag
from .store import FaceAsset, Store

log = logging.getLogger(__name__)

# A link to one message: QQ shows it as a bare address that leads its readers nowhere.
_MESSAGE_LINK_RE = re.compile(
    r"https://matrix\.to/#/((?:!|%21)[\w.:%~-]+)/((?:\$|%24)[\w.:%~+/=-]*[\w~+/=-])(?:\?[\w.:%~&=+-]*[\w~=-])?",
    re.ASCII | re.IGNORECASE,
)
MAX_QUOTED_LINKS = 5

MAX_MEDIA_DOWNLOAD = 120 * 1024 * 1024
MAX_ANIMATED_CONVERT_BYTES = 16 * 1024 * 1024
_MAX_DECLARED_SIZE_BYTES = 10**18
CONSECUTIVE_MEDIA_LABEL_WINDOW = 120.0


def _attachment_size_bytes(attachment: dict) -> int | None:
    raw = attachment.get("size")
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if 0 < raw <= _MAX_DECLARED_SIZE_BYTES else None
    if isinstance(raw, str):
        text = raw.strip()
        if 0 < len(text) <= 20 and text.isascii() and text.isdigit():
            value = int(text)
            return value if 0 < value <= _MAX_DECLARED_SIZE_BYTES else None
    return None


def _format_byte_size(num_bytes: int) -> str:
    if num_bytes >= 1024**3:
        return f"{num_bytes / (1024**3):.2f} GiB"
    if num_bytes >= 1024**2:
        return f"{num_bytes / (1024**2):.1f} MiB"
    if num_bytes >= 1024:
        return f"{num_bytes / 1024:.1f} KiB"
    return f"{num_bytes} B"


def _attachment_download_url(attachment: dict) -> str:
    for key in ("url", "voice_wav_url"):
        raw = str(attachment.get(key) or "").strip()
        if not raw:
            continue
        if raw.startswith("//"):
            raw = "https:" + raw
        if raw.startswith(("https://", "http://")):
            return raw
    return ""


def _redact_url_for_log(url: str) -> str:
    if not url:
        return "-"
    parts = urlsplit(url)
    return parts._replace(query="", fragment="").geturl()


def _format_oversized_attachment(attachment: dict) -> str:
    name = str(attachment.get("filename") or "file")
    size = _attachment_size_bytes(attachment)
    size_part = f" ({_format_byte_size(size)})" if size is not None else ""
    url = _attachment_download_url(attachment)
    label = f"[附件过大，未转发: {name}{size_part}]"
    return f"{label} {url}" if url else label


def _format_large_attachment(attachment: dict, network: str) -> str:
    """The line that names a relayed file for a network whose bridge cannot carry it."""
    name = str(attachment.get("filename") or "file")
    size = _attachment_size_bytes(attachment)
    size_part = f" ({_format_byte_size(size)})" if size is not None else ""
    url = _attachment_download_url(attachment)
    label = f"[附件过大，{network or '部分平台'}未转发: {name}{size_part}]"
    return f"{label} {url}" if url else label
MAX_AVATAR_DOWNLOAD = 2 * 1024 * 1024
AVATAR_TTL = 86_400
AVATAR_RETRY_BACKOFF = 300.0
# Matrix media held in memory for shrinking; the homeserver takes 50 MB uploads.
MAX_MATRIX_MEDIA = 64 * 1024 * 1024
# Discord, which every public room is bridged to, refuses a longer message and posts an error
# instead of relaying it, so QQ text beyond this goes out as several messages.
MATRIX_TEXT_LIMIT = 2000
QQ_FORMAT_REFUSED = 40034002
# How long the send queue waits for media before letting later messages pass.
MEDIA_WAIT = 20.0
# The homeserver can answer 404 for media posted a moment ago; pauses before asking again.
MEDIA_FETCH_PAUSES = (1.0, 4.0, 10.0)
# A sticker that QQ did not take is offered once more after this many seconds.
STICKER_RETRY_PAUSE = 2.0
# Events not yet delivered (cut off by a restart, or refused by a QQ or network
# failure that may pass) are tried again every PENDING_RETRY seconds, at most
# PENDING_ATTEMPTS times and for PENDING_MAX_AGE seconds after they arrived.
PENDING_MAX_AGE = 24 * 3600
PENDING_ATTEMPTS = 8
PENDING_RETRY = 15 * 60

# The animated APNG when the mirror has one, then its static PNG. Animated
# APNG faces are converted to animated GIF so downstream bridges (e.g. Discord)
# animate them in sticker/image attachments, while static faces stay PNG.
FACE_MIRRORS = (
    "https://face.viki.moe/apng/{face_id}.png",
    "https://cdn.jsdelivr.net/gh/vikiboss/face@main/face/apng/{face_id}.png",
    "https://face.viki.moe/png/{face_id}.png",
    "https://cdn.jsdelivr.net/gh/vikiboss/face@main/face/png/{face_id}.png",
)
# Cache version for the face images above; bumping invalidates older cached
# faces (e.g. raw APNGs without GIF conversion or sticker metadata).
FACE_SOURCE = "gif"


# An edit of a text that never reached QQ (its send is still being retried) is relayed when the
# original is at most this old; an older one predates the bridge or was never meant for QQ.
EDIT_WINDOW_MS = 86_400_000
# Cap distinct inline custom emojis relayed as media per message to stay within QQ rate limits.
MAX_CUSTOM_EMOJIS = 4


def _progress_sent_mxcs(progress: object) -> set[str]:
    if progress is None:
        return set()
    try:
        raw = progress["sent_mxcs"]
    except (KeyError, IndexError, TypeError):
        return set()
    if not raw:
        return set()
    try:
        loaded = json.loads(raw)
    except (TypeError, ValueError):
        return set()
    if not isinstance(loaded, list):
        return set()
    return {m for m in loaded if isinstance(m, str)}


def _emoji_media_content(
    emoji: CustomEmoji,
    *,
    reply_to: str | None = None,
    mentions: dict | None = None,
) -> dict:
    raw_stem = emoji.filename_stem or emoji.shortcode.strip(":")
    slug = re.sub(r"[^A-Za-z0-9._-]+", "_", raw_stem).strip("_") or "emoji"
    ext = ".gif" if emoji.animated else ".png"
    mimetype = "image/gif" if emoji.animated else "image/png"
    media_content: dict = {
        "msgtype": "m.image",
        "url": emoji.mxc,
        "body": emoji.shortcode,
        "filename": f"{slug}{ext}",
        "info": {"mimetype": mimetype},
    }
    if reply_to:
        media_content["m.relates_to"] = {"m.in_reply_to": {"event_id": reply_to}}
    if mentions:
        media_content["m.mentions"] = mentions
    return media_content


_IMAGE_EXT_BY_MIME: dict[str, tuple[str, tuple[str, ...]]] = {
    "image/gif": (".gif", (".gif",)),
    "image/png": (".png", (".png",)),
    "image/jpeg": (".jpg", (".jpg", ".jpeg")),
    "image/webp": (".webp", (".webp",)),
}
_REPLACEABLE_IMAGE_EXTS = frozenset(
    {
        ".gif",
        ".png",
        ".apng",
        ".jpg",
        ".jpeg",
        ".jfif",
        ".webp",
        ".bmp",
        ".bin",
        ".dat",
        ".tmp",
    }
)


def _ensure_image_extension(filename: str, mimetype: str) -> str:
    spec = _IMAGE_EXT_BY_MIME.get(mimetype)
    if spec is None:
        return filename
    canonical, valid = spec
    lower = filename.lower()
    if any(lower.endswith(ext) for ext in valid):
        return filename
    suffix = PurePath(filename).suffix.lower()
    if suffix in _REPLACEABLE_IMAGE_EXTS:
        stem = filename[: -len(suffix)] or "image"
        return f"{stem}{canonical}"
    return f"{filename}{canonical}"


def _sniff_attachment_image(data: bytes, mimetype: str, filename: str) -> tuple[str, str]:
    if data.startswith((b"GIF87a", b"GIF89a")):
        detected_mime = "image/gif"
    elif data.startswith(b"\x89PNG\r\n\x1a\n"):
        detected_mime = "image/png"
    elif data.startswith(b"\xff\xd8\xff"):
        detected_mime = "image/jpeg"
    elif len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        detected_mime = "image/webp"
    else:
        if mimetype == "image/gif":
            return mimetype, _ensure_image_extension(filename, mimetype)
        return mimetype, filename
    return detected_mime, _ensure_image_extension(filename, detected_mime)


def _sniff_image_format(data: bytes, mimetype: str, filename: str) -> tuple[str, str]:
    if data.startswith((b"GIF87a", b"GIF89a")):
        detected_mime, ext = "image/gif", ".gif"
    elif data.startswith(b"\x89PNG\r\n\x1a\n"):
        detected_mime, ext = "image/png", ".png"
    elif data.startswith(b"\xff\xd8\xff"):
        detected_mime, ext = "image/jpeg", ".jpg"
    elif len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        detected_mime, ext = "image/webp", ".webp"
    else:
        return mimetype, filename
    stem = Path(filename).stem or "emoji"
    return detected_mime, f"{stem}{ext}"


def _extract_message_emojis(content: dict) -> tuple[str, list[CustomEmoji], bool]:
    if content.get("format") != "org.matrix.custom.html":
        return "", [], False
    formatted = content.get("formatted_body")
    if not isinstance(formatted, str) or not formatted:
        return "", [], False
    html_body, emojis, emoji_only = extract_custom_emojis(formatted)
    return html_body, emojis[:MAX_CUSTOM_EMOJIS], emoji_only


def _extract_message_emojis_with_remainder(
    content: dict,
) -> tuple[str, str, list[CustomEmoji], bool, bool]:
    if content.get("format") != "org.matrix.custom.html":
        return "", "", [], False, False
    formatted = content.get("formatted_body")
    if not isinstance(formatted, str) or not formatted:
        return "", "", [], False, False
    return extract_custom_emojis_with_remainder(formatted)


def _media_caption_parts(content: dict, *, sender: str = "") -> tuple[str, str]:
    """Return ``(display_caption, translatable_caption)`` for a Matrix media event.

    Bridge-generated systemic wrappers (such as mautrix-telegram's
    ``Forwarded message from Name``) are localized directly to Chinese and stripped
    from ``translatable_caption`` so they are never sent to translation.
    """
    filename = str(content.get("filename") or "").strip()
    if not filename:
        return "", ""
    plain_body = strip_reply_fallback(str(content.get("body") or "")).strip()
    html_body, custom_emojis, _ = _extract_message_emojis(content)
    used_html = bool(
        custom_emojis
        and (not plain_body or any(e.shortcode not in plain_body for e in custom_emojis))
    )
    body = html_body.strip() if used_html else plain_body
    if not body or body == filename:
        return "", ""
    formatted = str(content.get("formatted_body") or "")
    localized, translatable, is_systemic = localize_systemic_message(
        body, formatted, sender=sender, from_html=used_html
    )
    if is_systemic:
        return localized, translatable
    return body, body


def _media_caption(content: dict, *, sender: str = "") -> str:
    """Return the MSC2530 caption carried by a media event, localized for QQ."""
    return _media_caption_parts(content, sender=sender)[0]


def _transient(exc: QQError) -> bool:
    """A refusal that may pass: QQ overloaded, rate limited or failing."""
    return exc.retryable


_EMOJI_ONLY_RE = re.compile(
    "(?:[\U0001f300-\U0001faff\u2600-\u27bf\u2b00-\u2bff\U0001f1e6-\U0001f1ff][\ufe0f\u200d\U0001f3fb-\U0001f3ff]*|[0-9#*]\ufe0f?\u20e3)+")


def _sticker_emoji(body: object) -> str:
    """The emoji a sticker stands for, when its name is one. A name in words describes the picture and is not shown."""
    name = "".join(str(body or "").split())
    return name if len(name) <= 16 and _EMOJI_ONLY_RE.fullmatch(name) else ""


def is_edit(content: dict) -> bool:
    """Matrix sends edits as ordinary messages carrying m.new_content."""
    if "m.new_content" in content:
        return True
    return (content.get("m.relates_to") or {}).get("rel_type") == "m.replace"


_STANDARD_QQ_MESSAGE_KEYS = frozenset(
    {
        "id",
        "group_id",
        "group_openid",
        "content",
        "timestamp",
        "author",
        "attachments",
        "mentions",
        "message_scene",
        "msg_elements",
        "message_type",
        "message_reference",
    }
)
_SENSITIVE_QQ_KEY_PARTS = ("token", "secret", "sig", "cookie", "password", "authorization", "rkey")
_UNKNOWN_EVENT_SCALAR_KEYS = (
    "id",
    "group_openid",
    "group_id",
    "channel_id",
    "guild_id",
    "message_id",
    "msg_id",
    "message_type",
    "timestamp",
    "op_member_openid",
    "msg_seq",
    "seq",
)


def _safe_log_str(value: str, limit: int = 80) -> str:
    cleaned = "".join(" " if ord(ch) < 32 or ord(ch) == 127 else ch for ch in value)
    return cleaned if len(cleaned) <= limit else cleaned[:limit] + "..."


def _safe_log_scalar(value: object, limit: int = 80) -> object:
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        if "://" in value:
            head, _, _ = value.partition("?")
            return _safe_log_str(head, limit)
        return _safe_log_str(value, limit)
    return f"<{type(value).__name__}>"


def _summarize_qq_payload(data: object) -> str:
    if not isinstance(data, dict):
        return f"<{type(data).__name__}>"
    summary: dict[str, object] = {
        "keys": [_safe_log_str(str(k), 40) for k in sorted(data, key=str)[:16]]
    }
    for key in _UNKNOWN_EVENT_SCALAR_KEYS:
        if key in data:
            summary[key] = _safe_log_scalar(data[key])
    author = data.get("author")
    if isinstance(author, dict):
        author_summary: dict[str, object] = {}
        for key in ("id", "member_openid", "username", "bot"):
            if key in author:
                author_summary[key] = _safe_log_scalar(author[key])
        if author_summary:
            summary["author"] = author_summary
    scene = data.get("message_scene")
    if isinstance(scene, dict):
        scene_summary: dict[str, object] = {}
        if isinstance(scene.get("source"), str):
            scene_summary["source"] = _safe_log_str(scene["source"], 40)
        ext = scene.get("ext")
        if isinstance(ext, list):
            ext_keys = sorted(
                {
                    _safe_log_str(item.partition("=")[0], 40)
                    for item in ext[:32]
                    if isinstance(item, str)
                    and "=" in item
                    and not any(
                        part in item.partition("=")[0].lower()
                        for part in _SENSITIVE_QQ_KEY_PARTS
                    )
                }
            )[:8]
            if ext_keys:
                scene_summary["ext_keys"] = ext_keys
        if scene_summary:
            summary["message_scene"] = scene_summary
    text = json.dumps(summary, ensure_ascii=False, sort_keys=True)
    return text if len(text) <= 400 else text[:400] + "..."


DIGEST_CONTENT_KEY = "org.glyphatlas.digest"
# On a bot's welcome to somebody new: {"zh": its Chinese text}, empty on a part whose Chinese stands in another.
WELCOME_CONTENT_KEY = "io.github.mkpoli.fish_bot.welcome"
# For this long after a bot's post in several languages, its posts without Chinese are taken as further parts of it.
LATE_PART_SECONDS = 60
# Set here on a post cut down to its Chinese text, which needs no translation.
SAID_IN_CHINESE = "qq_bridge.chinese"


# A bot that answers a post in several languages draws the same picture for each within seconds.
SAME_DRAWING_MS = 5 * 60_000
# A picture that a bot posts without a reply belongs to what it posted just before.
FOLLOWING_PICTURE_MS = 10_000


def _is_digest_event(content: dict) -> bool:
    if bool(content.get(DIGEST_CONTENT_KEY)):
        return True
    new_content = content.get("m.new_content")
    return isinstance(new_content, dict) and bool(new_content.get(DIGEST_CONTENT_KEY))


SCHEDULED_CONTENT_KEY = "org.glyphatlas.scheduled"
# QQ cannot change a message in place, so an edit is a new message there. One of our own bots
# marks an edit with this key when it is not worth that.
QUIET_EDIT_KEY = "org.glyphatlas.quiet_edit"


# Posts of a bot that QQ refused go out one group at a time once QQ lets the bot in again.
RELEASE_PAUSE = 60.0
# An agent's post, unlike an answer that the bot gives in the conversation.
RELAYED_POST_KEY = "io.github.mkpoli.fish_say.relay"
INTERIM_ANSWERS = ("去查一下，馬上回來", "去查一下，马上回来")
# Such a note is of no use beside the answer that came after it.
PASSED_ON = ("已經轉告負責這件事的夥伴", "已经转告负责这件事的伙伴")
HOUR_MS = 3_600_000
RECENT_MS = HOUR_MS / 2


def _sent_at(event: dict) -> int:
    sent = event.get("origin_server_ts")
    return sent if isinstance(sent, int) else int(time.time() * 1000)


def _is_scheduled_event(content: dict) -> bool:
    """Whether the sender marked a post as one that comes by timer, as a digest does."""
    new_content = content.get("m.new_content")
    return _is_digest_event(content) or any(
        bool(part.get(SCHEDULED_CONTENT_KEY))
        for part in (content, new_content)
        if isinstance(part, dict)
    )


def _edited_content(event: dict) -> dict | None:
    """The content of a message after its last edit, when the homeserver sends one along with the event."""
    replacement = event
    for key in ("unsigned", "m.relations", "m.replace", "content", "m.new_content"):
        replacement = replacement.get(key) if isinstance(replacement, dict) else None
    return replacement if isinstance(replacement, dict) and replacement.get("body") else None


class Relay:
    def __init__(
        self,
        cfg: Config,
        store: Store,
        matrix: MatrixClient,
        qq: QQClient,
        *,
        persona_clients: dict[str, QQClient] | None = None,
    ) -> None:
        self.cfg = cfg
        self.store = store
        self.matrix = matrix
        self.qq = qq
        self._persona_clients: dict[str, QQClient] = dict(persona_clients or {})
        self._personas_by_name: dict[str, PersonaConfig] = {p.name: p for p in cfg.personas}
        self._sender_persona: dict[str, PersonaConfig] = {
            user: p for p in cfg.personas for user in p.matrix_users
        }
        self._persona_groups: dict[str, str] = {}
        # When a bot last posted the same thing in several languages in a room.
        self._many_languages: dict[tuple[str, str], int] = {}
        # When a bot's last message in a room was held back, and which event showed a drawing last.
        self._held_last: dict[tuple[str, str], int] = {}
        self._drawings: dict[tuple, tuple[str, int]] = {}
        for p in cfg.personas:
            bound = p.group or (store.meta(f"persona_group:{p.name}") or "")
            if bound:
                self._persona_groups[p.name] = bound
        raw_echo_ids = store.meta("persona_member_openids") or ""
        try:
            loaded_echo_ids = json.loads(raw_echo_ids) if raw_echo_ids else []
        except ValueError:
            loaded_echo_ids = []
        self._persona_member_openids: set[str] = {
            str(mid) for mid in loaded_echo_ids if isinstance(mid, str) and mid
        }
        self.domain = cfg.matrix.domain
        self.bot_mxid = cfg.matrix.bot_mxid
        # (pending id, event) pairs from the appservice; the id is None for
        # events that were never stored.
        self.incoming: asyncio.Queue[tuple[int | None, dict]] = asyncio.Queue()
        self._current: int | None = None
        self._outstanding: dict[int, int] = {}
        self._inflight_events: dict[str, int] = {}
        self._inflight_waiters: dict[str, list[dict]] = {}
        self._keep: set[int] = set()
        self._claimed: set[int] = set()
        self._released: set[str] = set()
        self._answered: set[str] = set()  # What a held post answers, also after that post is out.
        self._rooms: dict[str, str] = {}
        self._labels: dict[str, str] = {}
        self._languages: dict[str, str] = {}
        self._incoming: str | None = None
        # One label per room keeps a group of several rooms readable; a single
        # room needs no prefix.
        self._tagged = len(cfg.rooms) > 1
        self._ghosts: dict[str, str] = {}
        self._ghost_overrides: dict[tuple[str, str], str] = {}
        self._avatar: str | None = None
        self._avatars: dict[str, str] = {}
        self._avatar_backoff: dict[tuple[str, str], float] = {}
        self._last_edit_state: dict[str, tuple[str, str]] = {}
        self._last_sent_event: str | None = None
        self._last_sent_context: tuple[str, str, str, float] | None = None
        self._joined: set[tuple[str, str]] = set()
        self._names: dict[tuple[str, str], tuple[str, float]] = {}
        self._room_members: dict[str, tuple[dict[str, str], float]] = {}
        self._room_members_gen: dict[str, int] = {}
        self._member_activity: dict[tuple[str, str], float] = {}
        self._queue: asyncio.Queue[dict] = asyncio.Queue()
        # Link expansion runs beside the send loop so a slow FixTweet or OG
        # fetch does not hold up the conversation.
        self._twitter: asyncio.Queue[dict] = asyncio.Queue()
        self._og: asyncio.Queue[dict] = asyncio.Queue()
        self._translate: asyncio.Queue[dict] = asyncio.Queue(maxsize=256)
        # Shared passive-reply sequence budget per inbound QQ msg_id (max 5).
        self._reply_seq: dict[str, int] = {}
        # Recent inbound QQ msg_ids per group (valid 5 min) for passive replies that bypass the 1000/day proactive cap.
        self._passive_pool: dict[str, list[tuple[str, float]]] = {}
        # Recent GROUP_AT_MESSAGE_CREATE texts seen by persona bots, so native @bot mentions in QQ
        # are preserved as Matrix m.mentions even when QQ strips @bot from GROUP_MESSAGE_CREATE.
        self._recent_persona_at: list[tuple[str, str, float]] = []
        # Recent inbound (group_openid, qq_id, ref_idx, norm_text, ts) seen by persona bots and
        # recent primary-bot relays (norm_text, room_id, matrix_event_id, ts) so persona bots can
        # record their own group-scoped qq_id against the Matrix event for native QQ replies.
        self._recent_persona_msgs: list[tuple[str, str, str | None, str, float]] = []
        self._recent_primary_relays: list[tuple[str, str, tuple[str, ...], float]] = []
        # Recent outbound persona sends (norm_text, room_id, matrix_event_id, ts) so when QQ echoes
        # the persona bot's message to the primary bot with its group-scoped `msg_idx`, we index
        # that `msg_idx` against the Matrix event and QQ quotes/replies to persona messages resolve.
        self._recent_persona_sent: list[tuple[str, str, str, float]] = []
        # Unmatched persona echoes that arrived over WebSocket before the persona HTTP send
        # returned: (norm_echo, group, qq_id, ref_idx, ts).
        self._recent_persona_echoes: list[tuple[str, str, str, str | None, float]] = []
        # Media keeps its place in the send queue but is downloaded and shrunk
        # in these lanes, so a long transcode holds up neither text nor images.
        self._images: asyncio.Queue[dict] = asyncio.Queue()
        self._videos: asyncio.Queue[dict] = asyncio.Queue()
        self._global = RateLimiter(60)
        self._group_limiters: dict[str, RateLimiter] = {}
        self._tasks: list[asyncio.Task] = []

    async def start(self) -> None:
        await asyncio.to_thread(sweep_temp)
        if self.store.meta("face_source") != FACE_SOURCE:
            self.store.clear_faces()
            self.store.set_meta("face_source", FACE_SOURCE)
        await self._ensure_bot()
        await self._ensure_avatar()
        for room in self.cfg.rooms:
            try:
                await self._resolve_room(room)
            except Exception as exc:
                log.warning("cannot set up %s yet: %s", room.alias, exc)
        self._tasks = [
            asyncio.create_task(self._consume_matrix()),
            asyncio.create_task(self._send_loop()),
            asyncio.create_task(self._twitter_loop()),
            asyncio.create_task(self._og_loop()),
            asyncio.create_task(self._translate_loop()),
            asyncio.create_task(self._prepare_loop(self._images)),
            asyncio.create_task(self._prepare_loop(self._videos)),
            asyncio.create_task(self._retry_rooms()),
            asyncio.create_task(self._release_loop()),
        ]

    def _persona_route(self, sender: str) -> tuple[str | None, str, bool]:
        """Return (persona_name, group_openid, strip_prefix) for a Matrix sender."""
        persona = self._sender_persona.get(sender)
        if persona is None:
            return None, self.cfg.qq.group, False
        if persona.name not in self._persona_clients:
            return None, self.cfg.qq.group, False
        group = self._persona_groups.get(persona.name) or persona.group
        if not group:
            return None, self.cfg.qq.group, False
        return persona.name, group, persona.strip_prefix

    def _qq_for_job(self, job: dict) -> QQClient:
        pname = job.get("persona")
        if pname and pname in self._persona_clients:
            return self._persona_clients[pname]
        return self.qq

    def _qq_for_group(self, group_openid: str) -> QQClient:
        if group_openid == self.cfg.qq.group:
            return self.qq
        for pname, bound in self._persona_groups.items():
            if bound == group_openid and pname in self._persona_clients:
                return self._persona_clients[pname]
        return self.qq

    async def on_persona_qq_event(
        self, persona_name: str, event_type: str, data: dict
    ) -> None:
        """Handle QQ gateway events for a persona bot without duplicating QQ->Matrix relay.

        Learns the persona's bot-scoped group_openid and collects inbound msg_ids
        into its passive-reply pool so persona messages bypass the 1000/day proactive cap.
        """
        group = data.get("group_openid")
        if not isinstance(group, str) or not group:
            return
        if event_type in (
            "GROUP_ADD_ROBOT",
            "GROUP_AT_MESSAGE_CREATE",
            "GROUP_MESSAGE_CREATE",
        ):
            persona = self._personas_by_name.get(persona_name)
            if persona and not persona.group and self._persona_groups.get(persona_name) != group:
                self._persona_groups[persona_name] = group
                self.store.set_meta(f"persona_group:{persona_name}", group)
                log.info("persona %s bound to QQ group %s", persona_name, group)
        if event_type in ("GROUP_AT_MESSAGE_CREATE", "GROUP_MESSAGE_CREATE"):
            msg_id = data.get("id")
            if isinstance(msg_id, str) and msg_id:
                self._record_passive_msg_id(group, msg_id)
                norm_text = self._normalize_persona_at_text(str(data.get("content") or ""))
                ref_idx = self._scene_index(data, "msg_idx")
                author = data.get("author") if isinstance(data.get("author"), dict) else {}
                p_member_id = str(author.get("member_openid") or author.get("id") or "").strip()
                p_username = str(author.get("username") or "").strip()
                if p_member_id:
                    if p_username:
                        self.store.set_member(group, p_member_id, p_username, None)
                    member_ref = ref_idx or msg_id
                    if member_ref:
                        self.store.set_member_last_ref(group, p_member_id, member_ref)
                now = time.monotonic()
                self._recent_persona_msgs = [
                    entry for entry in self._recent_persona_msgs if now - entry[4] <= 10.0
                ]
                matched_primary = None
                for idx_p, (p_norm, p_room, p_evs, p_ts) in enumerate(self._recent_primary_relays):
                    if now - p_ts <= 10.0 and p_norm == norm_text and norm_text:
                        matched_primary = (p_room, p_evs)
                        self._recent_primary_relays.pop(idx_p)
                        break
                if matched_primary is not None:
                    p_room, p_evs = matched_primary
                    self.store.add_message(
                        msg_id, group, p_room, p_evs[0] if p_evs else None, ref_idx, "qq"
                    )
                    if len(p_evs) > 1:
                        self.store.add_message_events(
                            msg_id, group, p_evs[1:], ref_idx, "qq"
                        )
                elif norm_text:
                    self._recent_persona_msgs.append((group, msg_id, ref_idx, norm_text, now))
                if matched_primary is None and not author.get("bot"):
                    self._last_sent_context = None
        if event_type == "GROUP_AT_MESSAGE_CREATE":
            at_text = self._normalize_persona_at_text(str(data.get("content") or ""))
            log.info("persona %s QQ GROUP_AT_MESSAGE_CREATE group=%s len=%d", persona_name, group, len(at_text))
            now = time.monotonic()
            self._recent_persona_at = [
                entry for entry in self._recent_persona_at if now - entry[2] <= 10.0
            ]
            self._recent_persona_at.append((persona_name, at_text, now))

    @staticmethod
    def _persona_echo_matches(sent_norm: str, echo_norm: str) -> bool:
        if not sent_norm and not echo_norm:
            return True
        if not sent_norm or not echo_norm:
            return False
        if sent_norm == echo_norm:
            return True
        # QQ may strip/mutate emoji, URLs, or whitespace on echoed text; compare core text.
        a = re.sub(r"[^\w\u3400-\u9fff\U00020000-\U0003347f]", "", sent_norm)
        b = re.sub(r"[^\w\u3400-\u9fff\U00020000-\U0003347f]", "", echo_norm)
        if not a or not b:
            return False
        if a == b:
            return True
        if min(len(a), len(b)) >= 8 and (a[:16] == b[:16] or a in b or b in a):
            return True
        return False

    @classmethod
    def _match_persona_text(
        cls, text: str, candidates: list[tuple[str, float]], *, text_is_echo: bool
    ) -> int | None:
        """Index of the `(text, age)` candidate that pairs with `text`, oldest first.

        An echo without content may stand for a text send, so it falls back to the oldest
        counterpart from the last 10 seconds once no candidate matches on text.
        """
        for idx, (other, _age) in enumerate(candidates):
            if cls._persona_echo_matches(text, other):
                return idx
        for idx, (other, age) in enumerate(candidates):
            echo, sent = (text, other) if text_is_echo else (other, text)
            if sent and not echo and age <= 10.0:
                return idx
        recent = [idx for idx, (other, age) in enumerate(candidates) if text and other and age <= 5.0]
        return recent[0] if len(recent) == 1 else None

    def _prune_persona_pending(self, now: float) -> None:
        self._recent_persona_sent = [e for e in self._recent_persona_sent if now - e[3] <= 15.0]
        self._recent_persona_echoes = [e for e in self._recent_persona_echoes if now - e[4] <= 15.0]

    def _record_persona_sent(self, norm_text: str, room_id: str, event_id: str) -> None:
        now = time.monotonic()
        self._prune_persona_pending(now)
        matched = self._match_persona_text(
            norm_text,
            [(e[0], now - e[4]) for e in self._recent_persona_echoes],
            text_is_echo=False,
        )
        if matched is None:
            self._recent_persona_sent.append((norm_text, room_id, event_id, now))
            return
        echo_text, group, qq_id, ref_idx, _ = self._recent_persona_echoes.pop(matched)
        self._index_persona_echo(echo_text, group, qq_id, ref_idx, room_id, event_id)

    def _record_persona_echo(
        self, norm_echo: str, group: str, qq_id: str, ref_idx: str | None
    ) -> None:
        now = time.monotonic()
        self._prune_persona_pending(now)
        key = qq_id or ref_idx or ""
        if self.store.event_for_qq(key) or any(
            (e[2] or e[3]) == key for e in self._recent_persona_echoes
        ):
            log.debug("dropping redelivered persona echo %s", key)
            return
        matched = self._match_persona_text(
            norm_echo,
            [(e[0], now - e[3]) for e in self._recent_persona_sent],
            text_is_echo=True,
        )
        if matched is None:
            log.info(
                "persona echo waiting for its send: has_ref=%s echo_len=%d pending_sends=%d",
                bool(ref_idx), len(norm_echo), len(self._recent_persona_sent),
            )
            self._recent_persona_echoes.append((norm_echo, group, qq_id, ref_idx, now))
            return
        _, room_id, event_id, _ = self._recent_persona_sent.pop(matched)
        self._index_persona_echo(norm_echo, group, qq_id, ref_idx, room_id, event_id)

    def _index_persona_echo(
        self, echo_text: str, group: str, qq_id: str, ref_idx: str | None, room_id: str, event_id: str
    ) -> None:
        self.store.add_message(qq_id or ref_idx or "", group, room_id, event_id, ref_idx, "matrix")
        log.info(
            "persona echo indexed: event=%s has_ref=%s echo_len=%d",
            event_id, bool(ref_idx), len(echo_text),
        )

    def _is_persona_echo(self, member_id: str, name: str) -> bool:
        """Return True when an inbound QQ message on the primary bot was actually sent by one of our persona bots."""
        if not self._persona_clients:
            return False
        if member_id in self._persona_member_openids:
            return True
        bot_names = {
            uname
            for client in self._persona_clients.values()
            if (uname := str(getattr(client, "bot_username", "") or "").strip())
        }
        if name and name in bot_names:
            if not member_id:
                return True
            self._persona_member_openids.add(member_id)
            self.store.set_meta(
                "persona_member_openids",
                json.dumps(sorted(self._persona_member_openids)),
            )
            log.info("learned persona bot member_openid %s (%s); suppressing echo", member_id, name)
            return True
        return False

    @staticmethod
    def _normalize_persona_at_text(content: str) -> str:
        """Normalize text for cross-bot GROUP_AT_MESSAGE_CREATE matching, stripping <@openid> tags
        whose openids differ between the primary and persona QQ bots."""
        text = strip_leading_mentions(content)
        text = re.sub(r"<@[^>]+>", " ", text)
        return " ".join(text.split())

    @staticmethod
    def _may_contain_persona_at(content: str) -> bool:
        """Whether raw QQ content may have had a native @bot mention stripped or tagged."""
        return (
            not content.strip()
            or content.startswith((" ", "\u2005"))
            or content.endswith((" ", "\u2005"))
            or "\u2005" in content
            or "  " in content
            or "<@" in content
        )

    def _persona_mentions_from_payload(self, mentions: list[dict] | None) -> list[str]:
        """Extract persona Matrix user IDs directly from a primary-bot GROUP_MESSAGE_CREATE mentions list."""
        if not mentions or not self._persona_clients:
            return []
        by_name: dict[str, list[str]] = {}
        for pname, client in self._persona_clients.items():
            persona = self._personas_by_name.get(pname)
            if not persona:
                continue
            uname = str(getattr(client, "bot_username", "") or "").strip()
            if uname:
                by_name[uname.casefold()] = list(persona.matrix_users)
        matched: list[str] = []
        single_persona_users: list[str] = []
        if len(self._persona_clients) == 1:
            only = self._personas_by_name.get(next(iter(self._persona_clients)))
            if only:
                single_persona_users = list(only.matrix_users)
        for mention in mentions:
            if not isinstance(mention, dict):
                continue
            name = str(mention.get("username") or mention.get("nickname") or "").strip()
            users = by_name.get(name.casefold(), []) if name else []
            if not users and single_persona_users:
                for key in ("id", "member_openid", "user_openid"):
                    val = str(mention.get(key) or "")
                    if val and val in self._persona_member_openids:
                        users = single_persona_users
                        break
            for user in users:
                if user not in matched:
                    matched.append(user)
        return matched

    def _expand_persona_users(self, mxids: list[str]) -> list[str]:
        """Expand any persona Matrix user ID to all configured Matrix users for that persona."""
        expanded: list[str] = []
        for mxid in mxids:
            if mxid not in expanded:
                expanded.append(mxid)
            for persona in self._personas_by_name.values():
                if mxid in persona.matrix_users:
                    for peer in persona.matrix_users:
                        if peer not in expanded:
                            expanded.append(peer)
        return expanded

    def _format_bare_mentions(self, room_id: str, mxids: list[str]) -> tuple[str, str]:
        """Build plain text and Matrix pill HTML for a mention-only message."""
        persona_names: dict[str, str] = {}
        for pname, client in self._persona_clients.items():
            persona = self._personas_by_name.get(pname)
            uname = str(getattr(client, "bot_username", "") or "").strip()
            if persona and uname:
                for mxid in persona.matrix_users:
                    persona_names.setdefault(mxid, uname)
        cached_members = (self._room_members.get(room_id) or ({}, 0.0))[0]
        plain_parts: list[str] = []
        html_parts: list[str] = []
        for mxid in mxids:
            label = (
                persona_names.get(mxid)
                or cached_members.get(mxid)
                or (self._names.get((room_id, mxid)) or ("", 0.0))[0]
                or mxid.removeprefix("@").split(":", 1)[0]
            )
            plain_parts.append(f"@{label}")
            html_parts.append(
                f'<a href="https://matrix.to/#/{html.escape(mxid, quote=True)}">'
                f"@{html.escape(label, quote=False)}</a>"
            )
        return " ".join(plain_parts), " ".join(html_parts)

    def _consume_persona_at(self, content: str) -> list[str]:
        """Match a primary-bot GROUP_MESSAGE_CREATE against recent persona GROUP_AT_MESSAGE_CREATE events."""
        if not self._recent_persona_at:
            return []
        now = time.monotonic()
        norm = self._normalize_persona_at_text(content)
        kept: list[tuple[str, str, float]] = []
        matched_users: list[str] = []
        for pname, at_text, ts in self._recent_persona_at:
            if now - ts > 10.0:
                continue
            if at_text == norm:
                persona = self._personas_by_name.get(pname)
                if persona:
                    for user in persona.matrix_users:
                        if user not in matched_users:
                            matched_users.append(user)
                continue
            kept.append((pname, at_text, ts))
        self._recent_persona_at = kept
        return matched_users

    def resume_pending(self) -> None:
        """Queue the events a previous run left undelivered; only the bridge
        itself calls this, so a CLI run beside it never sends them twice."""
        self._claim_pending(idle=0)
        self._tasks.append(asyncio.create_task(self._retry_pending()))

    def _claim_pending(self, idle: int) -> None:
        busy = set(self._outstanding) | self._claimed
        if self._current is not None:
            busy.add(self._current)
        items = self.store.claim_pending(
            max_age=PENDING_MAX_AGE,
            max_attempts=PENDING_ATTEMPTS,
            idle=idle,
            busy=busy,
        )
        if self.store.dropped_pending:
            log.warning(
                "gave up on %d Matrix events that never reached QQ",
                self.store.dropped_pending,
            )
        if items:
            log.info("retrying %d Matrix events not yet delivered", len(items))
        for item in items:
            self._claimed.add(item[0])
            self.incoming.put_nowait(item)

    async def _retry_pending(self) -> None:
        while True:
            await asyncio.sleep(PENDING_RETRY)
            try:
                self._claim_pending(idle=PENDING_RETRY)
            except Exception:
                log.exception("cannot read the pending events")

    # -- a bot that QQ does not let in --------------------------------------

    def _waits(self, event: dict) -> bool:
        """Keep an event of a bot that QQ refuses. Once QQ takes it again, what is new goes out at once."""
        if event.get("type") == "m.room.redaction":
            target = event.get("redacts") or (event.get("content") or {}).get("redacts")
            if isinstance(target, str):
                self.store.drop_waiting(target)
            return False
        event_id, sender = event.get("event_id"), str(event.get("sender") or "")
        name = self._persona_route(sender)[0]
        if not event_id or name is None:
            return False
        refused = getattr(self._persona_clients[name], "refused", False)
        if event.get("type") == "m.reaction":
            return refused
        if event.get("type") not in ("m.room.message", "m.sticker"):
            return False
        if event_id in self._released and not refused:
            self._released.discard(event_id)
            return False
        content = event.get("content") or {}
        if is_edit(content):
            target = (content.get("m.relates_to") or {}).get("event_id")
            old = self.store.waiting_event(target) if isinstance(target, str) else None
            if old and old["sender"] == sender:
                if content.get(QUIET_EDIT_KEY) is True:
                    # Such an edit says that the post is over, as a question that was answered.
                    self.store.drop_waiting(target)
                elif isinstance(content.get("m.new_content"), dict):
                    kept = {k: v for k, v in old["content"].items() if k not in ("body", "format", "formatted_body")}
                    self.store.keep_waiting({**old, "content": {**kept, **content["m.new_content"]}}, _sent_at(old))
                return True
            if content.get(QUIET_EDIT_KEY) is True:
                return False
        if not refused:
            return False
        self.store.keep_waiting(event, _sent_at(event))
        return True

    def _out_of_date(self, event: dict) -> bool:
        content, age = event.get("content") or {}, int(time.time() * 1000) - _sent_at(event)
        if any(text in str(content.get("body") or "") for text in INTERIM_ANSWERS):
            return age > HOUR_MS / 6
        if event.get("type") == "m.sticker" and age > HOUR_MS / 6:
            return True
        if any(text in str(content.get("body") or "") for text in PASSED_ON) and self._reply_event_id(content) in self._answered:
            return True
        if content.get(RELAYED_POST_KEY) or _is_scheduled_event(content):
            return age > 72 * HOUR_MS
        # Unquoted answers and issue confirmations stay useful across multi-hour outages.
        return age > 24 * HOUR_MS

    async def _release_loop(self) -> None:
        stopped: set[str] = set()
        while True:
            await asyncio.sleep(RELEASE_PAUSE)
            for name, client in self._persona_clients.items():
                if trouble := getattr(client, "trouble", None):
                    if name not in stopped:
                        stopped.add(name)
                        log.error("no more held posts for %s until the next start, QQ answered: %s", name, trouble)
                    continue
                try:
                    await self._release_next(name)
                except QQError:
                    pass  # Still refused. The client itself waits between two tries.
                except Exception:
                    log.exception("cannot send what waits for %s", name)

    async def _release_next(self, name: str) -> None:
        """Send the next post that waits, together with the pictures and parts that came right after it."""
        senders = self._personas_by_name[name].matrix_users
        if not self.store.waiting(senders):
            return
        await self._persona_clients[name].access_token()
        events = self.store.waiting(senders)  # Only now, since an edit may have come meanwhile.
        self._answered |= {
            target for event in events
            if (target := self._reply_event_id(event["content"])) and event.get("type") == "m.room.message"
            and not any(text in str(event["content"].get("body") or "") for text in PASSED_ON + INTERIM_ANSWERS)
            and not self._out_of_date(event)
        }
        # Who asked just now is still there, so that comes before what is hours old.
        recent = int(time.time() * 1000) - RECENT_MS
        first, then, last = [], [], None
        for event in events:
            # A picture stays behind its text, also when only the picture is within the time.
            follows = last and event["room_id"] == last["room_id"] and _sent_at(event) - _sent_at(last) <= FOLLOWING_PICTURE_MS
            (then if _sent_at(event) < recent or (follows and then and then[-1] is last) else first).append(event)
            last = event
        events = first + then
        group: list[dict] = []
        for event in events:
            if self._out_of_date(event):
                log.info("leaving out %s, which is out of date by now", event["event_id"])
                self.store.drop_waiting(event["event_id"])
            elif group and (
                event["room_id"] != group[-1]["room_id"]
                or event["sender"] != group[-1]["sender"]
                or abs(_sent_at(event) - _sent_at(group[-1])) > FOLLOWING_PICTURE_MS
            ):
                break
            else:
                group.append(event)
        for event in group:
            seq = self.store.release_waiting(event["event_id"])
            if seq is not None:
                self._released.add(event["event_id"])
                self._claimed.add(seq)
                self.incoming.put_nowait((seq, event))
        if group:
            log.info("sending %d events that waited for %s", len(group), name)

    async def stop(self) -> None:
        for task in self._tasks:
            task.cancel()
        for task in self._tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

    async def _ensure_bot(self) -> None:
        localpart = self.cfg.matrix.bot_localpart
        try:
            await self.matrix.register_user(localpart, "QQ")
        except Exception as exc:
            log.debug("bot user already present or not creatable: %s", exc)

    async def _ensure_avatar(self) -> None:
        path = Path(__file__).with_name("qq.png")
        try:
            data = path.read_bytes()
        except OSError:
            return
        digest = hashlib.sha256(data).hexdigest()
        cached_mxc = self.store.meta("default_avatar_mxc")
        if (
            cached_mxc
            and self.store.meta("default_avatar_sha256") == digest
            and self.store.meta("default_avatar_mxid") == self.bot_mxid
        ):
            self._avatar = cached_mxc
            return
        try:
            self._avatar = await self.matrix.upload(
                data, "image/png", "qq.png", self.bot_mxid
            )
            await self.matrix.set_avatar(self.bot_mxid, self._avatar)
            self.store.set_meta("default_avatar_mxc", self._avatar)
            self.store.set_meta("default_avatar_sha256", digest)
            self.store.set_meta("default_avatar_mxid", self.bot_mxid)
        except Exception as exc:
            log.warning("cannot install the bridge avatar: %s", exc)
            self._avatar = None

    async def _resolve_room(self, room) -> None:
        room_id = await self.matrix.resolve_alias(room.alias)
        self._rooms[room.alias] = room_id
        self._labels[room_id] = room.label
        self._languages[room_id] = room.language
        if room.alias == self.cfg.qq.incoming:
            self._incoming = room_id
        try:
            await self.matrix.join(room_id, self.bot_mxid)
        except MatrixError as exc:
            log.warning("cannot join %s as %s: %s", room.alias, self.bot_mxid, exc)
        if await self.matrix.is_encrypted(room_id):
            log.warning(
                "%s is encrypted; QQ messages can be written but not read",
                room.alias,
            )
        log.info("mirroring %s (%s) as [%s]", room.alias, room_id, room.label)

    async def _retry_rooms(self) -> None:
        delay = 2.0
        while True:
            unresolved = [r for r in self.cfg.rooms if r.alias not in self._rooms]
            if not unresolved:
                delay = 60.0
                await asyncio.sleep(60)
                continue
            await asyncio.sleep(delay)
            resolved_any = False
            for room in unresolved:
                try:
                    await self._resolve_room(room)
                    resolved_any = True
                except Exception:
                    pass
            delay = 2.0 if resolved_any else min(delay * 2, 60.0)

    # -- Matrix -> QQ -----------------------------------------------------

    async def _consume_matrix(self) -> None:
        while True:
            seq, event = await self.incoming.get()
            if seq is not None:
                self._claimed.discard(seq)
                if seq in self._outstanding:
                    # Already on its way to QQ; a second copy would send twice.
                    continue
            self._current = seq
            if seq is not None:
                self._outstanding[seq] = 0
            try:
                await self.handle_matrix_event(event)
            except Exception:
                log.exception("failed to relay a Matrix event")
            finally:
                self._current = None
            if seq is not None and not self._outstanding.get(seq):
                self._outstanding.pop(seq, None)
                self._settle(seq)

    def _put(self, job: dict, queue: asyncio.Queue | None = None) -> None:
        """Queue a job for QQ, counting it against the event it came from."""
        if self._current is not None and "pending" not in job:
            job["pending"] = self._current
        seq = job.get("pending")
        if seq is not None:
            self._outstanding[seq] = self._outstanding.get(seq, 0) + 1
        event_id = job.get("event_id")
        if event_id:
            self._inflight_events[event_id] = self._inflight_events.get(event_id, 0) + 1
        (queue or self._queue).put_nowait(job)

    def _queue_twitter(self, job: dict) -> None:
        """Queue a link expansion; it counts like any other job for the event."""
        self._put(job, self._twitter)

    def _queue_og(self, job: dict) -> None:
        """Queue an OG preview for QQ; it counts like any other job for the event."""
        self._put(job, self._og)

    def _wants_translation(self, text: str, room_id: str, sender: str, *contents: dict) -> bool:
        """Whether a Matrix text gets a QQ-only translation. `contents` holds the event's content and,
        for an edit, the original's, since either may carry the mark of a scheduled post."""
        cfg = self.cfg.translate
        if not cfg.enabled:
            return False
        if sender in cfg.bot_senders and (
            room_id == self._incoming
            or any(_is_scheduled_event(content) for content in contents)
            or translate.has_chinese_version(text)
        ):
            return False
        return translate.should_translate(text, sender=sender, skip_senders=cfg.skip_senders)

    def _queue_translate(self, job: dict) -> None:
        """Queue a best-effort QQ-only translation without blocking relay delivery."""
        try:
            self._translate.put_nowait(job)
        except asyncio.QueueFull:
            log.debug("translation queue full; dropping translation for %s", job.get("event_id"))

    def _finish(self, job: dict) -> None:
        event_id = job.get("event_id")
        if event_id:
            left_event = self._inflight_events.get(event_id, 0) - 1
            if left_event > 0:
                self._inflight_events[event_id] = left_event
            else:
                self._inflight_events.pop(event_id, None)
                for waiter in self._inflight_waiters.pop(event_id, ()):
                    self._queue.put_nowait(waiter)
        seq = job.get("pending")
        if seq is None:
            return
        left = self._outstanding.get(seq, 1) - 1
        if left > 0:
            self._outstanding[seq] = left
            return
        self._outstanding.pop(seq, None)
        self._settle(seq)

    def _retry_later(self, job: dict | None = None) -> None:
        """Keep the event that produced `job` (or the one being handled) for retry."""
        seq = job.get("pending") if job is not None else self._current
        if seq is not None:
            self._keep.add(seq)

    def _settle(self, seq: int) -> None:
        if seq in self._keep:
            self._keep.discard(seq)
            event = self.store.pending_event(seq)
            # The post that met the refusal waits with those after it, so that none overtakes it.
            if event is None or not self._waits(event):
                return
        try:
            self.store.finish_pending(seq)
        except Exception:
            log.exception("cannot clear pending event %s", seq)

    async def handle_matrix_event(self, event: dict) -> None:
        room_id = event.get("room_id")
        sender = event.get("sender")
        if not room_id or not sender:
            return
        event_type = event.get("type")
        if event_type == "m.room.encrypted":
            log.debug("ignoring encrypted event in %s", room_id)
            return
        if self._waits(event):
            log.info("keeping %s until QQ lets its bot in again", event.get("event_id"))
            return
        if event_type == "m.room.redaction":
            await self._redact(event)
            return
        if event_type == "m.room.member":
            self._room_members_gen[room_id] = self._room_members_gen.get(room_id, 0) + 1
            self._room_members.pop(room_id, None)
            state_key = event.get("state_key")
            if isinstance(state_key, str) and state_key:
                self._names.pop((room_id, state_key), None)
                membership = (event.get("content") or {}).get("membership")
                if membership and membership != "join":
                    self._joined.discard((state_key, room_id))
                    for k, v in list(self._ghost_overrides.items()):
                        if k[1] == room_id and (k[0] == state_key or v == state_key):
                            self._ghost_overrides.pop(k, None)
            return
        if event_type not in ("m.room.message", "m.sticker", "m.reaction"):
            return
        if event_type == "m.reaction" and not self.cfg.relay_reactions:
            return
        if self._ignored(sender):
            return
        label = self._labels.get(room_id)
        if label is None:
            if len(self._rooms) < len(self.cfg.rooms):
                # A configured room may not be resolved yet; try again later.
                self._retry_later()
            return
        self._member_activity[(room_id, sender)] = time.time()
        if event_type == "m.reaction":
            await self._handle_reaction(event, room_id, sender, label)
            return
        content = event.get("content") or {}
        if (
            self.cfg.skip_non_incoming_digests
            and _is_digest_event(content)
            and self._incoming is not None
            and room_id != self._incoming
        ):
            log.debug("skipping non-incoming digest in %s (%s)", room_id, label)
            self._hold(event, room_id, sender)
            return
        if sender in self.cfg.bots and self._answers_held(event, room_id, sender, content):
            log.info("holding back %s, which belongs to a message left out of QQ", event.get("event_id"))
            self._hold(event, room_id, sender)
            return
        content = self._in_chinese_once(event, room_id, sender, content)
        if content is None:
            return
        sticker = event_type == "m.sticker"
        if sticker:
            # A sticker has no msgtype; send it as the image or video it holds. One
            # without such media (unconverted Lottie JSON, a missing URL) goes as
            # its emoji or not at all.
            mimetype = str((content.get("info") or {}).get("mimetype") or "")
            url = content.get("url") or (content.get("file") or {}).get("url")
            if not url or (mimetype and not mimetype.startswith(("image/", "video/"))):
                emoji = _sticker_emoji(content.get("body"))
                log.warning("sticker %s has no picture (%s)", event.get("event_id"), mimetype or "no url")
                if not emoji:
                    return
                content = {**content, "msgtype": "m.text", "body": emoji}
            else:
                kind = "m.video" if mimetype.startswith("video/") else "m.image"
                content = {**content, "msgtype": kind}
        if is_edit(content):
            await self._handle_edit(event, room_id, sender, label, content)
            return
        msgtype = content.get("msgtype")
        event_id = event.get("event_id", "")
        if self.cfg.ignore_notices and msgtype == "m.notice":
            return
        if event_id and self.store.superseded(event_id):
            log.debug("ignoring %s, edited or redacted since", event_id)
            return
        # A long text or media event (label + attachment) posts several QQ messages;
        # after a restart only the parts not yet posted are sent.
        sent = self.store.sent_count(event_id) if event_id else 0
        progress = self.store.media_progress(event_id) if event_id else None
        if event_id and self.store.relayed_qq(event_id):
            log.debug("ignoring an event already carried to QQ: %s", event_id)
            return
        persona_name, target_group, strip_prefix = self._persona_route(sender)
        if event_id and msgtype not in ("m.text", "m.emote"):
            if progress is not None:
                if progress["done"]:
                    log.debug("ignoring an event already carried to QQ: %s", event_id)
                    return
                if msgtype not in QQ_FILE_TYPES:
                    return
                self._enqueue_media(
                    {
                        "kind": "media",
                        "group": target_group,
                        "persona": persona_name,
                        "strip_prefix": strip_prefix,
                        "room": room_id,
                        "event_id": event_id,
                        "sender": sender,
                        "content": content,
                        "sticker": sticker,
                        "reply_to": self._reply_event_id(content),
                        "skip_label": bool(progress["labels_done"]),
                        "skip_labels": int(progress["labels_sent"]),
                        "media_index": 0,
                        "media_total": 1,
                    }
                )
                return
            if sent:
                log.debug("ignoring an event already carried to QQ: %s", event_id)
                return
            if sender in self.cfg.bots and (first := self._same_drawing(event, target_group, content)):
                log.info("leaving out %s, the same drawing as %s", event_id, first)
                return

        if msgtype in ("m.text", "m.emote"):
            html_body, non_emoji_text, raw_custom_emojis, emoji_only, had_code_text = (
                _extract_message_emojis_with_remainder(content)
            )
            custom_emojis = raw_custom_emojis[:MAX_CUSTOM_EMOJIS]
            plain_body = strip_reply_fallback(str(content.get("body", "")))
            if not emoji_only and not sticker:
                if raw_custom_emojis:
                    face_source_text = non_emoji_text
                else:
                    formatted_html = (
                        content.get("formatted_body")
                        if content.get("format") == "org.matrix.custom.html"
                        else None
                    )
                    if (
                        isinstance(formatted_html, str)
                        and ("<code" in formatted_html.lower() or "<pre" in formatted_html.lower())
                    ):
                        face_source_text, had_code_text = strip_html_code_text(
                            formatted_html
                        )
                    else:
                        face_source_text = plain_body
                bracketed_faces, bracketed_only = extract_bracketed_qq_faces(
                    face_source_text
                )
                if had_code_text:
                    bracketed_only = False
                if bracketed_faces:
                    if bracketed_only and progress is not None and progress["done"]:
                        log.debug("ignoring an event already carried to QQ: %s", event_id)
                        return
                    seen_mxc = {emoji.mxc for emoji in custom_emojis}
                    resolved_face_emojis: list[CustomEmoji] = []
                    resolved_count = 0
                    overflowed = len(raw_custom_emojis) > MAX_CUSTOM_EMOJIS
                    max_probes = MAX_CUSTOM_EMOJIS + len(seen_mxc)
                    for probe_index, face in enumerate(bracketed_faces):
                        if probe_index >= max_probes:
                            overflowed = True
                            break
                        if len(custom_emojis) + len(resolved_face_emojis) >= MAX_CUSTOM_EMOJIS:
                            # Still allow cached duplicates to count as resolved for emoji_only,
                            # but do not fetch new network assets past the media cap.
                            cached = self.store.face_asset(face.face_id)
                            if cached and cached.mxc in seen_mxc:
                                resolved_count += 1
                                continue
                            overflowed = True
                            break
                        try:
                            asset = await self._face_asset(face.face_id)
                        except (MatrixError, aiohttp.ClientError, TimeoutError) as exc:
                            log.debug(
                                "cannot resolve QQ face %s for %s: %s",
                                face.face_id,
                                event_id,
                                exc,
                            )
                            continue
                        if not asset:
                            continue
                        resolved_count += 1
                        if asset.mxc not in seen_mxc:
                            seen_mxc.add(asset.mxc)
                            resolved_face_emojis.append(
                                CustomEmoji(
                                    mxc=asset.mxc,
                                    shortcode=face.label,
                                    animated=(asset.mimetype == "image/gif"),
                                    filename_stem=f"qq-face-{face.face_id}",
                                )
                            )
                    if resolved_count:
                        custom_emojis = [*custom_emojis, *resolved_face_emojis]
                        if (
                            bracketed_only
                            and not overflowed
                            and resolved_count == len(bracketed_faces)
                        ):
                            emoji_only = True
            if emoji_only:
                if progress is not None and progress["done"]:
                    log.debug("ignoring an event already carried to QQ: %s", event_id)
                    return
                if progress is not None:
                    media_sent = int(progress["media_sent"])
                    labels_done = bool(progress["labels_done"]) or sent > media_sent
                    labels_sent = int(progress["labels_sent"])
                elif sent:
                    media_sent = max(0, sent - 1)
                    labels_done = True
                    labels_sent = 1
                else:
                    media_sent = 0
                    labels_done = False
                    labels_sent = 0
                sent_mxcs = _progress_sent_mxcs(progress)
                reply_to = self._reply_event_id(content)
                mentions = (
                    content.get("m.mentions")
                    if isinstance(content.get("m.mentions"), dict)
                    else None
                )
                total = len(custom_emojis)
                for index, emoji in enumerate(custom_emojis):
                    if sent_mxcs:
                        if emoji.mxc in sent_mxcs:
                            continue
                    elif index < media_sent:
                        continue
                    if index == 0:
                        self._enqueue_media(
                            {
                                "kind": "media",
                                "group": target_group,
                                "persona": persona_name,
                                "strip_prefix": strip_prefix,
                                "room": room_id,
                                "event_id": event_id,
                                "sender": sender,
                                "content": _emoji_media_content(
                                    emoji, reply_to=reply_to, mentions=mentions
                                ),
                                "sticker": True,
                                "custom_emoji": True,
                                "emoji_only": True,
                                "sniff_image": True,
                                "reply_to": reply_to,
                                "skip_label": labels_done,
                                "skip_labels": labels_sent,
                                "media_index": index,
                                "media_total": total,
                            }
                        )
                    else:
                        self._enqueue_media(
                            {
                                "kind": "media",
                                "group": target_group,
                                "persona": persona_name,
                                "strip_prefix": strip_prefix,
                                "room": room_id,
                                "event_id": event_id,
                                "sender": sender,
                                "content": _emoji_media_content(emoji),
                                "sticker": True,
                                "custom_emoji": True,
                                "emoji_only": True,
                                "skip_label": True,
                                "sniff_image": True,
                                "reply_to": None,
                                "media_index": index,
                                "media_total": total,
                            }
                        )
                return
            body = html_body if raw_custom_emojis else plain_body
            formatted_html = (
                content.get("formatted_body")
                if content.get("format") == "org.matrix.custom.html"
                and isinstance(content.get("formatted_body"), str)
                else ""
            )
            reformatted_forward = format_discord_forward(body, formatted_html)
            if reformatted_forward != body:
                body = reformatted_forward
                translate_body = "\n".join(
                    line[2:] if line.startswith("▎ ") else ("" if line == "▎" else line)
                    for line in body.splitlines()[1:]
                ).strip()
            else:
                body, translate_body, _ = localize_systemic_message(
                    body,
                    formatted_html,
                    msgtype=msgtype,
                    sender=sender,
                    from_html=bool(raw_custom_emojis),
                )
            if not body.strip():
                return
            collapsed_multilingual = bool(content.get(SAID_IN_CHINESE))
            if self.cfg.chinese_only_announcements:
                collapsed_body = multilingual.collapse_multilingual_to_chinese(body)
                if collapsed_body != body:
                    body = collapsed_body
                    translate_body = body
                    collapsed_multilingual = True
            links = twitter.find(body) if self.cfg.twitter else []
            og_links = (
                og.find(
                    body,
                    skip_twitter=self.cfg.twitter,
                    allow_domains=self.cfg.og.allow_domains,
                    deny_domains=self.cfg.og.deny_domains,
                )
                if self.cfg.og.enabled
                else []
            )
            if persona_name and og_links:
                og_links = [
                    u for u in og_links if not og.is_github_issue_or_pr_url(u)
                ]
            if links:
                body = twitter.rewrite(body)
            name = await self._display_name(room_id, sender)
            if sticker:
                reply_name = await self._reply_target_name(
                    room_id, sender, content, sticker=True
                )
                if reply_name:
                    name = f"{name} → {reply_name}"
            if strip_prefix:
                room_tag = f"[{label}] " if (self._tagged and room_id != self._incoming) else ""
                text = f"{room_tag}* {body}" if msgtype == "m.emote" else f"{room_tag}{body}"
            else:
                source = f"[{source_tag(sender)}] "
                tag = f"[{label}] " if self._tagged else ""
                text = (
                    f"{source}{tag}* {name} {body}"
                    if msgtype == "m.emote"
                    else f"{source}{tag}{name}: {body}"
                )
            reply_to = self._reply_event_id(content)
            reference = self._reply_reference(event, target_group)
            if (
                reply_to
                and reference is None
                and self.store.superseded(reply_to) != "redacted"
                and (persona_name or not self._inflight_events.get(reply_to))
            ):
                quote_line = await self._reply_quote(room_id, reply_to)
                if quote_line and not text.startswith("> "):
                    text = f"{quote_line}\n{text}"
            mention_ref = False
            if reference is None:
                reference = self._mention_reference(target_group, content, body)
                mention_ref = reference is not None
            primary_group = self.cfg.qq.group
            primary_reply_ref = None
            primary_ping_ref = None
            if persona_name and target_group != primary_group and reference is None:
                primary_reply_ref = self._reply_reference(
                    event, primary_group, qq_only=True
                )
                primary_ping_ref = primary_reply_ref or self._mention_reference(
                    primary_group, content, body
                )
            parts = chunk(text)
            media_sent = int(progress["media_sent"]) if progress is not None else 0
            text_sent = max(0, sent - media_sent)
            for index, part in enumerate(parts):
                if index < text_sent:
                    continue
                # Quoted only after the split: a retry counts the parts, so their number must not hang on a lookup.
                part = await self._quote_message_links(room_id, part)
                self._put(
                    {
                        "kind": "text",
                        "group": target_group,
                        "persona": persona_name,
                        "room": room_id,
                        "sender": sender,
                        "event_id": event_id,
                        "text": part,
                        "reference": reference if index == 0 else None,
                        "reply_to": reply_to if index == 0 else None,
                        "fallback_unquoted": bool(
                            sticker or custom_emojis or mention_ref or persona_name
                        ),
                    }
                )
            if primary_ping_ref and text_sent == 0:
                self._put(
                    {
                        "kind": "text",
                        "group": primary_group,
                        "persona": None,
                        "room": room_id,
                        "event_id": None,
                        "text": f"↑ {name} {'回覆了您' if primary_reply_ref else '提到了您'}",
                        "reference": primary_ping_ref,
                        "reply_to": None,
                        "fallback_unquoted": False,
                    }
                )
            total = len(custom_emojis)
            sent_mxcs = _progress_sent_mxcs(progress)
            for index, emoji in enumerate(custom_emojis):
                if sent_mxcs:
                    if emoji.mxc in sent_mxcs:
                        continue
                elif index < media_sent:
                    continue
                self._enqueue_media(
                    {
                        "kind": "media",
                        "group": target_group,
                        "persona": persona_name,
                        "strip_prefix": strip_prefix,
                        "room": room_id,
                        "event_id": event_id,
                        "sender": sender,
                        "content": _emoji_media_content(emoji),
                        "sticker": True,
                        "custom_emoji": True,
                        "skip_label": True,
                        "sniff_image": True,
                        "reply_to": None,
                        "media_index": index,
                        "media_total": total,
                    }
                )
            if links:
                self._queue_twitter(
                    {
                        "group": self.cfg.qq.group,
                        "link": links[0],
                        "reply_id": None,
                        "room_id": room_id,
                        "matrix_event_id": event_id,
                    }
                )
            if og_links:
                self._queue_og(
                    {
                        "group": self.cfg.qq.group,
                        "url": og_links[0],
                        "reply_id": None,
                    }
                )
            if (
                not collapsed_multilingual
                and not sticker
                and text_sent == 0
                and event_id
                and self._wants_translation(translate_body, room_id, sender, content)
            ):
                self._queue_translate(
                    {
                        "group": self.cfg.qq.group,
                        "room": room_id,
                        "room_label": label,
                        "event_id": event_id,
                        "sender": sender,
                        "sender_name": name,
                        "text": translate_body,
                    }
                )
        elif msgtype in QQ_FILE_TYPES:
            self._enqueue_media(
                {
                    "kind": "media",
                    "group": target_group,
                    "persona": persona_name,
                    "strip_prefix": strip_prefix,
                    "room": room_id,
                    "event_id": event_id,
                    "sender": sender,
                    "content": content,
                    "sticker": sticker,
                    "reply_to": self._reply_event_id(content),
                    "media_index": 0,
                    "media_total": 1,
                }
            )
            if not sticker and event_id:
                _, translate_caption = _media_caption_parts(content, sender=sender)
                if translate_caption and self._wants_translation(
                    translate_caption, room_id, sender, content
                ):
                    name = await self._display_name(room_id, sender)
                    self._queue_translate(
                        {
                            "group": self.cfg.qq.group,
                            "room": room_id,
                            "room_label": label,
                            "event_id": event_id,
                            "sender": sender,
                            "sender_name": name,
                            "text": translate_caption,
                        }
                    )

    async def _handle_reaction(
        self, event: dict, room_id: str, sender: str, label: str
    ) -> None:
        if not self.cfg.relay_reactions:
            return
        if is_network_bot(sender):
            log.debug("ignoring reaction from bridge bot %s", sender)
            return
        event_id = event.get("event_id", "")
        if event_id and self.store.relayed_qq(event_id):
            log.debug("ignoring a reaction already carried to QQ: %s", event_id)
            return
        progress = self.store.media_progress(event_id) if event_id else None
        sent = self.store.sent_count(event_id) if event_id else 0
        if progress is not None and progress["done"]:
            log.debug("ignoring a reaction already carried to QQ: %s", event_id)
            return
        content = event.get("content") or {}
        relates = content.get("m.relates_to") or {}
        if relates.get("rel_type") != "m.annotation":
            return
        target = relates.get("event_id")
        if not isinstance(target, str) or not target:
            return
        raw_key = relates.get("key")
        mxc = raw_key.strip() if isinstance(raw_key, str) else ""
        is_custom_mxc = mxc.startswith("mxc://")
        if not is_custom_mxc and sent:
            log.debug("ignoring a reaction already carried to QQ: %s", event_id)
            return
        if is_custom_mxc and progress is None and sent:
            log.debug("ignoring a reaction already carried to QQ: %s", event_id)
            return
        emoji = format_reaction_key(raw_key, content=content, relates=relates)
        if not emoji:
            return
        persona_name, target_group, strip_prefix = self._persona_route(sender)
        reference = (
            None
            if self.store.superseded(target)
            else self._reference_for_event(target, target_group)
        )
        reference_event = None
        if reference is None:
            if not self._inflight_events.get(target) and not self._reference_for_event(
                target, target_group
            ):
                log.debug("ignoring reaction to unbridged event %s", target)
                return
            reference_event = target
        name = await self._display_name(room_id, sender)
        if strip_prefix:
            room_tag = f"[{label}] " if (self._tagged and room_id != self._incoming) else ""
            text = chunk(f"{room_tag}reacted with {emoji}")[0]
        else:
            source = f"[{source_tag(sender)}] "
            tag = f"[{label}] " if self._tagged else ""
            text = chunk(f"{source}{tag}{name} reacted with {emoji}")[0]
        if is_custom_mxc:
            discord_meta = content.get("fi.mau.discord.reaction")
            animated = bool(
                isinstance(discord_meta, dict) and discord_meta.get("animated")
            )
            self._enqueue_media(
                {
                    "kind": "media",
                    "group": target_group,
                    "persona": persona_name,
                    "strip_prefix": strip_prefix,
                    "room": room_id,
                    "event_id": event_id,
                    "sender": sender,
                    "content": _emoji_media_content(
                        CustomEmoji(mxc=mxc, shortcode=emoji, animated=animated)
                    ),
                    "custom_emoji": True,
                    "sniff_image": True,
                    "reaction": True,
                    "caption": text,
                    "fallback_text": text,
                    "text_required": True,
                    "reference": reference,
                    "reference_event": reference_event,
                    "reply_to": None,
                    "skip_label": bool(progress["labels_done"]) if progress is not None else False,
                    "skip_labels": int(progress["labels_sent"]) if progress is not None else 0,
                    "media_index": 0,
                    "media_total": 1,
                }
            )
            return
        self._put(
            {
                "kind": "text",
                "group": target_group,
                "persona": persona_name,
                "room": room_id,
                "event_id": event_id,
                "text": text,
                "reference": reference,
                "reference_event": reference_event,
                "fallback_unquoted": bool(persona_name),
            }
        )

    def _in_chinese_once(self, event: dict, room_id: str, sender: str, content: dict) -> dict | None:
        """The content of an event as QQ gets it: a bot's post in several languages, one post or many,
        arrives once and in Chinese. None for a part that is not sent."""
        if not self.cfg.chinese_only_announcements or sender not in {*self.cfg.bots, *self.cfg.translate.bot_senders}:
            return content
        if content.get("msgtype") != "m.text" or is_edit(content):
            return content
        welcome, body, at = content.get(WELCOME_CONTENT_KEY), str(content.get("body") or ""), _sent_at(event)
        chinese = welcome.get("zh") if isinstance(welcome, dict) else None
        if isinstance(chinese, str):
            if not chinese.strip():
                log.info("leaving out %s, a further part of a welcome", event.get("event_id"))
                return None
        else:
            # An answer may quote sentences of several languages, so only a post of its own is cut.
            chinese = None if content.get("m.relates_to") else multilingual.chinese_of_a_bot_post(body)
            if chinese is None:
                since = self._many_languages.get((room_id, sender))
                if (
                    since is not None
                    and 0 <= at - since <= LATE_PART_SECONDS * 1000
                    and not content.get("m.relates_to")
                    and multilingual.has_no_chinese(body)
                ):
                    log.info("leaving out %s, a late part of a post in several languages", event.get("event_id"))
                    return None
                return content
            self._many_languages[(room_id, sender)] = at
        return {
            **{key: value for key, value in content.items() if key not in ("format", "formatted_body")},
            "body": chinese.strip(),
            SAID_IN_CHINESE: True,
        }

    def _hold(self, event: dict, room_id: str, sender: str) -> None:
        if event_id := event.get("event_id"):
            self.store.hold(event_id)
        self._held_last[(room_id, sender)] = _sent_at(event)

    def _answers_held(self, event: dict, room_id: str, sender: str, content: dict) -> bool:
        """Whether a bot's message answers or edits one that was left out of QQ, or is the picture to such an answer."""
        if event.get("event_id") and self.store.held(event["event_id"]):
            return True
        if is_edit(content):
            target = (content.get("m.relates_to") or {}).get("event_id")
            return isinstance(target, str) and self.store.held(target)
        if target := self._reply_event_id(content):
            held = self.store.held(target)
        else:
            since = self._held_last.get((room_id, sender))
            held = (
                content.get("msgtype") == "m.image"
                and not _media_caption(content)
                and since is not None
                and 0 <= _sent_at(event) - since <= FOLLOWING_PICTURE_MS
            )
        if not held:
            self._held_last.pop((room_id, sender), None)
        return held

    def _same_drawing(self, event: dict, group: str, content: dict) -> str | None:
        """The event that brought the same picture with the same words to the group a few minutes ago, if it got there
        or is on its way. The bytes are compared by their number, since each upload may have an address of its own."""
        if content.get("msgtype") != "m.image":
            return None
        info = content.get("info") if isinstance(content.get("info"), dict) else {}
        file = content.get("file") if isinstance(content.get("file"), dict) else {}
        picture = (info.get("size"), info.get("w"), info.get("h")) if info.get("size") else content.get("url") or file.get("url")
        words = strip_reply_fallback(str(content.get("body") or "")).strip()
        now, event_id = _sent_at(event), event.get("event_id", "")
        self._drawings = {key: seen for key, seen in self._drawings.items() if abs(now - seen[1]) <= SAME_DRAWING_MS}
        key = (group, event.get("sender"), words, picture)
        first = self._drawings.get(key)
        if (
            first
            and first[0] != event_id
            and self.store.superseded(first[0]) is None
            and (self._inflight_events.get(first[0]) or self.store.qq_messages_for_event(first[0]))
        ):
            return first[0]
        self._drawings[key] = (event_id, now)
        return None

    def _forget_drawing(self, event_id: str) -> None:
        """A picture that could not be delivered must not keep the next copy away."""
        self._drawings = {key: seen for key, seen in self._drawings.items() if seen[0] != event_id}

    def _enqueue_media(self, job: dict) -> None:
        loop = asyncio.get_running_loop()
        job = {**job, "ready": loop.create_future(), "sent": asyncio.Event()}
        self._put(job)
        lane = self._videos if job["content"].get("msgtype") == "m.video" else self._images
        lane.put_nowait(job)

    def _ignored(self, sender: str) -> bool:
        if sender == self.bot_mxid or sender.startswith("@qq_"):
            return True
        for pattern in self.cfg.ignore_senders:
            if re.fullmatch(pattern, sender):
                return True
        return False

    async def _reply_quote(self, room_id: str, reply_to: str) -> str:
        """Build a concise '> author: snippet' fallback quote when a Matrix reply target has no
        native QQ message reference in the destination group."""
        t_name, snippet, _ = await self._message_gist(room_id, reply_to)
        if t_name and snippet:
            return f"> {t_name}: {snippet}"
        if t_name:
            return f"> {t_name}"
        return ""

    async def _message_gist(self, room_id: str, event_id: str) -> tuple[str, str, int]:
        """Who wrote a message, how it begins and when it was sent; empty when it cannot be read."""
        try:
            target = await self.matrix.event(room_id, event_id)
        except Exception:
            return "", "", 0
        if not isinstance(target, dict):
            return "", "", 0
        t_sender = str(target.get("sender") or "")
        t_content = target.get("content") or {}
        if not isinstance(t_content, dict):
            return "", "", 0
        superseded = self.store.superseded(event_id)
        edited = _edited_content(target)
        if superseded == "redacted" or (superseded == "edited" and edited is None):
            # Deleted, or edited to something not known here: what it said before is not repeated.
            return "", "", 0
        t_content = edited or t_content
        raw_body = str(t_content.get("body") or "")
        lines = [ln.strip() for ln in raw_body.splitlines() if ln.strip() and not ln.strip().startswith(">")]
        snippet = " ".join(lines)
        if len(snippet) > 48:
            snippet = snippet[:47] + "…"
        if not snippet:
            msgtype = str(t_content.get("msgtype") or "")
            snippet = "[图片]" if msgtype == "m.image" else ("[文件]" if msgtype == "m.file" else "")
        t_name = await self._display_name(room_id, t_sender) if t_sender else ""
        sent_ts = target.get("origin_server_ts")
        return t_name, snippet, sent_ts if isinstance(sent_ts, int) else 0

    async def _quote_message_links(self, room_id: str, text: str) -> str:
        """Put sender, time and beginning of a message in place of a link to it. A link to another
        room stays, since its readers need not be in that room."""
        quotes: dict[str, str] = {}
        lookups = 0
        for link in _MESSAGE_LINK_RE.finditer(text):
            if lookups >= MAX_QUOTED_LINKS:
                break
            event_id = unquote(link[2])
            if link[0] in quotes or unquote(link[1]) != room_id or self.store.superseded(event_id) == "redacted":
                continue
            lookups += 1
            name, snippet, sent_ts = await self._message_gist(room_id, event_id)
            if not name or not snippet:
                continue
            when = ""
            if sent_ts > 0:
                with contextlib.suppress(ValueError, OverflowError, OSError):
                    when = datetime.datetime.fromtimestamp(sent_ts / 1000, twitter.SHANGHAI).strftime(" %m-%d %H:%M")
            quotes[link[0]] = f"「{name}{when}：{snippet}」"
        quoted = _MESSAGE_LINK_RE.sub(lambda link: quotes.get(link[0], link[0]), text)
        return quoted if utf16_length(quoted) <= max(1800, utf16_length(text)) else text

    def _reference_for_event(
        self, event_id: str, group: str | None = None, *, qq_only: bool = False
    ) -> str | None:
        return self.store.message_reference(event_id, group, qq_only=qq_only)

    @staticmethod
    def _reply_event_id(content: dict) -> str | None:
        relates = content.get("m.relates_to")
        if not isinstance(relates, dict):
            return None
        in_reply_to = relates.get("m.in_reply_to")
        if not isinstance(in_reply_to, dict):
            return None
        target = in_reply_to.get("event_id")
        return target if isinstance(target, str) and target else None

    def _reply_reference(
        self, event: dict, group: str | None = None, *, qq_only: bool = False
    ) -> str | None:
        target = self._reply_event_id(event.get("content") or {})
        if not target or self.store.superseded(target) == "redacted":
            return None
        return self._reference_for_event(target, group, qq_only=qq_only)

    def _mention_reference(
        self, group: str, content: dict, body: str
    ) -> str | None:
        """Resolve an `@QQmember` mention (Matrix pill or plain `@name`) to that member's last QQ message ref.

        QQ Official Bot API v2 does not support active `<@openid>` pings in group text messages,
        so quoting the mentioned member's latest QQ message via `message_reference` is the closest
        way to notify them when a Discord or Matrix user types `@nickname`.
        """
        mentions = content.get("m.mentions")
        user_ids = mentions.get("user_ids") if isinstance(mentions, dict) else None
        if isinstance(user_ids, list):
            prefix = "@qq_"
            suffix = f":{self.domain}".lower()
            for uid in user_ids:
                if not isinstance(uid, str):
                    continue
                lower = uid.lower()
                if lower.startswith(prefix) and lower.endswith(suffix):
                    openid = lower[len(prefix) : -len(suffix)]
                    if openid:
                        ref = self.store.member_last_ref(group, openid)
                        if not ref:
                            base_openid = re.sub(r"_\d+$", "", openid)
                            if base_openid and base_openid != openid:
                                ref = self.store.member_last_ref(group, base_openid)
                        if ref:
                            return ref
        if not body or ("@" not in body and "＠" not in body):
            return None
        candidates = self.store.group_member_refs(group)
        if not candidates:
            return None
        # Longest folded username first so `@Alice Smith` beats `@Alice`, then most recently active.
        folded_candidates = [
            (username, username.casefold(), last_ref, last_ref_ts)
            for username, last_ref, last_ref_ts in candidates
            if not (len(username) == 1 and username.isascii())
        ]
        folded_candidates.sort(key=lambda item: (-len(item[1]), -item[3]))
        folded_body = body.casefold()
        for pos, ch in enumerate(folded_body):
            if ch not in ("@", "＠"):
                continue
            if pos > 0 and not (
                folded_body[pos - 1].isspace()
                or folded_body[pos - 1] in "(（[【,，、:：;；"
                or (not folded_body[pos - 1].isascii() and folded_body[pos - 1].isalnum())
            ):
                continue
            after = pos + 1
            for _username, u_folded, last_ref, _ in folded_candidates:
                if not folded_body.startswith(u_folded, after):
                    continue
                end = after + len(u_folded)
                if (
                    end < len(folded_body)
                    and u_folded[-1].isascii()
                    and (u_folded[-1].isalnum() or u_folded[-1] == "_")
                    and folded_body[end].isascii()
                    and (folded_body[end].isalnum() or folded_body[end] == "_")
                ):
                    continue
                return last_ref
        return None

    async def _reply_target_name(
        self, room_id: str, sender: str, content: dict, *, sticker: bool = False
    ) -> str | None:
        """Display name of the person a media/sticker event replies to, or None."""
        target_sender: str | None = None
        target = self._reply_event_id(content)
        if target:
            try:
                original = await self.matrix.event(room_id, target, self.bot_mxid)
            except (MatrixError, aiohttp.ClientError, asyncio.TimeoutError) as exc:
                log.debug("cannot read reply target %s in %s: %s", target, room_id, exc)
                original = None
            if isinstance(original, dict):
                candidate = original.get("sender")
                if isinstance(candidate, str) and candidate:
                    if candidate == sender:
                        return None
                    target_sender = candidate
        if not target_sender and sticker:
            mentions = content.get("m.mentions")
            user_ids = mentions.get("user_ids") if isinstance(mentions, dict) else None
            if isinstance(user_ids, list):
                targets = list(
                    dict.fromkeys(
                        uid
                        for uid in user_ids
                        if isinstance(uid, str) and uid and uid != sender
                    )
                )
                if len(targets) == 1:
                    target_sender = targets[0]
        if not target_sender:
            return None
        name = await self._member_name(room_id, target_sender)
        return " ".join(name.split()) or None

    async def _display_name(self, room_id: str, user_id: str) -> str:
        return await self._member_name(room_id, user_id) or user_id[1:].split(":", 1)[0]

    async def _member_name(self, room_id: str, user_id: str) -> str:
        """Cache confirmed names only. A localpart fallback is not a reply label."""
        key = (room_id, user_id)
        cached = self._names.get(key)
        if cached and time.time() - cached[1] < 3600:
            return cached[0]
        try:
            member = await self.matrix.member(room_id, user_id)
            name = (member or {}).get("displayname")
        except (MatrixError, aiohttp.ClientError, asyncio.TimeoutError):
            name = None
        if not isinstance(name, str) or not name.strip():
            return ""
        self._names[key] = (name, time.time())
        return name

    async def _room_mention_targets(self, room_id: str) -> list[MentionTarget]:
        """Return non-QQ Matrix room members that plain-text `@name` in QQ can resolve to."""
        now = time.time()
        cached = self._room_members.get(room_id)
        if cached and now - cached[1] < 300.0:
            members = cached[0]
        else:
            joined_fn = getattr(self.matrix, "joined_members", None)
            if joined_fn is None:
                members = cached[0] if cached else {}
            else:
                gen = self._room_members_gen.get(room_id, 0)
                try:
                    raw = await joined_fn(room_id)
                    members = {
                        mxid: str(
                            (info or {}).get("display_name")
                            or (info or {}).get("displayname")
                            or ""
                        ).strip()
                        for mxid, info in (raw or {}).items()
                        if isinstance(mxid, str) and mxid
                    }
                    if self._room_members_gen.get(room_id, 0) == gen:
                        self._room_members[room_id] = (members, now)
                except (MatrixError, aiohttp.ClientError, asyncio.TimeoutError) as exc:
                    log.debug("cannot fetch joined members for %s: %s", room_id, exc)
                    members = cached[0] if cached else {}
        targets: list[MentionTarget] = []
        for mxid, display_name in members.items():
            if mxid == self.bot_mxid or mxid.startswith("@qq_") or is_network_bot(mxid):
                continue
            last_active = self._member_activity.get((room_id, mxid), 0.0)
            if display_name:
                targets.append(
                    MentionTarget(
                        name=display_name,
                        mxid=mxid,
                        display_name=display_name,
                        priority=0,
                        last_active=last_active,
                    )
                )
                base = strip_bridge_suffix(display_name)
                if base and base.casefold() != display_name.casefold():
                    targets.append(
                        MentionTarget(
                            name=base,
                            mxid=mxid,
                            display_name=base,
                            priority=1,
                            last_active=last_active,
                        )
                    )
            if source_tag(mxid) == "M":
                localpart = mxid.removeprefix("@").split(":", 1)[0]
                if localpart and localpart.casefold() != display_name.casefold():
                    targets.append(
                        MentionTarget(
                            name=localpart,
                            mxid=mxid,
                            display_name=display_name or localpart,
                            priority=2,
                            last_active=last_active,
                        )
                    )
        seen_targets = {(t.name.casefold(), t.mxid) for t in targets}
        for pname, client in self._persona_clients.items():
            persona = self._personas_by_name.get(pname)
            if not persona:
                continue
            uname = str(getattr(client, "bot_username", "") or "").strip()
            if not uname or not persona.matrix_users:
                continue
            primary_mxid = persona.matrix_users[0]
            key = (uname.casefold(), primary_mxid)
            if key in seen_targets:
                continue
            seen_targets.add(key)
            targets.append(
                MentionTarget(
                    name=uname,
                    mxid=primary_mxid,
                    display_name=uname,
                    priority=0,
                    last_active=self._member_activity.get((room_id, primary_mxid), 0.0),
                )
            )
        return targets

    async def _redact(self, event: dict) -> None:
        target = event.get("redacts") or (event.get("content") or {}).get("redacts")
        if not target:
            return
        self.store.supersede(target, "redacted")
        _, transient = await self._recall(target)
        if transient:
            # Keep the redaction for retry; the copy that QQ took back is already forgotten.
            self._retry_later()

    async def _recall(self, event_id: str) -> tuple[bool, bool]:
        """Recall every QQ message a Matrix event was sent as (a long text is several) and forget
        those QQ took back. Answers (refused, transient): whether QQ refused some for good, as for
        an old message, and whether some failed in a way worth retrying."""
        refused = transient = False
        recalled = []
        for row in self.store.qq_messages_for_event(event_id):
            try:
                await self._qq_for_group(row["group_openid"]).delete_group_message(
                    row["group_openid"], row["qq_id"]
                )
            except QQError as exc:
                log.info("cannot recall QQ message %s: %s", row["qq_id"], exc)
                if _transient(exc):
                    transient = True
                else:
                    refused = True
                continue
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                log.info("cannot reach QQ to recall %s: %s", row["qq_id"], exc)
                transient = True
                continue
            recalled.append(row["qq_id"])
        self.store.forget_messages(recalled)
        return refused, transient

    @staticmethod
    def _is_noop_edit(
        prev_body: str, prev_html: str, new_body: str, new_html: str
    ) -> bool:
        if new_html and prev_html:
            return new_html == prev_html
        if not new_html and not prev_html:
            return new_body == prev_body
        return False

    def _record_edit_state(self, target: str, raw_body: str, stripped_html: str) -> None:
        self._last_edit_state.pop(target, None)
        self._last_edit_state[target] = (raw_body, stripped_html)
        if len(self._last_edit_state) > 512:
            self._last_edit_state.pop(next(iter(self._last_edit_state)))

    async def _handle_edit(
        self, event: dict, room_id: str, sender: str, label: str, content: dict
    ) -> None:
        """A Matrix edit, by its author, of a text that is on QQ or on its way: queue a job that
        recalls the QQ copy and sends the new text under the original event, so a later edit or
        redaction finds it. From here on the original's old text is never sent again."""
        target = (content.get("m.relates_to") or {}).get("event_id")
        new = content.get("m.new_content")
        edit_id = event.get("event_id", "")
        if not isinstance(target, str) or not isinstance(new, dict) or not edit_id:
            return
        msgtype = new.get("msgtype")
        if msgtype not in ("m.text", "m.emote"):
            log.debug("ignoring an edit of a %s in %s", msgtype, room_id)
            return
        if self.store.edit_done(edit_id) or self.store.superseded(target) == "redacted":
            return
        if sender in self.cfg.bots and content.get(QUIET_EDIT_KEY) is True:
            log.info("leaving QQ as it is for the quiet edit %s of %s", edit_id, target)
            self.store.mark_edit_done(edit_id, target, 0)
            return
        try:
            original = await self.matrix.event(room_id, target, self.bot_mxid)
        except (MatrixError, aiohttp.ClientError, asyncio.TimeoutError) as exc:
            log.info("cannot read %s to check an edit; keeping it for retry: %s", target, exc)
            self._retry_later()
            return
        if not original or original.get("sender") != sender:
            log.info("ignoring an edit of %s by someone other than its author", target)
            return
        sent_ts = event.get("origin_server_ts") if isinstance(event.get("origin_server_ts"), int) else 0
        original_ts = original.get("origin_server_ts")
        recent = isinstance(original_ts, int) and sent_ts - original_ts <= EDIT_WINDOW_MS
        known = (
            self.store.qq_messages_for_event(target)
            or self.store.superseded(target) == "edited"
            or self._inflight_events.get(target)
            or recent
        )
        if not known:
            log.debug("ignoring an edit of %s, which is not on QQ", target)
            return
        html_body, custom_emojis, _ = _extract_message_emojis(new)
        raw_body = strip_reply_fallback(
            html_body if custom_emojis else str(new.get("body") or "")
        )
        if not raw_body.strip():
            return
        orig_content = (
            original.get("content") if isinstance(original.get("content"), dict) else {}
        )
        new_stripped_html = strip_discord_embed_html(str(new.get("formatted_body") or ""))
        orig_stripped_html = strip_discord_embed_html(
            str(orig_content.get("formatted_body") or "")
        )
        orig_body = strip_reply_fallback(str(orig_content.get("body") or ""))
        is_noop = False
        if target in self._last_edit_state:
            prev_body, prev_html = self._last_edit_state[target]
            is_noop = self._is_noop_edit(prev_body, prev_html, raw_body, new_stripped_html)
        elif self.store.superseded(target) != "edited":
            is_noop = self._is_noop_edit(
                orig_body, orig_stripped_html, raw_body, new_stripped_html
            )
        if is_noop:
            log.debug("ignoring no-op or embed-only edit %s of %s", edit_id, target)
            self.store.mark_edit_done(edit_id, target, 0)
            return
        edit_formatted_html = (
            new.get("formatted_body")
            if new.get("format") == "org.matrix.custom.html"
            and isinstance(new.get("formatted_body"), str)
            else ""
        )
        reformatted_edit = format_discord_forward(raw_body, edit_formatted_html)
        if reformatted_edit != raw_body:
            body = reformatted_edit
            translate_body = "\n".join(
                line[2:] if line.startswith("▎ ") else ("" if line == "▎" else line)
                for line in body.splitlines()[1:]
            ).strip()
        else:
            body, translate_body, _ = localize_systemic_message(
                raw_body, edit_formatted_html, msgtype=msgtype, sender=sender
            )
        collapsed_multilingual = False
        if self.cfg.chinese_only_announcements:
            collapsed_body = multilingual.collapse_multilingual_to_chinese(body)
            if collapsed_body != body:
                body = collapsed_body
                translate_body = body
                collapsed_multilingual = True
        if self.cfg.twitter and twitter.find(body):
            body = twitter.rewrite(body)
        body = await self._quote_message_links(room_id, body)
        name = await self._display_name(room_id, sender)
        source = f"[{source_tag(sender)}] "
        tag = f"[{label}] " if self._tagged else ""

        def line(who: str) -> str:
            if msgtype == "m.emote":
                return f"{source}{tag}* {who} {body}"
            return f"{source}{tag}{who}: {body}"

        self.store.supersede(target, "edited")
        edit_job: dict = {
            "kind": "edit",
            "group": self.cfg.qq.group,
            "room": room_id,
            "event_id": target,
            "edit_id": edit_id,
            "sent_ts": sent_ts,
            "text": line(name),
            "marked": line(f"{name} ✎"),
            "raw_body": raw_body,
            "stripped_html": new_stripped_html,
        }
        if not collapsed_multilingual and self._wants_translation(
            translate_body, room_id, sender, content, original.get("content") or {}
        ):
            edit_job["translate_job"] = {
                "group": self.cfg.qq.group,
                "room": room_id,
                "room_label": label,
                "event_id": target,
                "sender": sender,
                "sender_name": name,
                "text": translate_body,
                "edit_ts": sent_ts,
            }
        self._put(edit_job)

    async def _send_edit(self, job: dict) -> None:
        """Recall the original's QQ copy, then send the edited text in its place. A recall that
        failed for now keeps the edit for retry; one QQ refused for good leaves the old copy and
        marks the new text as an edit. An edit older than one already applied, or of a message
        redacted since, sends nothing."""
        target = job["event_id"]
        if self.store.superseded(target) == "redacted":
            log.debug("dropping an edit of %s, redacted since", target)
            return
        if job.get("sent_ts", 0) < self.store.newest_edit(target):
            log.debug("dropping an edit of %s older than one already applied", target)
            self.store.mark_edit_done(job["edit_id"], target, job.get("sent_ts", 0))
            return
        if target in self._last_edit_state and "raw_body" in job:
            prev_body, prev_html = self._last_edit_state[target]
            if self._is_noop_edit(
                prev_body, prev_html, job["raw_body"], job.get("stripped_html", "")
            ):
                log.debug("skipping duplicate queued edit %s of %s", job["edit_id"], target)
                self.store.mark_edit_done(job["edit_id"], target, 0)
                return
        refused, transient = await self._recall(target)
        if transient:
            self._retry_later(job)
            return
        text = job["marked"] if refused else job["text"]
        for part in chunk(text):
            await self._send_text(
                {
                    "kind": "text",
                    "group": job["group"],
                    "room": job["room"],
                    "event_id": job["event_id"],
                    "text": part,
                    "reference": None,
                    "edit": True,
                    "pending": job.get("pending"),
                }
            )
            if job.get("pending") in self._keep:
                return
        if "raw_body" in job:
            self._record_edit_state(target, job["raw_body"], job.get("stripped_html", ""))
        self.store.mark_edit_done(job["edit_id"], job["event_id"], job.get("sent_ts", 0))
        log.info("relayed an edit of %s (%s)", job["event_id"], "kept" if refused else "recalled")
        translate_job = job.get("translate_job")
        if translate_job and self.store.superseded(target) != "redacted":
            self._queue_translate(translate_job)

    # -- outbound queue ---------------------------------------------------

    def _translation_stale(self, event_id: str, edit_ts: int | None = None) -> bool:
        superseded = self.store.superseded(event_id)
        if edit_ts is not None:
            return superseded == "redacted" or self.store.newest_edit(event_id) > edit_ts
        return bool(superseded)

    def _defer_for_target(self, job: dict) -> bool:
        """Hold a reaction or translation until an in-flight target message finishes delivering."""
        ref_event = job.get("reference_event") or job.get("translation_of")
        if (
            not ref_event
            or job.get("reference") is not None
            or self._reference_for_event(ref_event) is not None
            or not self._inflight_events.get(ref_event)
        ):
            return False
        if "sent" in job:
            # Release the prepare worker so a target's forced re-encode behind this
            # reaction can run without deadlocking the lane.
            job["sent"].set()
        self._inflight_waiters.setdefault(ref_event, []).append(job)
        return True

    async def _send_loop(self) -> None:
        while True:
            job = await self._queue.get()
            if job.get("pending") in self._keep:
                # An earlier part of this event failed; parts must reach QQ in
                # order, so the rest waits for the event's retry.
                if "sent" in job:
                    job["sent"].set()
                self._finish(job)
                continue
            if self._defer_for_target(job):
                continue
            deferred = False
            try:
                if job["kind"] == "text":
                    await self._send_text(job)
                elif job["kind"] == "edit":
                    await self._send_edit(job)
                else:
                    deferred = await self._send_media(job)
            except Exception:
                log.exception("failed to send to QQ")
                self._retry_later(job)
            # A cancelled send (shutdown) skips this, so its event is resumed.
            if not deferred:
                self._finish(job)

    def _quota_exhausted(self, group: str) -> bool:
        limiter = self._group_limiters.get(group)
        return bool((limiter and limiter.exhausted()) or self._global.exhausted())

    async def _wait_limits(self, group: str) -> bool:
        limiter = self._group_limiters.setdefault(group, RateLimiter(20, self.cfg.qq.group_per_day))
        if not await limiter.acquire():
            log.warning("daily QQ message quota for %s is used up", group)
            return False
        if not await self._global.acquire():
            return False
        return True

    async def _send_text(self, job: dict) -> bool:
        event_id = job.get("event_id")
        if event_id and not job.get("edit") and self.store.superseded(event_id):
            log.debug("dropping a queued part of %s, edited or redacted since", event_id)
            return False
        reference = job.get("reference")
        translation_of = job.get("translation_of")
        edit_ts = job.get("edit_ts")
        if translation_of:
            if self._translation_stale(translation_of, edit_ts):
                log.debug(
                    "dropping translation for %s, edited or redacted since",
                    translation_of,
                )
                return False
            target_ref = self._reference_for_event(translation_of)
            if target_ref is None:
                if self._inflight_events.get(translation_of):
                    self._inflight_waiters.setdefault(translation_of, []).append(job)
                    return False
                log.debug(
                    "skipping translation; target %s was not delivered to QQ",
                    translation_of,
                )
                return False
            if reference is None and job.get("reply_to"):
                # A post a persona sent has an ID of its own there, which this account cannot quote.
                reference = self._reference_for_event(translation_of, job["group"])
        elif reference is None and job.get("reference_event"):
            reference = self._reference_for_event(job["reference_event"], job["group"])
            if reference is None:
                log.debug(
                    "skipping reaction; target %s was not delivered to QQ",
                    job["reference_event"],
                )
                return False
        elif reference is None and job.get("reply_to"):
            reply_to = job["reply_to"]
            if self.store.superseded(reply_to) != "redacted":
                reference = self._reference_for_event(reply_to, job["group"])
        send_group = job["group"]
        if not await self._wait_limits(send_group):
            self._retry_later(job)
            return False
        qq = self._qq_for_job(job)
        persona_fallback_used = False
        passive_id, passive_seq = self._take_passive_slot(send_group, job.get("msg_id"))
        while True:
            for attempt in range(3):
                if translation_of and self._translation_stale(translation_of, edit_ts):
                    log.debug(
                        "dropping translation for %s before send, superseded since",
                        translation_of,
                    )
                    return False
                encoded_text = og.encode_urls_in_text(job["text"])
                try:
                    response = await qq.send_group_text(
                        send_group,
                        encoded_text,
                        reference=reference,
                        msg_id=passive_id,
                        msg_seq=passive_seq,
                    )
                except QQError as exc:
                    if exc.rate_limited and attempt < 2:
                        await asyncio.sleep(3 * (attempt + 1))
                        continue
                    if (
                        job.get("persona")
                        and not persona_fallback_used
                        and exc.code == 40034105
                    ):
                        log.info(
                            "persona %s cannot send proactively (40034105); falling back to primary bot",
                            job.get("persona"),
                        )
                        persona_fallback_used = True
                        qq = self.qq
                        send_group = self.cfg.qq.group
                        reference = None
                        passive_id, passive_seq = self._take_passive_slot(send_group)
                        break
                    if (
                        reference
                        and job.get("fallback_unquoted")
                        and not _transient(exc)
                    ):
                        log.info(
                            "QQ refused reference on %s (%s); sending unquoted",
                            event_id or translation_of,
                            exc,
                        )
                        reference = None
                        break
                    if passive_id and not _transient(exc) and exc.code != 40034146:
                        log.info(
                            "QQ refused passive msg_id on %s (%s); retrying proactively",
                            event_id or translation_of,
                            exc,
                        )
                        self._retire_passive_msg_id(send_group, passive_id)
                        passive_id, passive_seq = None, 1
                        break
                    log.warning("cannot send to %s: %s", send_group, exc)
                    if _transient(exc):
                        self._retry_later(job)
                    return False
                if translation_of:
                    self._remember_sent(
                        send_group,
                        job["room"],
                        translation_of,
                        response,
                        direction="translation",
                    )
                elif job.get("event_id"):
                    self._remember_sent(send_group, job["room"], job["event_id"], response)
                    if job.get("persona") and not persona_fallback_used and job.get("room"):
                        self._record_persona_sent(
                            self._normalize_persona_at_text(encoded_text),
                            str(job["room"]),
                            str(job["event_id"]),
                        )
                    if not job.get("persona") and self._personas_by_name:
                        norm_sent = self._normalize_persona_at_text(encoded_text)
                        if norm_sent:
                            now_r = time.monotonic()
                            self._recent_primary_relays = [
                                e for e in self._recent_primary_relays if now_r - e[3] <= 10.0
                            ]
                            matched_persona = None
                            for idx_m, (p_grp, p_mid, p_ref, p_norm, p_ts) in enumerate(
                                self._recent_persona_msgs
                            ):
                                if now_r - p_ts <= 10.0 and p_norm == norm_sent:
                                    matched_persona = (p_grp, p_mid, p_ref)
                                    self._recent_persona_msgs.pop(idx_m)
                                    break
                            if matched_persona is not None:
                                self.store.add_message(
                                    matched_persona[1],
                                    matched_persona[0],
                                    job["room"],
                                    job["event_id"],
                                    matched_persona[2],
                                    "matrix",
                                )
                            else:
                                self._recent_primary_relays.append(
                                    (norm_sent, job["room"], (job["event_id"],), now_r)
                                )
                if event_id and not event_id.startswith("command-"):
                    self._last_sent_event = event_id
                    job_sender = job.get("sender")
                    job_room = job.get("room")
                    if (
                        isinstance(job_sender, str)
                        and job_sender
                        and isinstance(job_room, str)
                        and job_room
                    ):
                        self._last_sent_context = (
                            send_group,
                            job_room,
                            job_sender,
                            time.monotonic(),
                        )
                    else:
                        self._last_sent_context = None
                else:
                    self._last_sent_event = ""
                    self._last_sent_context = None
                log.info("sent to QQ group %s: %s", send_group, response.get("id"))
                return True

    async def _prepare_loop(self, lane: asyncio.Queue[dict]) -> None:
        while True:
            job = await lane.get()
            ready: asyncio.Future = job["ready"]
            try:
                result: Prepared | str = await self._prepare_media(job)
            except Unfit as exc:
                result = str(exc)
            except Exception:
                log.exception("failed to prepare media for QQ")
                result = UNREADABLE
            if not ready.done():
                ready.set_result(result)
            # One prepared file per lane at a time keeps memory bounded.
            await job["sent"].wait()

    async def _fetch_media(self, url: str) -> bytes:
        """Download Matrix media, asking again when it is not there yet or the server stumbles."""
        for pause in MEDIA_FETCH_PAUSES:
            try:
                return await self.matrix.download(url, MAX_MATRIX_MEDIA)
            except MatrixError as exc:
                if exc.status != 404 and exc.status < 500:
                    raise
                log.info("media %s answered %s; asking again in %.0f s", url, exc.status, pause)
            except (aiohttp.ClientConnectionError, aiohttp.ClientPayloadError) as exc:
                log.info("cannot fetch media %s (%r); asking again in %.0f s", url, exc, pause)
            await asyncio.sleep(pause)
        return await self.matrix.download(url, MAX_MATRIX_MEDIA)

    async def _prepare_media(self, job: dict) -> Prepared:
        content = job["content"]
        url = content.get("url") or (content.get("file") or {}).get("url")
        if not url:
            raise Unfit(UNREADABLE)
        try:
            data = await self._fetch_media(url)
        except MediaTooLarge as exc:
            raise Unfit(TOO_LARGE) from exc
        except (MatrixError, aiohttp.ClientError, asyncio.TimeoutError) as exc:
            log.warning("media of %s could not be fetched: %r", job["event_id"], exc)
            raise Unfit(UNAVAILABLE) from exc
        info = content.get("info") or {}
        mimetype = str(info.get("mimetype") or "")
        filename = str(content.get("filename") or content.get("body") or "file")
        if job.get("sniff_image"):
            mimetype, filename = _sniff_image_format(data, mimetype, filename)
        prepared = await prepare(
            data,
            str(content.get("msgtype")),
            mimetype,
            filename,
            force=bool(job.get("force")),
        )
        if len(prepared.data) != len(data):
            log.info(
                "shrank %s from %d to %d bytes", job["event_id"], len(data), len(prepared.data)
            )
        return prepared

    def _refusal(self, job: dict, reason: str) -> str:
        """The line for a file QQ did not take, with a link to it where one can be given."""
        content = job["content"]
        link = ""
        mxc = content.get("url")
        if (
            self.cfg.matrix.file_links
            and job.get("event_id")
            and isinstance(mxc, str)
            and re.fullmatch(r"mxc://[^/]+/[^/]+", mxc)
            and reason != UNAVAILABLE
        ):
            name = refusal.file_name(content) or "file"
            token = self.store.link_file(job["event_id"], mxc, name, refusal.LINK_DAYS)
            link = f"{self.cfg.matrix.file_links}/{token}"
        return refusal.notice(content, reason, self._languages.get(job["room"], "en"), link)

    def _superseded_media(self, job: dict) -> str | None:
        event_id = job.get("event_id")
        if not event_id:
            return None
        superseded = self.store.superseded(event_id)
        if superseded == "redacted" or (superseded and job.get("custom_emoji")):
            return superseded
        return None

    async def _send_media(self, job: dict) -> bool:
        """Send prepared media; True when it was put back to wait for preparation. Media redacted
        while it waited is dropped."""
        if reason := self._superseded_media(job):
            log.debug("dropping media %s, %s since", job.get("event_id"), reason)
            job["sent"].set()
            return False
        ready: asyncio.Future = job["ready"]
        if not ready.done():
            await asyncio.wait({ready}, timeout=MEDIA_WAIT)
        if not ready.done():
            # Let later messages pass; the media rejoins the queue once ready.
            ready.add_done_callback(lambda _: self._queue.put_nowait(job))
            return True
        try:
            if reason := self._superseded_media(job):
                log.debug("dropping media %s, %s while preparing", job.get("event_id"), reason)
                return False
            await self._deliver_media(job, ready.result())
        finally:
            job["sent"].set()
        return False

    async def _sender_prefix(self, room_id: str, sender: str) -> str:
        name = await self._display_name(room_id, sender)
        source = f"[{source_tag(sender)}] "
        label = self._labels.get(room_id)
        tag = f"[{label}] " if self._tagged and label else ""
        return f"{source}{tag}{name}"

    def _handle_media_error(self, job: dict, exc: QQError, action: str) -> bool:
        """Return True when the failure triggered a re-encode or retry, False if permanent."""
        if exc.code == QQ_FORMAT_REFUSED and not job.get("force"):
            log.info("QQ refused the format of %s; re-encoding", job["event_id"])
            retry = {
                key: value
                for key, value in job.items()
                if key not in ("ready", "sent")
            }
            self._enqueue_media({**retry, "force": True})
            return True
        log.warning(
            "cannot %s media to %s: %s (trace %s)",
            action,
            job["group"],
            exc,
            exc.trace_id,
        )
        if _transient(exc):
            self._retry_later(job)
            return True
        return False

    async def _prepare_forced_media(self, job: dict) -> Prepared | str:
        try:
            return await self._prepare_media({**job, "force": True})
        except Unfit as exc:
            return str(exc)
        except Exception:
            log.exception("failed to re-encode media for QQ")
            return UNREADABLE

    def _event_interleaved(self, group: str, event_id: str) -> bool:
        """Return True when another message appeared in `group` after `event_id`."""
        if not event_id:
            return False
        if self._last_sent_event is not None:
            return self._last_sent_event != event_id
        last = self.store.last_group_message(group)
        return last is not None and (last[0] != "matrix" or last[1] != event_id)

    def _is_same_speaker_continuation(self, job: dict) -> bool:
        """Return True when the immediately preceding QQ message was from the same
        (group, room, sender) within CONSECUTIVE_MEDIA_LABEL_WINDOW seconds."""
        ctx = self._last_sent_context
        if ctx is None:
            return False
        prev_group, prev_room, prev_sender, prev_ts = ctx
        if time.monotonic() - prev_ts > CONSECUTIVE_MEDIA_LABEL_WINDOW:
            return False
        return (
            prev_group == job.get("group")
            and prev_room == job.get("room")
            and prev_sender == job.get("sender")
        )

    async def _deliver_media(self, job: dict, result: Prepared | str) -> None:
        event_id = job.get("event_id") or ""
        media_index = int(job.get("media_index") or 0)
        media_total = int(job.get("media_total") or 1)
        media_mxc = (
            job["content"].get("url")
            if job.get("custom_emoji") and isinstance(job.get("content"), dict)
            else None
        )

        def mark_media_done() -> None:
            if event_id:
                if isinstance(media_mxc, str) and media_mxc:
                    self.store.note_media_progress(
                        event_id,
                        media_mxc=media_mxc,
                        media_total=media_total,
                    )
                else:
                    self.store.note_media_progress(
                        event_id,
                        media_sent=media_index + 1,
                        done=(media_index + 1 >= media_total),
                    )

        reference = job.get("reference")
        reply_to: str | None = None
        if reference is None and job.get("reference_event"):
            reference = self._reference_for_event(job["reference_event"], job["group"])
            if reference is None:
                log.debug(
                    "skipping reaction; target %s was not delivered to QQ",
                    job["reference_event"],
                )
                return
        elif reference is None and not job.get("reaction"):
            reply_to = job.get("reply_to") or self._reply_event_id(job["content"])
            reference = (
                self._reference_for_event(reply_to, job["group"])
                if reply_to and self.store.superseded(reply_to) != "redacted"
                else None
            )

        skip_label = bool(job.get("skip_label"))
        skip_labels = int(job.get("skip_labels") or 0)
        restored_attribution = False
        # If a media retry or slow custom emoji lands after another message in
        # the QQ group, restore speaker attribution so it never appears under
        # another speaker's message.
        if (
            skip_label
            and not job.get("reaction")
            and self._event_interleaved(job["group"], event_id)
        ):
            skip_label = False
            skip_labels = 0
            restored_attribution = True
        custom_caption = job.get("caption")
        fallback_text = job.get("fallback_text")
        media_caption = ""
        if (
            not skip_label
            and not restored_attribution
            and custom_caption is None
            and not job.get("sticker")
            and not job.get("custom_emoji")
        ):
            media_caption = _media_caption(job["content"])
            if media_caption and self.cfg.twitter and twitter.find(media_caption):
                media_caption = twitter.rewrite(media_caption)
        if (
            reference is None
            and reply_to is None
            and not skip_label
            and not job.get("reaction")
            and not job.get("reference_event")
        ):
            reference = self._mention_reference(
                job["group"], job["content"], media_caption
            )
        if media_caption:
            media_caption = await self._quote_message_links(job["room"], media_caption)

        room_tag = ""
        strip_prefix = bool(job.get("strip_prefix"))
        speaker = ""
        reply_name = ""
        if not skip_label and custom_caption is None and not strip_prefix:
            prefix = await self._sender_prefix(job["room"], job["sender"])
            reply_name = await self._reply_target_name(
                job["room"],
                job["sender"],
                job["content"],
                sticker=bool(job.get("sticker")),
            )
            speaker = f"{prefix} → {reply_name}" if reply_name else prefix

        can_coalesce_label = (
            not skip_label
            and not isinstance(result, str)
            and custom_caption is None
            and not media_caption
            and reference is None
            and reply_to is None
            and not reply_name
            and not job.get("reaction")
            and not job.get("reference_event")
        )

        if skip_label:
            label_parts: list[str] = []
        elif custom_caption is not None:
            label_parts = [custom_caption]
        elif strip_prefix:
            room_label = self._labels.get(job["room"], "")
            room_tag = (
                f"[{room_label}] "
                if (self._tagged and job["room"] != self._incoming and room_label)
                else ""
            )
            if media_caption:
                label_parts = chunk(f"{room_tag}{media_caption}")
            elif room_tag:
                label_parts = [chunk(room_tag.strip())[0]]
            else:
                label_parts = []
        elif media_caption:
            label_parts = chunk(f"{speaker}: {media_caption}")
        else:
            label_parts = [chunk(f"{speaker}:")[0]]

        shortcode = str(job["content"].get("body") or "[custom emoji]")
        # A file, picture, video or sound somebody sent, whose loss the room is told about.
        attachment = not any(
            job.get(key) for key in ("emoji_only", "custom_emoji", "sticker", "reaction", "fallback_text")
        )

        async def send_post_label_notice(reason: str | None) -> None:
            if job.get("emoji_only"):
                notice_text = chunk(shortcode)[0]
            elif job.get("reaction"):
                return
            elif job.get("sticker"):
                log.warning("sticker %s was not sent to QQ: %s", event_id, reason)
                notice_text = _sticker_emoji(job["content"].get("body"))
                if not notice_text:
                    return
            else:
                notice_text = chunk(self._refusal(job, reason or UNREADABLE))[0]
            await self._send_text(
                {
                    "group": job["group"],
                    "room": job["room"],
                    "event_id": job["event_id"],
                    "text": notice_text,
                    "persona": job.get("persona"),
                    "reference": None,
                    "fallback_unquoted": True,
                    "pending": job.get("pending"),
                }
            )

        async def upload(media: Prepared) -> str:
            return await qq.upload_group_media(job["group"], media.data, media.filename, media.file_type)

        if isinstance(result, str):
            self._forget_drawing(event_id)

        async def send_upload_failure(*, after_label: bool = False) -> None:
            self._forget_drawing(event_id)
            log.warning("QQ did not take the upload of %s; using text fallback", event_id)
            if self._superseded_media(job):
                return
            if after_label or skip_label:
                await send_post_label_notice(UNREADABLE)
                if job.get("pending") not in self._keep:
                    mark_media_done()
            else:
                await self._deliver_media(job, UNREADABLE)

        if isinstance(result, str):
            if skip_label:
                if job.get("emoji_only") or attachment:
                    await send_post_label_notice(result)
                    if job.get("pending") in self._keep:
                        return
                mark_media_done()
                return
            attribution = room_tag if strip_prefix else f"{speaker}: "
            if fallback_text:
                failure_parts = [fallback_text]
            elif job.get("emoji_only"):
                failure_parts = [chunk(f"{attribution}{shortcode}")[0]]
            elif job.get("sticker"):
                log.warning("sticker %s was not sent to QQ: %s", event_id, result)
                notice = _sticker_emoji(job["content"].get("body"))
                failure_parts = [chunk(f"{attribution}{notice}")[0]] if notice else []
            else:
                notice = self._refusal(job, result)
                failure_parts = (
                    chunk(f"{attribution}{media_caption}\n{notice}")
                    if media_caption
                    else [chunk(f"{attribution}{notice}")[0]]
                )
            for idx, part in enumerate(failure_parts):
                if idx < skip_labels:
                    continue
                sent_ok = await self._send_text(
                    {
                        "group": job["group"],
                        "room": job["room"],
                        "event_id": job["event_id"],
                        "text": part,
                        "persona": job.get("persona"),
                        "reference": reference if idx == 0 else None,
                        "fallback_unquoted": not job.get("reaction"),
                        "pending": job.get("pending"),
                    }
                )
                if job.get("pending") in self._keep:
                    return
                if sent_ok and event_id:
                    self.store.note_media_progress(event_id, labels_sent=idx + 1)
            if event_id:
                self.store.note_media_progress(event_id, labels_done=True)
            mark_media_done()
            return

        if self._superseded_media(job):
            return
        if self._quota_exhausted(job["group"]):
            log.warning("daily QQ message quota for %s is used up", job["group"])
            self._retry_later(job)
            return

        # Upload before posting the label so a format-refusal re-encode or
        # transient upload error never sends a duplicate label.
        qq = self._qq_for_job(job)
        forced = bool(job.get("force"))
        prepared = result
        file_info: str | None = None
        tried_again = False
        while True:
            try:
                file_info = await upload(prepared)
                break
            except QQError as exc:
                if exc.code == 850012:
                    if job.get("sticker") and not tried_again:
                        tried_again = True
                        log.info("QQ upload %s for the sticker %s; once more", exc, event_id)
                        await asyncio.sleep(STICKER_RETRY_PAUSE)
                        continue
                    await send_upload_failure()
                    return
                if (
                    exc.code == QQ_FORMAT_REFUSED
                    and not forced
                    and (job.get("emoji_only") or media_total > 1)
                ):
                    log.info("QQ refused the format of %s; re-encoding inline", event_id)
                    forced = True
                    reprepared = await self._prepare_forced_media(job)
                    if isinstance(reprepared, str):
                        if attachment:
                            await self._deliver_media(job, reprepared)
                            return
                        if job.get("emoji_only"):
                            if skip_label:
                                await send_post_label_notice(reprepared)
                            else:
                                await self._send_text(
                                    {
                                        "group": job["group"],
                                        "room": job["room"],
                                        "event_id": job["event_id"],
                                        "text": chunk(f"{speaker}: {shortcode}")[0],
                                        "reference": reference,
                                        "fallback_unquoted": True,
                                        "pending": job.get("pending"),
                                    }
                                )
                            if job.get("pending") in self._keep:
                                return
                        if event_id:
                            self.store.note_media_progress(event_id, labels_done=True)
                        mark_media_done()
                        return
                    if self._superseded_media(job):
                        return
                    prepared = reprepared
                    continue
                if not self._handle_media_error(job, exc, "upload"):
                    if attachment:
                        await send_upload_failure()
                        return
                    if skip_label:
                        if job.get("emoji_only"):
                            await send_post_label_notice(None)
                            if job.get("pending") in self._keep:
                                return
                        mark_media_done()
                        return
                    if fallback_text:
                        perm_parts = [fallback_text]
                    elif job.get("emoji_only") and speaker:
                        perm_parts = [chunk(f"{speaker}: {shortcode}")[0]]
                    else:
                        perm_parts = []
                    for idx, part in enumerate(perm_parts):
                        if idx < skip_labels:
                            continue
                        sent_ok = await self._send_text(
                            {
                                "group": job["group"],
                                "room": job["room"],
                                "event_id": job["event_id"],
                                "text": part,
                                "reference": reference if idx == 0 else None,
                                "fallback_unquoted": not job.get("reaction"),
                                "pending": job.get("pending"),
                            }
                        )
                        if job.get("pending") in self._keep:
                            return
                        if sent_ok and event_id:
                            self.store.note_media_progress(event_id, labels_sent=idx + 1)
                    if event_id:
                        self.store.note_media_progress(event_id, labels_done=True)
                    mark_media_done()
                return
        assert file_info is not None

        # Re-check continuation after upload so any QQ message that arrived
        # during the upload restores attribution.
        if can_coalesce_label and self._is_same_speaker_continuation(job):
            label_parts = []

        # QQ renders `content` on msg_type=7 below the image; send the label or
        # caption first as text so attribution and quotes always appear above media.
        for idx, part in enumerate(label_parts):
            if idx < skip_labels:
                continue
            sent_ok = await self._send_text(
                {
                    "group": job["group"],
                    "persona": job.get("persona"),
                    "room": job["room"],
                    "event_id": job["event_id"],
                    "text": part,
                    "reference": reference if idx == 0 else None,
                    "fallback_unquoted": not job.get("reaction"),
                    "pending": job.get("pending"),
                }
            )
            if job.get("pending") in self._keep:
                return
            if sent_ok and event_id:
                self.store.note_media_progress(event_id, labels_sent=idx + 1)
            if not sent_ok and job.get("reaction"):
                if event_id:
                    self.store.note_media_progress(event_id, labels_done=True)
                mark_media_done()
                return
        if label_parts and event_id:
            self.store.note_media_progress(
                event_id, labels_sent=len(label_parts), labels_done=True
            )

        if self._superseded_media(job):
            log.debug("dropping media %s, redacted before send", event_id)
            return
        if not await self._wait_limits(job["group"]):
            self._retry_later(job)
            return
        if self._superseded_media(job):
            log.debug("dropping media %s, redacted during rate limit wait", event_id)
            return

        response: dict | None = None
        passive_id, passive_seq = self._take_passive_slot(job["group"])
        while True:
            reencode = False
            retry_proactive = False
            for attempt in range(3):
                if self._superseded_media(job):
                    log.debug("dropping media %s, redacted before send attempt", event_id)
                    return
                try:
                    response = await qq.send_group_media(
                        job["group"],
                        file_info,
                        content=None,
                        reference=None,
                        msg_id=passive_id,
                        msg_seq=passive_seq,
                    )
                    break
                except QQError as exc:
                    if exc.code == QQ_FORMAT_REFUSED and not forced:
                        log.info(
                            "QQ refused the format of %s on send; re-encoding inline",
                            event_id,
                        )
                        forced = True
                        reencode = True
                        break
                    if passive_id and not _transient(exc) and exc.code != 40034146:
                        log.info(
                            "QQ refused passive msg_id for media %s (%s); retrying proactively",
                            event_id,
                            exc,
                        )
                        self._retire_passive_msg_id(job["group"], passive_id)
                        passive_id, passive_seq = None, 1
                        retry_proactive = True
                        break
                    if _transient(exc) and attempt < 2:
                        await asyncio.sleep(
                            3 * (attempt + 1) if exc.rate_limited else 0.5
                        )
                        continue
                    if not self._handle_media_error(job, exc, "send"):
                        if job.get("emoji_only") or attachment:
                            await send_post_label_notice(None)
                            if job.get("pending") in self._keep:
                                return
                        mark_media_done()
                    return
            if response is not None:
                break
            if retry_proactive:
                continue
            if not reencode:
                return
            reprepared = await self._prepare_forced_media(job)
            if isinstance(reprepared, str):
                if not self._superseded_media(job):
                    await send_post_label_notice(reprepared)
                    if job.get("pending") in self._keep:
                        return
                mark_media_done()
                return
            if self._superseded_media(job):
                return
            if self._quota_exhausted(job["group"]):
                log.warning("daily QQ message quota for %s is used up", job["group"])
                self._retry_later(job)
                return
            try:
                file_info = await upload(reprepared)
            except QQError as exc:
                if exc.code == 850012:
                    await send_upload_failure(after_label=True)
                    return
                if not self._handle_media_error({**job, "force": True}, exc, "upload"):
                    if job.get("emoji_only") or attachment:
                        await send_post_label_notice(None)
                        if job.get("pending") in self._keep:
                            return
                    mark_media_done()
                return
            if not await self._wait_limits(job["group"]):
                self._retry_later(job)
                return

        assert response is not None
        self._remember_sent(job["group"], job["room"], job["event_id"], response)
        if job.get("persona") and job.get("room") and job.get("event_id"):
            self._record_persona_sent("", str(job["room"]), str(job["event_id"]))
        self._last_sent_event = event_id or ""
        job_sender = job.get("sender")
        job_room = job.get("room")
        if (
            not job.get("reaction")
            and isinstance(job_sender, str)
            and job_sender
            and isinstance(job_room, str)
            and job_room
        ):
            self._last_sent_context = (
                job["group"],
                job_room,
                job_sender,
                time.monotonic(),
            )
        else:
            self._last_sent_context = None
        mark_media_done()
        log.info("sent media to QQ group %s: %s", job["group"], response.get("id"))

    def _remember_sent(
        self,
        group: str,
        room: str,
        event_id: str,
        response: dict,
        *,
        direction: str = "matrix",
    ) -> None:
        if not room or not event_id or event_id.startswith("command-"):
            return
        qq_id = response.get("id")
        if not qq_id:
            return
        ref_idx = (response.get("ext_info") or {}).get("ref_idx")
        self.store.add_message(qq_id, group, room, event_id, ref_idx, direction)

    # -- QQ -> Matrix -----------------------------------------------------

    async def on_qq_event(self, event_type: str, data: dict) -> None:
        if not isinstance(data, dict):
            log.info("QQ event %s: %s", _safe_log_str(str(event_type), 64), _summarize_qq_payload(data))
            return
        if event_type in ("GROUP_MESSAGE_CREATE", "GROUP_AT_MESSAGE_CREATE"):
            author = data.get("author") if isinstance(data.get("author"), dict) else {}
            extra_keys = sorted(
                _safe_log_str(str(k), 40)
                for k in data
                if k not in _STANDARD_QQ_MESSAGE_KEYS
            )[:8]
            scene = data.get("message_scene")
            scene_source = (
                _safe_log_str(scene["source"], 40)
                if isinstance(scene, dict) and isinstance(scene.get("source"), str)
                else None
            )
            scene_ext = scene.get("ext") if isinstance(scene, dict) else None
            scene_ext_keys = sorted(
                {
                    _safe_log_str(item.partition("=")[0], 40)
                    for item in scene_ext[:32]
                    if isinstance(item, str)
                    and "=" in item
                    and item.partition("=")[0] not in ("msg_idx", "ref_msg_idx")
                    and not any(
                        part in item.partition("=")[0].lower()
                        for part in _SENSITIVE_QQ_KEY_PARTS
                    )
                }
                if isinstance(scene_ext, list)
                else ()
            )[:8]
            extra_parts: list[str] = []
            if scene_source and scene_source != "default":
                extra_parts.append(f"scene={scene_source}")
            if scene_ext_keys:
                extra_parts.append(f"ext_keys={scene_ext_keys}")
            if extra_keys:
                extra_parts.append(f"extra_keys={extra_keys}")
            extra = _safe_log_str(" " + " ".join(extra_parts), 200) if extra_parts else ""
            raw_type = data.get("message_type")
            msg_type = (
                raw_type
                if isinstance(raw_type, (int, str)) and not isinstance(raw_type, bool)
                else (None if raw_type is None else f"<{type(raw_type).__name__}>")
            )
            log.info(
                "QQ %s group=%s author=%s type=%s%s",
                event_type,
                _safe_log_scalar(data.get("group_openid")),
                _safe_log_scalar(author.get("username")),
                _safe_log_scalar(msg_type, 20),
                extra,
            )
            await self._on_group_message(data)
        elif event_type == "GROUP_ADD_ROBOT":
            log.info("added to QQ group %s", _safe_log_scalar(data.get("group_openid")))
        elif event_type == "GROUP_DEL_ROBOT":
            log.info("removed from QQ group %s", _safe_log_scalar(data.get("group_openid")))
        else:
            log.info(
                "QQ event %s: %s",
                _safe_log_str(str(event_type), 64),
                _summarize_qq_payload(data),
            )

    async def _on_group_message(self, data: dict) -> None:
        group = data.get("group_openid")
        author = data.get("author") or {}
        if not group:
            return
        if group != self.cfg.qq.group:
            log.info("ignoring QQ group %s, which is not the bridged group", group)
            return
        member_id = author.get("member_openid") or author.get("id") or ""
        name = author.get("username") or str(member_id)[:8]
        # Persona echoes carry the only `msg_idx` this bot can resolve a quote with, so they are
        # recorded before messages from bots are dropped.
        if self._is_persona_echo(str(member_id), str(name)):
            ref_idx = self._scene_index(data, "msg_idx")
            qq_id = str(data.get("id") or "")
            if ref_idx or qq_id:
                norm_echo = self._normalize_persona_at_text(str(data.get("content") or ""))
                self._record_persona_echo(norm_echo, group, qq_id, ref_idx)
            log.debug("ignoring echo from persona bot %s (%s)", name, member_id)
            return
        if author.get("bot") or not member_id:
            return
        self.store.set_member(group, member_id, name, author.get("member_role"))
        content = str(data.get("content") or "")
        command_text = strip_leading_mentions(content)
        if command_text.startswith("!qq"):
            self._last_sent_event = ""
            self._last_sent_context = None
            await self._command(group, command_text, str(data.get("id") or "") or None)
            return
        qq_id = str(data.get("id") or "")
        if qq_id and self.store.event_for_qq(qq_id):
            log.debug("dropping redelivered QQ message %s", qq_id)
            return
        self._last_sent_event = ""
        self._last_sent_context = None
        quoted_indexes = self._quoted_indexes(data)
        quoted_target = next(
            (
                target
                for quoted in quoted_indexes
                if (target := self.store.ref_target(group, quoted))
                and target[0]
                and (target[0] == self._incoming or target[0] in self._labels)
            ),
            None,
        )
        msg_ref = data.get("message_reference")
        ref_msg_id = (
            str(msg_ref.get("message_id") or "").strip()
            if isinstance(msg_ref, dict)
            else ""
        )
        if quoted_target is None and ref_msg_id:
            target = self.store.qq_target(ref_msg_id)
            if target and target[0] and (target[0] == self._incoming or target[0] in self._labels):
                quoted_target = target
        quoted_element_atts = self._quoted_element_attachments(data) if quoted_target is None else []
        if quoted_target is None and quoted_element_atts:
            for qatt in quoted_element_atts:
                qfname = str(qatt.get("filename") or "").strip()
                if not qfname:
                    continue
                target = self.store.media_target(group, qfname)
                if target and target[0] and (target[0] == self._incoming or target[0] in self._labels):
                    quoted_target = target
                    break
        room_id = self._incoming
        reply_to: str | None = None
        unresolved_quote = ""
        unresolved_quoted_atts: list[dict] = []
        if quoted_target is not None:
            room_id, reply_to = quoted_target
        elif data.get("message_type") == 103 or quoted_indexes or ref_msg_id:
            elems = data.get("msg_elements")
            elem_keys = (
                sorted(str(k) for k in elems[0])[:8]
                if isinstance(elems, list) and elems and isinstance(elems[0], dict)
                else []
            )
            parallel = data.get("parallel_message")
            parallel_keys = (
                sorted(str(k) for k in parallel)[:8]
                if isinstance(parallel, dict)
                else []
            )
            log.info(
                "unresolved QQ quote group=%s type=%s quoted_indexes=%d ref_prefix=%s has_msg_ref=%s elem_keys=%s parallel_keys=%s",
                group,
                data.get("message_type"),
                len(quoted_indexes),
                quoted_indexes[0][:16] if quoted_indexes else "",
                bool(ref_msg_id),
                elem_keys,
                parallel_keys,
            )
            unresolved_quote = self._unresolved_qq_quote_text(data)
            unresolved_quoted_atts = [
                {**qatt, "trusted_qq_media": True}
                for qatt in quoted_element_atts
                if _attachment_download_url(qatt)
                and str(qatt.get("content_type") or "").lower().startswith("image/")
            ][:1]
        if room_id is None:
            log.warning(
                "QQ message for %s cannot be posted: %s is not resolved",
                group,
                self.cfg.qq.incoming,
            )
            return
        avatar_url = author.get("avatar") if isinstance(author.get("avatar"), str) else None
        ghost = await self._ghost(group, room_id, member_id, name, avatar_url=avatar_url)
        ghost_fallback = ghost == self.bot_mxid
        ref_idx = self._scene_index(data, "msg_idx")
        member_ref = ref_idx or qq_id
        if member_ref:
            self.store.set_member_last_ref(group, str(member_id), member_ref)
        if qq_id:
            self._record_passive_msg_id(group, str(qq_id))
        sent: list[str] = []
        attachments = [
            item for item in data.get("attachments") or [] if isinstance(item, dict)
        ]
        image_attachments = sum(
            1
            for item in attachments
            if str(item.get("content_type") or "").startswith("image/")
        )
        sticker_image = image_attachments > 0
        forwarded_attachments = extract_forwarded_attachments(
            content, data.get("mentions")
        )
        if forwarded_attachments:
            existing_by_url: dict[str, dict] = {}
            for item in attachments:
                if item.get("url"):
                    existing_by_url[normalize_media_url_key(str(item["url"]))] = item
            for item in forwarded_attachments:
                key = normalize_media_url_key(str(item.get("url") or ""))
                if key in existing_by_url:
                    existing_by_url[key]["trusted_qq_media"] = True
                else:
                    existing_by_url[key] = item
                    attachments.append(item)
        if unresolved_quoted_atts:
            seen_att_urls = {
                normalize_media_url_key(str(item.get("url") or ""))
                for item in attachments
                if item.get("url")
            }
            for item in unresolved_quoted_atts:
                ukey = normalize_media_url_key(str(item.get("url") or ""))
                if not ukey or ukey not in seen_att_urls:
                    attachments.append(item)
                    if ukey:
                        seen_att_urls.add(ukey)

        face_assets = await self._resolve_faces(content)
        face_images = {fid: asset.mxc for fid, asset in face_assets.items()}
        qq_faces, face_only = extract_qq_faces(
            content, data.get("mentions"), sticker_image=sticker_image
        )
        resolved_faces = [
            (face, face_assets[face.face_id])
            for face in qq_faces
            if face.face_id in face_assets
        ]
        suppress_face_text = (
            face_only
            and bool(resolved_faces)
            and len(qq_faces) <= MAX_CUSTOM_EMOJIS
            and len(resolved_faces) == len(qq_faces)
        )
        record = forwarded.read_record(
            content, data.get("mentions"), self.domain, message_type=data.get("message_type"),
            face_images=face_images, sticker_image=sticker_image,
        )
        if record is not None:
            resolved_faces, suppress_face_text = [], False
        # Of a forwarded record only the words in front of it are the member's, and only they call somebody.
        said = content if record is None else record.own
        mention_targets = (
            await self._room_mention_targets(room_id)
            if has_plain_at_mention(said)
            else []
        )
        body, html_body, resolved_mentions = render_qq_text_with_mentions(
            said,
            data.get("mentions"),
            self.domain,
            face_images,
            sticker_image=sticker_image,
            mention_targets=mention_targets,
        )
        payload_mentions = data.get("mentions")
        if record is not None:
            payload_mentions = [
                mention
                for mention in payload_mentions or []
                if isinstance(mention, dict)
                and any(
                    f"<@{mention.get(key)}>".lower() in said.lower()
                    for key in ("id", "member_openid", "user_openid")
                    if mention.get(key)
                )
            ]
        # QQ takes a call out of the text and leaves a space where it stood, or it names a bot among the mentions.
        bot_called = record is None or content[:1].isspace() or any(
            mention.get("bot") or mention.get("is_you") for mention in payload_mentions
        )
        persona_mentions = self._persona_mentions_from_payload(payload_mentions)
        for user in self._consume_persona_at(content):
            if user not in persona_mentions and bot_called:
                persona_mentions.append(user)
        all_persona_users = {
            mxid
            for pname in self._persona_clients
            for mxid in (
                self._personas_by_name[pname].matrix_users
                if pname in self._personas_by_name
                else ()
            )
        }
        if (
            self._persona_clients
            and record is None
            and self._may_contain_persona_at(content)
            and (not all_persona_users or not all_persona_users.issubset(persona_mentions))
        ):
            # When someone @-mentions a persona bot in QQ, QQ strips @bot (leaving
            # whitespace around the mention site) or emits a <@openid> tag, and delivers
            # GROUP_MESSAGE_CREATE + GROUP_AT_MESSAGE_CREATE over separate WebSockets.
            # Accumulate across the 350 ms window so multiple mentioned personas can all
            # arrive, stopping early only when every configured persona is already matched.
            for _ in range(7):
                await asyncio.sleep(0.05)
                for user in self._consume_persona_at(content):
                    if user not in persona_mentions:
                        persona_mentions.append(user)
                if all_persona_users and all_persona_users.issubset(persona_mentions):
                    break
        all_mentions = list(persona_mentions)
        for mxid in self._expand_persona_users(resolved_mentions):
            if mxid not in all_mentions:
                all_mentions.append(mxid)
        fallback_body, fallback_html = ("", "")
        sticker_fallback = ""
        if sticker_image and record is None:
            fallback_body, fallback_html, _ = render_qq_text_with_mentions(
                content,
                data.get("mentions"),
                self.domain,
                face_images,
                mention_targets=mention_targets,
            )
            sticker_fallback = sticker_labels(content)
        record_messages: list[dict] = []
        if record is not None:
            for user in persona_mentions:
                called = f"@{await self._display_name(room_id, user)}"
                if called not in body and user not in resolved_mentions:
                    body, html_body = f"{called} {body}".strip(), f"{html.escape(called)} {html_body}".strip()
            record_id = hashlib.sha256((qq_id or content).encode()).hexdigest()[:32]
            record_messages = forwarded.record_messages(
                record, record_id, MATRIX_TEXT_LIMIT, (body, html_body), by=name if ghost_fallback else ""
            )
            body = "\n".join(str(message["body"]) for message in record_messages)
            unresolved_quote = ""
        if unresolved_quote:
            if body:
                body = f"> {unresolved_quote}\n\n{body}"
                if html_body:
                    html_body = f"<blockquote>{html.escape(unresolved_quote)}</blockquote>{html_body}"
            elif attachments or resolved_faces:
                body = f"> {unresolved_quote}"
                html_body = ""
            if suppress_face_text:
                suppress_face_text = False
        if ghost_fallback and name and record is None:
            if body:
                body = f"{name}: {body}"
                if html_body:
                    html_body = f"<strong>{html.escape(name)}</strong>: {html_body}"
            elif attachments and not resolved_faces:
                body = f"[{name}]"
                html_body = ""
            if fallback_body:
                fallback_body = f"{name}: {fallback_body}"
                if fallback_html:
                    fallback_html = f"<strong>{html.escape(name)}</strong>: {fallback_html}"
        text_sent = False
        mentions_sent = False

        async def send_text_body() -> None:
            nonlocal text_sent, mentions_sent
            parts = chunk(body, MATRIX_TEXT_LIMIT) if record is None else []
            part_payloads: list[tuple[dict, list[str]]] = []
            delivered_mentions: set[str] = set()
            for index, part in enumerate(parts):
                payload: dict = {"msgtype": "m.text", "body": part}
                chunk_mentions: list[str] = []
                # Markup cannot be mapped onto arbitrary chunks, so full HTML is kept for
                # single-part messages; multi-part chunks still render plain-text mention pills
                # so downstream bridges (e.g. Discord) ping mentions in later chunks too.
                if html_body and len(parts) == 1:
                    payload["format"] = "org.matrix.custom.html"
                    payload["formatted_body"] = html_body
                    chunk_mentions = list(all_mentions)
                else:
                    if index == 0:
                        chunk_mentions = list(persona_mentions)
                    if mention_targets:
                        _, part_html, part_resolved = render_plain_mentions(
                            part, mention_targets
                        )
                        if part_resolved:
                            payload["format"] = "org.matrix.custom.html"
                            payload["formatted_body"] = part_html
                            for mxid in self._expand_persona_users(part_resolved):
                                if mxid not in chunk_mentions:
                                    chunk_mentions.append(mxid)
                if reply_to and index == 0:
                    payload["m.relates_to"] = {"m.in_reply_to": {"event_id": reply_to}}
                delivered_mentions.update(chunk_mentions)
                part_payloads.append((payload, chunk_mentions))
            for index, message in enumerate(record_messages):
                if reply_to and index == 0:
                    message["m.relates_to"] = {"m.in_reply_to": {"event_id": reply_to}}
                part_payloads.append((message, list(all_mentions) if index == 0 else []))
            # If a plain-text mention straddled a chunk boundary, neither per-chunk render
            # matched it; carry any missing full-message mentions on the first chunk.
            if part_payloads:
                missing_mentions = [
                    mxid for mxid in all_mentions if mxid not in delivered_mentions and record is None
                ]
                if missing_mentions:
                    first_mentions = part_payloads[0][1]
                    for mxid in missing_mentions:
                        if mxid not in first_mentions:
                            first_mentions.append(mxid)
            for payload, chunk_mentions in part_payloads:
                if chunk_mentions:
                    payload["m.mentions"] = {"user_ids": chunk_mentions}
                try:
                    event_id = await self.matrix.send_message(room_id, ghost, payload)
                    sent.append(event_id)
                    text_sent = True
                    if chunk_mentions:
                        mentions_sent = True
                except MatrixError as exc:
                    log.warning("cannot send to %s as %s: %s", room_id, ghost, exc)
                    break

        if body and not suppress_face_text:
            await send_text_body()

        face_sticker_sent = 0
        failed_faces: list[str] = []
        for face, asset in resolved_faces[:MAX_CUSTOM_EMOJIS]:
            info: dict = {"mimetype": asset.mimetype}
            if asset.width > 0 and asset.height > 0:
                info["w"] = asset.width
                info["h"] = asset.height
            if asset.size > 0:
                info["size"] = asset.size
            sticker_payload: dict = {
                "body": face.label,
                "url": asset.mxc,
                "info": info,
            }
            attach_sticker_mentions = False
            if not text_sent and face_sticker_sent == 0:
                if reply_to:
                    sticker_payload["m.relates_to"] = {
                        "m.in_reply_to": {"event_id": reply_to}
                    }
                if all_mentions and not mentions_sent:
                    sticker_payload["m.mentions"] = {"user_ids": all_mentions}
                    attach_sticker_mentions = True
            try:
                event_id = await self.matrix.send_sticker(
                    room_id, ghost, sticker_payload
                )
                if event_id:
                    face_sticker_sent += 1
                    sent.append(event_id)
                    if attach_sticker_mentions:
                        mentions_sent = True
                else:
                    failed_faces.append(face.label)
            except (MatrixError, aiohttp.ClientError, TimeoutError) as exc:
                failed_faces.append(face.label)
                log.warning(
                    "cannot send QQ face sticker %s to %s as %s: %s",
                    face.face_id,
                    room_id,
                    ghost,
                    exc,
                )

        if suppress_face_text:
            if not face_sticker_sent and body:
                await send_text_body()
            elif failed_faces:
                failed_text = " ".join(failed_faces)
                if ghost_fallback and name and not text_sent:
                    failed_text = f"{name}: {failed_text}"
                try:
                    event_id = await self.matrix.send_message(
                        room_id,
                        ghost,
                        {"msgtype": "m.text", "body": failed_text},
                    )
                    if event_id:
                        sent.append(event_id)
                        text_sent = True
                except (MatrixError, aiohttp.ClientError, TimeoutError) as exc:
                    log.warning(
                        "cannot send QQ face fallback to %s as %s: %s",
                        room_id,
                        ghost,
                        exc,
                    )
            if ghost_fallback and name and face_sticker_sent and not text_sent:
                try:
                    event_id = await self.matrix.send_message(
                        room_id,
                        ghost,
                        {"msgtype": "m.text", "body": f"[{name}]"},
                    )
                    if event_id:
                        sent.append(event_id)
                        text_sent = True
                except (MatrixError, aiohttp.ClientError, TimeoutError) as exc:
                    log.warning(
                        "cannot send ghost fallback attribution to %s as %s: %s",
                        room_id,
                        ghost,
                        exc,
                    )

        # Pictures and notices out of a record carry its mark and call nobody.
        record_mark = forwarded.mark(record.title, record_id) if record is not None else {}
        if record is not None:
            mentions_sent = True
        image_delivered = 0
        failed_forwarded: list[str] = []
        oversized_attachments: list[str] = []
        forwarded_deadline = time.monotonic() + 60.0
        for attachment in attachments:
            is_forwarded_att = bool(attachment.get("trusted_qq_media"))
            att_reply = (
                None
                if (is_forwarded_att and text_sent) or (face_sticker_sent and not text_sent)
                else reply_to
            )
            att_mentions = all_mentions if (all_mentions and not mentions_sent) else None
            timeout_s: float | None = None
            if is_forwarded_att:
                remaining = forwarded_deadline - time.monotonic()
                if remaining <= 0:
                    failed_forwarded.append(str(attachment.get("filename") or "file"))
                    log.warning("forwarded attachment budget exhausted; skipping %s", attachment.get("filename"))
                    continue
                timeout_s = min(20.0, remaining)
            try:
                att_kwargs: dict = {"reply_to": att_reply, "timeout": timeout_s}
                if att_mentions:
                    att_kwargs["mentions"] = att_mentions
                if record_mark:
                    att_kwargs["extra"] = record_mark
                event_id = await self._send_attachment(
                    room_id,
                    ghost,
                    attachment,
                    **att_kwargs,
                )
                if event_id:
                    att_fname = str(attachment.get("filename") or "").strip()
                    if att_fname:
                        self.store.set_media_target(group, att_fname, room_id, event_id)
                    if str(attachment.get("content_type") or "").startswith("image/"):
                        image_delivered += 1
                    sent.append(event_id)
                    if att_mentions:
                        mentions_sent = True
                    notice = self.cfg.attachment_notice
                    declared = _attachment_size_bytes(attachment)
                    if (
                        notice.above_bytes is not None
                        and declared is not None
                        and declared > notice.above_bytes
                    ):
                        oversized_attachments.append(
                            _format_large_attachment(attachment, notice.label)
                        )
            except MatrixError as exc:
                if isinstance(exc, MediaTooLarge) or exc.status == 413:
                    name = str(attachment.get("filename") or "file")
                    size = _attachment_size_bytes(attachment)
                    url = _attachment_download_url(attachment)
                    log.warning(
                        "cannot relay oversized attachment %s (size=%s, url=%s): %s",
                        name,
                        size if size is not None else "unknown",
                        _redact_url_for_log(url),
                        exc,
                    )
                    if is_forwarded_att:
                        failed_forwarded.append(name)
                    else:
                        oversized_attachments.append(_format_oversized_attachment(attachment))
                else:
                    log.warning("cannot relay attachment: %s", exc)
                    if is_forwarded_att:
                        failed_forwarded.append(str(attachment.get("filename") or "file"))
            except Exception as exc:
                log.warning("cannot relay attachment: %s", exc)
                if is_forwarded_att:
                    failed_forwarded.append(str(attachment.get("filename") or "file"))

        if oversized_attachments:
            oversized_note = "\n".join(oversized_attachments)
            if record is not None:
                oversized_note = forwarded.notice(record.title, oversized_note)
            payload: dict = {"msgtype": "m.text", "body": oversized_note, **record_mark}
            if reply_to and not text_sent:
                payload["m.relates_to"] = {"m.in_reply_to": {"event_id": reply_to}}
            attach_oversized_mentions = bool(all_mentions and not mentions_sent)
            if attach_oversized_mentions:
                payload["m.mentions"] = {"user_ids": all_mentions}
            try:
                event_id = await self.matrix.send_message(room_id, ghost, payload)
                if event_id:
                    sent.append(event_id)
                    if attach_oversized_mentions:
                        mentions_sent = True
            except Exception as exc:
                log.warning("cannot send oversized attachment notice: %s", exc)

        if failed_forwarded:
            failed_note = " ".join(f"[附件下载失败: {name}]" for name in failed_forwarded)
            if record is not None:
                failed_note = forwarded.notice(record.title, failed_note)
            failed_payload: dict = {"msgtype": "m.text", "body": failed_note, **record_mark}
            attach_failed_mentions = bool(all_mentions and not mentions_sent)
            if attach_failed_mentions:
                failed_payload["m.mentions"] = {"user_ids": all_mentions}
            try:
                event_id = await self.matrix.send_message(room_id, ghost, failed_payload)
                if event_id:
                    sent.append(event_id)
                    if attach_failed_mentions:
                        mentions_sent = True
            except Exception as exc:
                log.warning("cannot send forwarded attachment failure notice: %s", exc)

        if sticker_fallback and image_delivered < image_attachments:
            fallback = sticker_fallback if text_sent else fallback_body
            fallback_parts = chunk(fallback, MATRIX_TEXT_LIMIT)
            for index, part in enumerate(fallback_parts):
                payload = {"msgtype": "m.text", "body": part}
                if not text_sent and fallback_html and len(fallback_parts) == 1:
                    payload["format"] = "org.matrix.custom.html"
                    payload["formatted_body"] = fallback_html
                if reply_to and index == 0:
                    payload["m.relates_to"] = {"m.in_reply_to": {"event_id": reply_to}}
                attach_fallback_mentions = bool(
                    not mentions_sent and all_mentions and index == 0
                )
                if attach_fallback_mentions:
                    payload["m.mentions"] = {"user_ids": all_mentions}
                try:
                    event_id = await self.matrix.send_message(room_id, ghost, payload)
                    sent.append(event_id)
                    if attach_fallback_mentions:
                        mentions_sent = True
                except Exception as exc:
                    log.warning(
                        "cannot send sticker fallback to %s as %s: %s",
                        room_id,
                        ghost,
                        exc,
                    )
                    break

        if (
            not sent
            and all_mentions
            and not body
            and not attachments
            and not resolved_faces
        ):
            bare_body, bare_html = self._format_bare_mentions(room_id, all_mentions)
            if ghost_fallback and name:
                bare_body = f"{name}: {bare_body}"
                bare_html = f"<strong>{html.escape(name)}</strong>: {bare_html}"
            bare_payload: dict = {
                "msgtype": "m.text",
                "body": bare_body,
                "format": "org.matrix.custom.html",
                "formatted_body": bare_html,
                "m.mentions": {"user_ids": all_mentions},
            }
            if reply_to:
                bare_payload["m.relates_to"] = {"m.in_reply_to": {"event_id": reply_to}}
            try:
                event_id = await self.matrix.send_message(room_id, ghost, bare_payload)
                if event_id:
                    sent.append(event_id)
            except MatrixError as exc:
                log.warning("cannot send bare mention to %s as %s: %s", room_id, ghost, exc)

        if qq_id:
            self.store.add_message(
                qq_id, group, room_id, sent[0] if sent else None, ref_idx, "qq"
            )
            if len(sent) > 1:
                self.store.add_message_events(qq_id, group, sent[1:], ref_idx, "qq")
            if sent and self._persona_clients:
                norm_text = self._normalize_persona_at_text(content)
                if norm_text:
                    now_r = time.monotonic()
                    self._recent_primary_relays = [
                        e for e in self._recent_primary_relays if now_r - e[3] <= 10.0
                    ]
                    self._recent_persona_msgs = [
                        e for e in self._recent_persona_msgs if now_r - e[4] <= 10.0
                    ]
                    correlated = False
                    kept_p: list[tuple[str, str, str | None, str, float]] = []
                    for p_group, p_msg_id, p_ref_idx, p_norm, p_ts in self._recent_persona_msgs:
                        if p_norm == norm_text:
                            self.store.add_message(
                                p_msg_id, p_group, room_id, sent[0], p_ref_idx, "qq"
                            )
                            if len(sent) > 1:
                                self.store.add_message_events(
                                    p_msg_id, p_group, sent[1:], p_ref_idx, "qq"
                                )
                            correlated = True
                        else:
                            kept_p.append((p_group, p_msg_id, p_ref_idx, p_norm, p_ts))
                    self._recent_persona_msgs = kept_p
                    if not correlated:
                        self._recent_primary_relays.append((norm_text, room_id, tuple(sent), now_r))
            links = twitter.find(body) if self.cfg.twitter else []
            if links:
                self._queue_twitter(
                    {
                        "group": group,
                        "link": links[0],
                        "reply_id": qq_id or None,
                        "room_id": room_id,
                        "matrix_event_id": sent[0] if sent else None,
                    }
                )
            og_links = (
                og.find(
                    body,
                    skip_twitter=self.cfg.twitter,
                    allow_domains=self.cfg.og.allow_domains,
                    deny_domains=self.cfg.og.deny_domains,
                )
                if self.cfg.og.enabled
                else []
            )
            if og_links:
                self._queue_og(
                    {
                        "group": group,
                        "url": og_links[0],
                        "reply_id": qq_id or None,
                        "pending": None,
                    }
                )

    # -- link expansion ---------------------------------------------------

    async def _twitter_loop(self) -> None:
        while True:
            job = await self._twitter.get()
            delivered = False
            try:
                delivered = await self._expand_tweet(job)
            except Exception:
                log.exception("failed to expand a tweet")
            if not delivered:
                self._retry_later(job)
            self._finish(job)

    async def _expand_tweet(self, job: dict) -> bool:
        """Expand one link; False asks the pending-event retry to keep it."""
        link: twitter.Link = job["link"]
        group = job["group"]
        room_id = job.get("room_id")
        matrix_key = f"matrix:{room_id}" if room_id else None
        qq_recent = self.store.tweet_recent(group, link.status, 600)
        matrix_recent = bool(
            matrix_key and self.store.tweet_recent(matrix_key, link.status, 600)
        )
        if qq_recent and (matrix_key is None or matrix_recent):
            log.debug("tweet %s was expanded recently", link.status)
            return True
        post = await twitter.fetch(self.matrix.session, link)
        if post is None:
            # A deleted or protected post will not appear on a retry either.
            return True
        delivered = True
        if not qq_recent:
            delivered = await self._send_tweet_post(post, group, job.get("reply_id"))
            if delivered:
                self.store.mark_tweet(group, link.status)
        if matrix_key and not matrix_recent:
            preview = await twitter.probe_preview(self.matrix.session, link)
            if preview.unpreviewable:
                matrix_ok = await self._send_tweet_matrix(
                    post,
                    room_id,
                    job.get("matrix_event_id"),
                    spoiler=preview.age_restricted or post.sensitive,
                    age_restricted=preview.age_restricted,
                )
                if matrix_ok:
                    self.store.mark_tweet(matrix_key, link.status)
                else:
                    delivered = False
        return delivered

    async def _send_tweet_matrix(
        self,
        post: twitter.Post,
        room_id: str,
        reply_event_id: str | None = None,
        *,
        spoiler: bool = False,
        age_restricted: bool = False,
    ) -> bool:
        """Relay an X post to Matrix when Discord's own preview lacks content."""
        content: dict = {
            "msgtype": "m.text",
            "body": twitter.format_matrix_post(post, age_restricted=age_restricted),
        }
        if reply_event_id:
            content["m.relates_to"] = {"m.in_reply_to": {"event_id": reply_event_id}}
        try:
            await self.matrix.send_message(room_id, self.bot_mxid, content)
        except (MatrixError, aiohttp.ClientError) as exc:
            log.warning(
                "cannot send expanded tweet %s to Matrix %s: %s",
                post.link.status,
                room_id,
                exc,
            )
            return False
        log.info("expanded unpreviewable tweet %s for Matrix %s", post.link.status, room_id)
        for attachment in twitter.attachments(post):
            downloaded = await twitter.download(self.matrix.session, attachment)
            if downloaded is None:
                continue
            data, content_type = downloaded
            if attachment.kind == "image":
                msgtype = "m.image"
                mimetype = content_type
                suffix = {
                    "image/jpeg": ".jpg",
                    "image/png": ".png",
                    "image/webp": ".webp",
                    "image/gif": ".gif",
                }.get(content_type, ".jpg")
                filename = f"tweet{suffix}"
            else:
                msgtype = "m.video"
                mimetype = "video/mp4"
                filename = "tweet.mp4"
            if spoiler:
                filename = f"SPOILER_{filename}"
            try:
                mxc = await self.matrix.upload(data, mimetype, filename, self.bot_mxid)
                media_content: dict = {
                    "msgtype": msgtype,
                    "body": filename,
                    "filename": filename,
                    "url": mxc,
                    "info": {"mimetype": mimetype, "size": len(data)},
                }
                if spoiler:
                    media_content["m.spoiler"] = True
                    media_content["page.codeberg.everypizza.msc4193.spoiler"] = True
                if reply_event_id:
                    media_content["m.relates_to"] = {
                        "m.in_reply_to": {"event_id": reply_event_id}
                    }
                await self.matrix.send_message(room_id, self.bot_mxid, media_content)
            except (MatrixError, aiohttp.ClientError) as exc:
                log.warning(
                    "cannot upload expanded tweet %s %s to Matrix %s: %s",
                    post.link.status,
                    attachment.kind,
                    room_id,
                    exc,
                )
        return True

    def _next_reply_seq(self, reply_id: str | None) -> int | None:
        """Allocate the next passive-reply msg_seq (1..5) shared across preview workers."""
        if not reply_id:
            return 1
        seq = self._reply_seq.get(reply_id, 0) + 1
        if seq > 5:
            return None
        if len(self._reply_seq) >= 512 and reply_id not in self._reply_seq:
            oldest = next(iter(self._reply_seq))
            self._reply_seq.pop(oldest, None)
        self._reply_seq[reply_id] = seq
        return seq

    def _record_passive_msg_id(self, group: str, msg_id: str) -> None:
        """Remember an inbound QQ msg_id for up to 270s so outbound relays can send passive replies."""
        if not group or not msg_id:
            return
        now = time.monotonic()
        cutoff = now - 270.0
        pool = [
            (mid, ts)
            for mid, ts in self._passive_pool.get(group, ())
            if ts > cutoff and mid != msg_id and self._reply_seq.get(mid, 0) < 5
        ]
        pool.append((msg_id, now))
        self._passive_pool[group] = pool[-32:]

    def _retire_passive_msg_id(self, group: str, msg_id: str) -> None:
        """Remove a rejected/expired msg_id from a group's passive pool."""
        pool = self._passive_pool.get(group)
        if pool:
            self._passive_pool[group] = [(mid, ts) for mid, ts in pool if mid != msg_id]
        self._reply_seq[msg_id] = 5

    def _take_passive_slot(
        self, group: str, explicit_id: str | None = None
    ) -> tuple[str | None, int]:
        """Allocate a passive (msg_id, msg_seq) slot from explicit_id or recent inbound QQ messages."""
        if explicit_id:
            seq = self._next_reply_seq(explicit_id)
            if seq is not None:
                return explicit_id, seq
        now = time.monotonic()
        cutoff = now - 270.0
        pool = [
            (mid, ts)
            for mid, ts in self._passive_pool.get(group, ())
            if ts > cutoff and self._reply_seq.get(mid, 0) < 5
        ]
        self._passive_pool[group] = pool
        for mid, _ts in pool:
            seq = self._next_reply_seq(mid)
            if seq is not None:
                return mid, seq
        return None, 1

    async def _send_tweet_post(
        self, post: twitter.Post, group: str, reply_id: str | None = None
    ) -> bool:
        """Send the post; True once its text reached QQ, whatever the media did.

        A QQ-origin post answers the member's message with `msg_id` and a fresh
        `msg_seq`, because the group API rejects proactive pushes and ignores
        `message_reference`.
        """
        text = twitter.format_post(post)
        if self.cfg.translate.enabled:
            tweet_parts = [
                p.strip()
                for p in (post.text, post.quote.text if post.quote else "")
                if p and p.strip()
            ]
            tweet_body = "\n\n".join(tweet_parts)
            if tweet_body and translate.should_translate(tweet_body):
                translated = await translate.request_translation(
                    self.matrix.session,
                    url=self.cfg.translate.url,
                    token=self.cfg.translate.token,
                    text=tweet_body,
                    target_language=self.cfg.translate.target_language,
                    sender=f"{post.name} (@{post.handle})",
                    room="Twitter",
                    timeout=self.cfg.translate.timeout,
                )
                if translated:
                    tl_block = translate.format_translation(
                        translated, self.cfg.translate.label
                    )
                    suffix = f"\n\n{post.link.fixup_url}"
                    if text.endswith(suffix):
                        text = f"{text[:-len(suffix)]}\n\n{tl_block}{suffix}"
                    else:
                        text = f"{text}\n\n{tl_block}"
        delivered = False
        for part in chunk(text):
            seq = self._next_reply_seq(reply_id)
            if seq is None:
                break
            if not await self._wait_limits(group):
                return delivered
            for attempt in range(3):
                try:
                    await self.qq.send_group_text(
                        group,
                        part,
                        msg_id=reply_id,
                        msg_seq=seq,
                    )
                except QQError as exc:
                    if exc.rate_limited and attempt < 2:
                        await asyncio.sleep(3 * (attempt + 1))
                        continue
                    # A retry would repeat the chunks already in the group, so
                    # settle once any text arrived and let the rest go.
                    log.warning("cannot send an expanded tweet to %s: %s", group, exc)
                    return delivered
                break
            else:
                return delivered
            delivered = True
            self._last_sent_event = ""
            self._last_sent_context = None
        if not delivered:
            return False
        log.info("expanded tweet %s for %s", post.link.status, group)
        if post.sensitive:
            return True
        for attachment in twitter.attachments(post):
            if reply_id and self._reply_seq.get(reply_id, 0) >= 5:
                break
            downloaded = await twitter.download(self.matrix.session, attachment)
            if downloaded is None:
                continue
            data, content_type = downloaded
            if attachment.kind == "image":
                msgtype = "m.image"
                mimetype = content_type
                suffix = {
                    "image/jpeg": ".jpg",
                    "image/png": ".png",
                    "image/webp": ".webp",
                    "image/gif": ".gif",
                }.get(content_type, ".jpg")
                filename = f"tweet{suffix}"
            else:
                msgtype = "m.video"
                mimetype = "video/mp4"
                filename = "tweet.mp4"
            try:
                prepared = await prepare(data, msgtype, mimetype, filename)
            except Unfit as exc:
                log.info(
                    "cannot prepare tweet %s %s: %s",
                    attachment.kind,
                    attachment.url,
                    exc,
                )
                continue
            seq = self._next_reply_seq(reply_id)
            if seq is None:
                break
            if not await self._wait_limits(group):
                return True
            for attempt in range(2):
                try:
                    info = await self.qq.upload_group_media(
                        group, prepared.data, prepared.filename, prepared.file_type
                    )
                    await self.qq.send_group_media(
                        group, info, msg_id=reply_id, msg_seq=seq
                    )
                    self._last_sent_event = ""
                    self._last_sent_context = None
                except QQError as exc:
                    if exc.code == QQ_FORMAT_REFUSED and attempt == 0:
                        log.info(
                            "QQ refused the format of tweet %s %s; re-encoding",
                            attachment.kind,
                            attachment.url,
                        )
                        try:
                            prepared = await prepare(
                                data, msgtype, mimetype, filename, force=True
                            )
                        except Unfit as unfit:
                            log.info(
                                "cannot re-encode tweet %s %s: %s",
                                attachment.kind,
                                attachment.url,
                                unfit,
                            )
                            break
                        continue
                    log.warning(
                        "cannot send tweet %s to %s: %s",
                        attachment.kind,
                        group,
                        exc,
                    )
                    break
                break
        return True

    async def _og_loop(self) -> None:
        while True:
            job = await self._og.get()
            delivered = False
            try:
                delivered = await self._expand_og(job)
            except Exception:
                log.exception("failed to generate an OG preview")
            if not delivered:
                self._retry_later(job)
            self._finish(job)

    async def _translate_loop(self) -> None:
        while True:
            job = await self._translate.get()
            try:
                await self._run_translate(job)
            except Exception:
                log.exception("failed to translate event %s", job.get("event_id"))

    async def _run_translate(self, job: dict) -> bool:
        """Translate one Matrix message and queue a QQ-only follow-up quoting it."""
        if not self.cfg.translate.enabled:
            return False
        event_id = str(job.get("event_id") or "")
        edit_ts = job.get("edit_ts")
        if event_id and self._translation_stale(event_id, edit_ts):
            return False
        translated = await translate.request_translation(
            self.matrix.session,
            url=self.cfg.translate.url,
            token=self.cfg.translate.token,
            text=str(job.get("text") or ""),
            target_language=self.cfg.translate.target_language,
            sender=str(job.get("sender_name") or ""),
            room=str(job.get("room_label") or ""),
            timeout=self.cfg.translate.timeout,
        )
        if not translated:
            return False
        if event_id and self._translation_stale(event_id, edit_ts):
            return False
        formatted = translate.format_translation(translated, self.cfg.translate.label)
        parts = chunk(formatted)
        for index, part in enumerate(parts):
            self._queue.put_nowait(
                {
                    "kind": "text",
                    "group": job["group"],
                    "room": job["room"],
                    "event_id": "",
                    "text": part,
                    "reference": None,
                    "reply_to": event_id if index == 0 else None,
                    "translation_of": event_id,
                    "edit_ts": edit_ts,
                    "fallback_unquoted": True,
                }
            )
        return True

    async def _expand_og(self, job: dict) -> bool:
        """Generate one QQ-only OG preview; False asks pending-event retry to keep it."""
        url: str = job["url"]
        group: str = job["group"]
        url_key = og.normalize_url_key(url)
        if self.store.og_recent(group, url_key, 600):
            log.debug("OG preview for %s was sent recently", _redact_url_for_log(url))
            return True
        card = await og.fetch(
            self.matrix.session,
            url,
            skip_twitter=self.cfg.twitter,
            allow_domains=self.cfg.og.allow_domains,
            deny_domains=self.cfg.og.deny_domains,
            dynamic_image_only_domains=self.cfg.og.dynamic_image_only_domains,
        )
        if card is None:
            return True
        final_key = og.normalize_url_key(card.url)
        if final_key != url_key and self.store.og_recent(group, final_key, 600):
            self.store.mark_og(group, url_key)
            return True
        delivered = await self._send_og_card(card, group, job.get("reply_id"))
        if delivered:
            self.store.mark_og(group, url_key)
            if final_key != url_key:
                self.store.mark_og(group, final_key)
        return delivered

    async def _send_og_card(
        self, card: og.Card, group: str, reply_id: str | None = None
    ) -> bool:
        """Send an OG text summary and optional og:image to QQ only."""
        text = og.format_card(card)
        delivered = False
        for part in chunk(text):
            if reply_id is not None:
                passive_id: str | None = reply_id
                seq = self._next_reply_seq(reply_id)
                if seq is None:
                    break
            else:
                passive_id, seq = self._take_passive_slot(group)
            if not await self._wait_limits(group):
                return delivered
            for attempt in range(3):
                try:
                    await self.qq.send_group_text(
                        group,
                        part,
                        msg_id=passive_id,
                        msg_seq=seq,
                    )
                except QQError as exc:
                    if (
                        reply_id is None
                        and passive_id is not None
                        and not _transient(exc)
                        and exc.code != 40034146
                        and attempt < 2
                    ):
                        self._retire_passive_msg_id(group, passive_id)
                        passive_id, seq = self._take_passive_slot(group)
                        continue
                    if exc.rate_limited and attempt < 2:
                        await asyncio.sleep(3 * (attempt + 1))
                        continue
                    log.warning("cannot send an OG preview to %s: %s", group, exc)
                    return delivered
                break
            else:
                return delivered
            delivered = True
            self._last_sent_event = ""
            self._last_sent_context = None
        if not delivered:
            return False
        log.info("sent OG preview for %s to %s", _redact_url_for_log(card.url), group)
        if not card.image or (reply_id and self._reply_seq.get(reply_id, 0) >= 5):
            return True
        downloaded = await og.download_image(self.matrix.session, card.image)
        if downloaded is None:
            return True
        data, content_type = downloaded
        if await asyncio.to_thread(is_blank, data):
            log.info("OG image %s is blank; sending the text only", _redact_url_for_log(card.image))
            return True
        suffix = {
            "image/jpeg": ".jpg",
            "image/png": ".png",
            "image/webp": ".webp",
            "image/gif": ".gif",
        }.get(content_type, ".jpg")
        filename = f"og{suffix}"
        try:
            prepared = await prepare(data, "m.image", content_type, filename)
        except Unfit as exc:
            log.info("cannot prepare OG image %s: %s", _redact_url_for_log(card.image), exc)
            return True
        if reply_id is not None:
            img_msg_id: str | None = reply_id
            seq = self._next_reply_seq(reply_id)
            if seq is None:
                return True
        else:
            img_msg_id, seq = self._take_passive_slot(group)
        if not await self._wait_limits(group):
            return True
        for attempt in range(3):
            try:
                info = await self.qq.upload_group_media(
                    group, prepared.data, prepared.filename, prepared.file_type
                )
                await self.qq.send_group_media(
                    group, info, msg_id=img_msg_id, msg_seq=seq
                )
                self._last_sent_event = ""
                self._last_sent_context = None
            except QQError as exc:
                if (
                    reply_id is None
                    and img_msg_id is not None
                    and not _transient(exc)
                    and exc.code not in (40034146, QQ_FORMAT_REFUSED)
                    and attempt < 2
                ):
                    self._retire_passive_msg_id(group, img_msg_id)
                    img_msg_id, seq = self._take_passive_slot(group)
                    continue
                if exc.code == QQ_FORMAT_REFUSED and attempt == 0:
                    log.info(
                        "QQ refused the format of OG image %s; re-encoding",
                        _redact_url_for_log(card.image),
                    )
                    try:
                        prepared = await prepare(
                            data, "m.image", content_type, filename, force=True
                        )
                    except Unfit as unfit:
                        log.info(
                            "cannot re-encode OG image %s: %s",
                            _redact_url_for_log(card.image),
                            unfit,
                        )
                        break
                    continue
                log.warning("cannot send OG image to %s: %s", group, exc)
                break
            break
        return True

    async def _resolve_faces(self, content: str) -> dict[int, FaceAsset]:
        if "<faceType=" not in content:
            return {}
        assets: dict[int, FaceAsset] = {}
        for face_id in set(extract_face_ids(content)):
            asset = await self._face_asset(face_id)
            if asset:
                assets[face_id] = asset
        return assets

    async def _face_asset(self, face_id: int) -> FaceAsset | None:
        cached = self.store.face_asset(face_id)
        if cached:
            return cached
        for template in FACE_MIRRORS:
            url = template.format(face_id=face_id)
            try:
                async with self.matrix.session.get(
                    url, timeout=aiohttp.ClientTimeout(total=10)
                ) as response:
                    if response.status != 200:
                        continue
                    content_type = response.headers.get("content-type", "")
                    if not content_type.startswith("image/"):
                        continue
                    data = await response.read()
            except Exception as exc:
                log.debug("cannot download QQ face %s: %s", face_id, exc)
                continue
            if len(data) < 100:
                continue
            converted = await asyncio.to_thread(convert_animated_to_gif, data)
            if converted is not None:
                upload_data, width, height = converted
                mimetype = "image/gif"
                filename = f"qq-face-{face_id}.gif"
            else:
                upload_data = data
                width, height = await asyncio.to_thread(image_size, data)
                mimetype = "image/png"
                filename = f"qq-face-{face_id}.png"
            try:
                mxc = await self.matrix.upload(
                    upload_data, mimetype, filename, self.bot_mxid
                )
            except (MatrixError, aiohttp.ClientError, TimeoutError) as exc:
                log.debug("cannot upload QQ face %s: %s", face_id, exc)
                return None
            size = len(upload_data)
            self.store.set_face(
                face_id,
                mxc,
                mimetype=mimetype,
                width=width,
                height=height,
                size=size,
            )
            return FaceAsset(
                mxc=mxc,
                mimetype=mimetype,
                width=width,
                height=height,
                size=size,
            )
        return None

    async def _fetch_member_avatar(
        self, mxid: str, member_id: str, avatar_url: str
    ) -> tuple[str, str, str, bool] | None:
        """Return `(avatar_key, mxc, sha256, fresh)` for a trusted QQ avatar URL, or None."""
        if not is_trusted_qq_avatar_url(avatar_url):
            return None
        avatar_key = normalize_media_url_key(avatar_url)
        cached = self.store.member_avatar(member_id)
        now = time.time()
        if cached and cached[0] == avatar_key and (now - cached[2]) < AVATAR_TTL:
            return avatar_key, cached[1], cached[3], False
        backoff_key = (member_id, avatar_key)
        if self._avatar_backoff.get(backoff_key, 0.0) > time.monotonic():
            return None
        current_url = avatar_url
        data = b""
        content_type = ""
        for _hop in range(3):
            if not is_trusted_qq_avatar_url(current_url):
                self._avatar_backoff[backoff_key] = time.monotonic() + AVATAR_RETRY_BACKOFF
                return None
            try:
                async with self.matrix.session.get(
                    current_url,
                    allow_redirects=False,
                    timeout=aiohttp.ClientTimeout(total=10),
                ) as response:
                    if response.status in (301, 302, 303, 307, 308):
                        location = response.headers.get("location") or ""
                        resolved = urljoin(current_url, location) if location else ""
                        if not resolved or not is_trusted_qq_avatar_url(resolved):
                            self._avatar_backoff[backoff_key] = time.monotonic() + AVATAR_RETRY_BACKOFF
                            return None
                        current_url = resolved
                        continue
                    if response.status >= 400:
                        self._avatar_backoff[backoff_key] = time.monotonic() + AVATAR_RETRY_BACKOFF
                        return None
                    content_type = (
                        (response.headers.get("content-type") or "")
                        .split(";", 1)[0]
                        .strip()
                        .lower()
                    )
                    if not content_type.startswith("image/"):
                        self._avatar_backoff[backoff_key] = time.monotonic() + AVATAR_RETRY_BACKOFF
                        return None
                    if hasattr(response, "content"):
                        data = await _read_capped(response, MAX_AVATAR_DOWNLOAD)
                    else:
                        data = await response.read()
                    break
            except Exception as exc:
                log.debug("cannot download QQ avatar for %s: %s", member_id, exc)
                self._avatar_backoff[backoff_key] = time.monotonic() + AVATAR_RETRY_BACKOFF
                return None
        else:
            self._avatar_backoff[backoff_key] = time.monotonic() + AVATAR_RETRY_BACKOFF
            return None
        if not data or len(data) > MAX_AVATAR_DOWNLOAD:
            self._avatar_backoff[backoff_key] = time.monotonic() + AVATAR_RETRY_BACKOFF
            return None
        digest = hashlib.sha256(data).hexdigest()
        if cached:
            cached_mxc, cached_sha = cached[1], cached[3]
            if not cached_sha:
                try:
                    existing = await asyncio.wait_for(
                        self.matrix.download(cached_mxc, MAX_AVATAR_DOWNLOAD),
                        timeout=10,
                    )
                    cached_sha = hashlib.sha256(existing).hexdigest()
                except Exception as exc:
                    log.debug(
                        "cannot inspect cached avatar %s for %s: %s",
                        cached_mxc,
                        member_id,
                        exc,
                    )
            if cached_sha == digest:
                self.store.set_member_avatar(member_id, avatar_key, cached_mxc, digest)
                self._avatar_backoff.pop(backoff_key, None)
                return avatar_key, cached_mxc, digest, False
        ext = {
            "image/png": ".png",
            "image/webp": ".webp",
            "image/gif": ".gif",
        }.get(content_type, ".jpg")
        try:
            mxc = await self.matrix.upload(data, content_type, f"avatar{ext}", mxid)
        except Exception as exc:
            log.debug("cannot upload QQ avatar for %s: %s", mxid, exc)
            self._avatar_backoff[backoff_key] = time.monotonic() + AVATAR_RETRY_BACKOFF
            return None
        self._avatar_backoff.pop(backoff_key, None)
        return avatar_key, mxc, digest, True

    @staticmethod
    def _is_corrupt_membership_403(exc: MatrixError) -> bool:
        return exc.status == 403 and "membership" in str(exc).lower()

    async def _prepare_ghost(
        self,
        localpart: str,
        member_id: str,
        name: str,
        *,
        avatar_url: str | None = None,
        force_avatar: bool = False,
    ) -> str:
        mxid = f"@{localpart}:{self.domain}"
        known = self._ghosts.get(mxid)
        if known is None:
            try:
                await self.matrix.register_user(localpart, name)
            except Exception as exc:
                log.debug("cannot register %s: %s", mxid, exc)
            try:
                await self.matrix.set_displayname(mxid, name)
            except Exception as exc:
                log.debug("cannot set display name for %s: %s", mxid, exc)
            self._ghosts[mxid] = name
        elif known != name:
            try:
                await self.matrix.set_displayname(mxid, name)
            except Exception:
                pass
            self._ghosts[mxid] = name
        fetched = (
            await self._fetch_member_avatar(mxid, str(member_id), avatar_url)
            if avatar_url
            else None
        )
        applied = False
        if fetched:
            avatar_key, mxc, digest, fresh = fetched
            if not fresh:
                if force_avatar and self._avatars.get(mxid) != mxc:
                    try:
                        await self.matrix.set_avatar(mxid, mxc)
                        self._avatars[mxid] = mxc
                    except Exception as exc:
                        log.debug("cannot set avatar for %s: %s", mxid, exc)
                else:
                    self._avatars[mxid] = mxc
                applied = True
            elif self._avatars.get(mxid) == mxc:
                self.store.set_member_avatar(str(member_id), avatar_key, mxc, digest)
                applied = True
            else:
                try:
                    await self.matrix.set_avatar(mxid, mxc)
                    self._avatars[mxid] = mxc
                    self.store.set_member_avatar(str(member_id), avatar_key, mxc, digest)
                    applied = True
                except Exception as exc:
                    log.debug("cannot set avatar for %s: %s", mxid, exc)
                    self._avatar_backoff[(str(member_id), avatar_key)] = (
                        time.monotonic() + AVATAR_RETRY_BACKOFF
                    )
        if not applied:
            cached = self.store.member_avatar(str(member_id))
            if cached:
                if force_avatar and self._avatars.get(mxid) != cached[1]:
                    try:
                        await self.matrix.set_avatar(mxid, cached[1])
                        self._avatars[mxid] = cached[1]
                    except Exception as exc:
                        log.debug("cannot set cached avatar for %s: %s", mxid, exc)
                else:
                    self._avatars[mxid] = cached[1]
            elif self._avatar and mxid not in self._avatars:
                try:
                    await self.matrix.set_avatar(mxid, self._avatar)
                    self._avatars[mxid] = self._avatar
                except Exception as exc:
                    log.debug("cannot set avatar for %s: %s", mxid, exc)
        return mxid

    async def _ghost(
        self,
        group: str,
        room_id: str,
        member_id: str,
        name: str,
        *,
        avatar_url: str | None = None,
    ) -> str:
        base_localpart = f"qq_{str(member_id).lower()}"
        base_mxid = f"@{base_localpart}:{self.domain}"
        override = self._ghost_overrides.get((base_mxid, room_id))
        if override is not None:
            override_localpart = override[1:].split(":", 1)[0]
            await self._prepare_ghost(
                override_localpart,
                member_id,
                name,
                avatar_url=avatar_url,
                force_avatar=True,
            )
            return override
        mxid = await self._prepare_ghost(
            base_localpart, member_id, name, avatar_url=avatar_url
        )
        key = (mxid, room_id)
        if key not in self._joined:
            try:
                await self.matrix.join(room_id, mxid)
                self._joined.add(key)
            except MatrixError as exc:
                if self._is_corrupt_membership_403(exc):
                    for suffix in range(2, 5):
                        alt_localpart = f"{base_localpart}_{suffix}"
                        alt_mxid = await self._prepare_ghost(
                            alt_localpart,
                            member_id,
                            name,
                            avatar_url=avatar_url,
                            force_avatar=True,
                        )
                        try:
                            await self.matrix.join(room_id, alt_mxid)
                        except MatrixError as alt_exc:
                            if self._is_corrupt_membership_403(alt_exc):
                                continue
                            break
                        except (aiohttp.ClientError, TimeoutError) as alt_exc:
                            log.warning(
                                "cannot join alternate ghost %s to %s: %s",
                                alt_mxid,
                                room_id,
                                alt_exc,
                            )
                            break
                        self._joined.add((alt_mxid, room_id))
                        self._ghost_overrides[(base_mxid, room_id)] = alt_mxid
                        log.warning(
                            "cannot join %s to %s due to corrupted membership state; using alternate ghost %s: %s",
                            mxid,
                            room_id,
                            alt_mxid,
                            exc,
                        )
                        return alt_mxid
                if exc.status == 403:
                    log.warning(
                        "cannot join %s to %s (falling back to %s): %s",
                        mxid,
                        room_id,
                        self.bot_mxid,
                        exc,
                    )
                    return self.bot_mxid
                log.warning("cannot join %s to %s: %s", mxid, room_id, exc)
        return mxid

    async def _send_attachment(
        self,
        room_id: str,
        ghost: str,
        attachment: dict,
        *,
        reply_to: str | None = None,
        mentions: list[str] | None = None,
        timeout: float | None = None,
        extra: dict | None = None,
    ) -> str | None:
        raw_content_type = str(attachment.get("content_type") or "")
        is_voice = raw_content_type == "voice" or raw_content_type.startswith("audio/")
        raw_url = str(attachment.get("url") or "").strip()
        wav_url = str(attachment.get("voice_wav_url") or "").strip()
        if raw_url.startswith("//"):
            raw_url = "https:" + raw_url
        if wav_url.startswith("//"):
            wav_url = "https:" + wav_url

        candidates: list[tuple[str, str, bool]] = []
        if is_voice and wav_url:
            candidates.append((wav_url, "audio/wav", True))
        if raw_url and raw_url != wav_url:
            fallback_ct = (
                "audio/silk" if raw_content_type == "voice" else (raw_content_type or "application/octet-stream")
            )
            candidates.append((raw_url, fallback_ct, False))
        elif wav_url and not candidates:
            candidates.append((wav_url, "audio/wav" if raw_content_type in ("", "voice") else raw_content_type, True))
        if not candidates:
            return None
        declared_size = _attachment_size_bytes(attachment)
        if declared_size is not None and declared_size > MAX_MEDIA_DOWNLOAD:
            raise MediaTooLarge(MAX_MEDIA_DOWNLOAD)

        trusted_only = bool(attachment.get("trusted_qq_media"))
        spool = None
        size = 0
        head = b""
        resp_content_type = ""
        content_type = ""
        used_voice_wav = False
        last_exc: Exception | None = None
        try:
            for cand_url, cand_ct, cand_is_wav in candidates:
                current_url = cand_url
                cand_spool = None
                try:
                    for _hop in range(3):
                        if trusted_only and not is_trusted_qq_media_url(current_url):
                            raise RuntimeError("refusing untrusted forwarded attachment URL")
                        get_kwargs: dict = {}
                        if trusted_only:
                            get_kwargs["allow_redirects"] = False
                        if timeout is not None:
                            get_kwargs["timeout"] = aiohttp.ClientTimeout(total=timeout)
                        async with self.matrix.session.get(current_url, **get_kwargs) as response:
                            if trusted_only and response.status in (301, 302, 303, 307, 308):
                                location = response.headers.get("location") or ""
                                resolved = urljoin(current_url, location) if location else ""
                                if not resolved or not is_trusted_qq_media_url(resolved):
                                    raise RuntimeError("refusing redirect to untrusted attachment URL")
                                current_url = resolved
                                continue
                            if response.status >= 400:
                                raise RuntimeError(f"attachment download failed: HTTP {response.status}")
                            resp_content_type = (
                                (response.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
                            )
                            cand_spool, size, head = await _read_capped_spooled(
                                response,
                                MAX_MEDIA_DOWNLOAD,
                                spool_threshold=MEDIA_SPOOL_THRESHOLD,
                            )
                            break
                    else:
                        raise RuntimeError("too many redirects while downloading attachment")
                    if size == 0:
                        raise RuntimeError("attachment download returned empty body")
                    if size > MAX_MEDIA_DOWNLOAD:
                        raise MediaTooLarge(MAX_MEDIA_DOWNLOAD)
                    spool = cand_spool
                    cand_spool = None
                    content_type = cand_ct
                    used_voice_wav = cand_is_wav
                    last_exc = None
                    break
                except Exception as exc:
                    last_exc = exc
                    if len(candidates) > 1 and cand_is_wav:
                        log.info("voice_wav_url download failed (%s); falling back to raw audio URL", exc)
                        continue
                    raise
                finally:
                    if cand_spool is not None:
                        cand_spool.close()
            if last_exc is not None:
                raise last_exc
            if spool is None:
                raise RuntimeError("attachment download returned empty body")
            if (
                trusted_only
                and content_type.startswith(("image/", "video/", "audio/"))
                and resp_content_type
                and resp_content_type.startswith(("text/", "application/json", "application/xml"))
            ):
                raise RuntimeError(f"unexpected response content-type {resp_content_type} for {content_type}")
            if resp_content_type and (
                resp_content_type.startswith(("image/", "video/", "audio/"))
                or content_type == "application/octet-stream"
            ):
                content_type = resp_content_type
            filename = str(attachment.get("filename") or ("voice.wav" if used_voice_wav else "file"))
            converted_dims: tuple[int, int] | None = None
            upload_bytes: bytes | None = None
            if used_voice_wav:
                lower = filename.lower()
                if lower.endswith((".silk", ".slk", ".amr")):
                    filename = filename.rsplit(".", 1)[0] + ".wav"
                elif not lower.endswith(".wav"):
                    filename = f"{filename}.wav"
            else:
                content_type, filename = _sniff_attachment_image(head, content_type, filename)
                if (
                    content_type in ("image/png", "image/webp", "image/apng")
                    and size <= MAX_ANIMATED_CONVERT_BYTES
                ):
                    raw_bytes = await asyncio.to_thread(spool.read)
                    converted = await asyncio.to_thread(convert_animated_to_gif, raw_bytes)
                    if converted is not None:
                        upload_bytes, converted_w, converted_h = converted
                        size = len(upload_bytes)
                        content_type = "image/gif"
                        filename = _ensure_image_extension(filename, content_type)
                        if converted_w > 0 and converted_h > 0:
                            converted_dims = (converted_w, converted_h)
                    else:
                        upload_bytes = raw_bytes
            as_file = False
            spoken = used_voice_wav or raw_content_type == "voice" or bool(wav_url)
            if spoken and content_type.startswith("audio/") and content_type not in VOICE_TYPES:
                # The other bridges refuse such a voice; as a file they carry anything.
                raw_bytes = await asyncio.to_thread(spool.read)
                sound = await to_opus(raw_bytes)
                upload_bytes = sound or raw_bytes
                as_file = sound is None
                if sound is not None:
                    size, content_type = len(sound), "audio/ogg"
                    filename = f"{PurePath(filename).stem or 'voice'}.ogg"
            if upload_bytes is None and size <= MEDIA_SPOOL_THRESHOLD:
                upload_bytes = spool.read()
            if upload_bytes is not None:
                mxc = await self.matrix.upload(upload_bytes, content_type, filename, ghost)
            else:
                mxc = await self.matrix.upload(
                    spool, content_type, filename, ghost, content_length=size
                )
        finally:
            if spool is not None:
                spool.close()
        if as_file:
            msgtype = "m.file"
        elif content_type.startswith("image/"):
            msgtype = "m.image"
        elif content_type.startswith("video/"):
            msgtype = "m.video"
        elif content_type.startswith("audio/"):
            msgtype = "m.audio"
        else:
            msgtype = "m.file"
        info: dict = {"mimetype": content_type, "size": size}
        if converted_dims is not None:
            info["w"], info["h"] = converted_dims
        else:
            if attachment.get("width"):
                info["w"] = int(attachment["width"])
            if attachment.get("height"):
                info["h"] = int(attachment["height"])
        asr_text = (
            str(attachment.get("asr_refer_text") or "").strip()
            if msgtype == "m.audio" or as_file
            else ""
        )
        payload: dict = {
            "msgtype": msgtype,
            "body": asr_text or filename,
            "url": mxc,
            "info": info,
            **(extra or {}),
        }
        if asr_text and asr_text != filename:
            payload["filename"] = filename
        if extra:
            payload["body"] = forwarded.calls_nobody(str(payload["body"]))
        if reply_to:
            payload["m.relates_to"] = {"m.in_reply_to": {"event_id": reply_to}}
        if mentions:
            payload["m.mentions"] = {"user_ids": list(mentions)}
        if msgtype == "m.audio" and spoken:
            payload["org.matrix.msc3245.voice"] = {}
        return await self.matrix.send_message(room_id, ghost, payload)

    @staticmethod
    def _scene_index(data: dict, key: str) -> str | None:
        """One `key=REFIDX_…` entry of `message_scene.ext`: `msg_idx` names the message itself,
        `ref_msg_idx` the message it quotes. Field meanings and parsing follow Tencent's
        openclaw-qqbot `src/types.ts` and its SDK @tencent-connect/qqbot-nodejs 1.0.6,
        `parseRefIndices` in `src/protocol/utils/text-parsing.ts`."""
        for item in (data.get("message_scene") or {}).get("ext") or []:
            if isinstance(item, str) and item.startswith(key + "="):
                return item[len(key) + 1 :].strip() or None
        return None

    @classmethod
    def _quoted_indexes(cls, data: dict) -> list[str]:
        """The indexes a QQ reply may quote, best first: any `msg_idx`/`ref_msg_idx` on
        `msg_elements` for quote messages (type 103), then `message_scene.ext` `ref_msg_idx`,
        then any `msg_idx`/`ref_msg_idx` inside `parallel_message`."""
        found: list[str] = []

        def _add(raw: object) -> None:
            if isinstance(raw, str):
                cleaned = raw.strip()
                if cleaned and cleaned not in found:
                    found.append(cleaned)

        elements = data.get("msg_elements") or []
        if data.get("message_type") == 103 and isinstance(elements, list):
            for elem in elements:
                if isinstance(elem, dict):
                    _add(elem.get("msg_idx"))
                    _add(elem.get("ref_msg_idx"))
        _add(cls._scene_index(data, "ref_msg_idx"))
        parallel = data.get("parallel_message")
        if isinstance(parallel, dict):
            _add(parallel.get("ref_msg_idx"))
            _add(parallel.get("msg_idx"))
            nodes = parallel.get("msg_nodes")
            if isinstance(nodes, list):
                for node in nodes:
                    if isinstance(node, dict):
                        _add(node.get("ref_msg_idx"))
                        _add(node.get("msg_idx"))
                        if isinstance(node.get("message_scene"), dict):
                            _add(cls._scene_index(node, "ref_msg_idx"))
                            _add(cls._scene_index(node, "msg_idx"))
        elif isinstance(parallel, list):
            for item in parallel:
                if isinstance(item, dict):
                    _add(item.get("ref_msg_idx"))
                    _add(item.get("msg_idx"))
        return found

    @staticmethod
    def _clean_qq_quote_content(raw: str) -> str:
        """Extract clean quoted text from QQ's raw msg_elements content dump, stripping metadata and internal URLs."""
        text = raw.strip()
        if not text:
            return ""
        is_dump = bool(
            re.search(
                r"(?:^|\n)\s*(?:===\s*消息\s*\d+\s*===|\[(?:消息内容|消息类型|关联消息|附件\d+)\])",
                text,
            )
        )
        if is_dump:
            contents = [
                " ".join(m.group(1).split())
                for m in re.finditer(
                    r"(?:^|\n)\s*\[消息内容\]\s*(.*?)(?=(?:\n\s*(?:\[(?:消息类型|关联消息|附件\d+|发送者|时间)\]|===|---))|\Z)",
                    text,
                    flags=re.DOTALL,
                )
                if m.group(1).strip()
            ]
            att_labels: list[str] = []
            for m in re.finditer(r"(?:^|\n)\s*\[附件\d+\]\s*类型:([^\s\]]+)", text):
                kind = m.group(1).strip()
                label = {
                    "图片": "[图片]",
                    "视频": "[视频]",
                    "语音": "[语音]",
                }.get(kind, "[文件]")
                if label not in att_labels:
                    att_labels.append(label)
            parts: list[str] = []
            if contents:
                parts.append(contents[0])
            if att_labels:
                parts.append(" ".join(att_labels))
            text = " ".join(parts).strip()
        text = re.sub(r"URL:https?://multimedia\.nt\.qq\.com\.cn\S*", "", text)
        snippet = " ".join(text.split())
        if not snippet:
            return ""
        return snippet[:200] + ("…" if len(snippet) > 200 else "")

    @classmethod
    def _unresolved_qq_quote_text(cls, data: dict) -> str:
        """Best-effort single-line quote preview when a QQ type-103 reply target is not in store."""
        elements = data.get("msg_elements")
        if not isinstance(elements, list):
            return ""
        fallback_att = ""
        for elem in elements:
            if not isinstance(elem, dict):
                continue
            raw = str(elem.get("content") or "").strip()
            if raw:
                cleaned = cls._clean_qq_quote_content(raw)
                if cleaned:
                    return cleaned
            if not fallback_att:
                atts = elem.get("attachments")
                if isinstance(atts, list) and atts:
                    first_att = atts[0] if isinstance(atts[0], dict) else {}
                    ctype = str(first_att.get("content_type") or "").lower()
                    if ctype.startswith("image/"):
                        fallback_att = "[图片]"
                    elif ctype.startswith("video/"):
                        fallback_att = "[视频]"
                    elif ctype.startswith("audio/"):
                        fallback_att = "[语音]"
                    else:
                        fallback_att = "[文件]"
        return fallback_att

    @staticmethod
    def _quoted_element_attachments(data: dict) -> list[dict]:
        """Return attachment dicts carried inside `msg_elements` for a QQ quote (type 103)."""
        if data.get("message_type") != 103:
            return []
        elements = data.get("msg_elements")
        if not isinstance(elements, list):
            return []
        found: list[dict] = []
        for elem in elements:
            if not isinstance(elem, dict):
                continue
            atts = elem.get("attachments")
            if isinstance(atts, list):
                for att in atts:
                    if isinstance(att, dict):
                        found.append(att)
        return found

    async def _command(
        self, group: str, content: str, msg_id: str | None = None
    ) -> None:
        parts = content.split()
        command = parts[1] if len(parts) > 1 else ""
        if command == "id":
            self._reply(group, f"group_openid: {group}", msg_id)
        elif command == "status":
            self._reply(group, "qq-bridge is running", msg_id)

    def _reply(self, group: str, text: str, msg_id: str | None = None) -> None:
        self._queue.put_nowait(
            {
                "kind": "text",
                "group": group,
                "room": "",
                "event_id": f"command-{uuid.uuid4().hex}",
                "text": text,
                "reference": None,
                "msg_id": msg_id,
            }
        )

    # -- testing ----------------------------------------------------------

    async def inject_qq_message(
        self, group: str, member_id: str, name: str, text: str
    ) -> None:
        await self._on_group_message(
            {
                "id": f"sim-{uuid.uuid4().hex}",
                "group_openid": group,
                "author": {
                    "member_openid": member_id,
                    "username": name,
                    "bot": False,
                },
                "content": text,
                "mentions": [],
            }
        )
