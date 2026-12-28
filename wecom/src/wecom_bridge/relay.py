"""Relay logic between Matrix rooms and WeCom (AI Bot WebSocket or Webhook)."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time

import aiohttp

from .config import Config
from .fit import (
    TOO_LARGE,
    UNREADABLE,
    WECOM_MEDIA_MSGTYPES,
    Prepared,
    Unfit,
    prepare,
    sniff_mime,
    sweep_temp,
)
from .formatting import (
    chunk_utf8,
    extract_channel_route,
    format_reaction_key,
    ghost_localpart,
    render_matrix_with_quote,
    sanitize_filename,
    sanitize_wecom_markdown,
    strip_bot_mention,
    strip_reply_fallback,
)
from .matrix import MatrixClient, MatrixError, MediaTooLarge
from .ratelimit import RateLimiter
from .sources import is_network_bot, source_tag
from .store import Store
from .wecom import WeComAIBotClient, WeComError, WeComWebhookClient

log = logging.getLogger(__name__)

MAX_MEDIA_DOWNLOAD = 40 * 1024 * 1024
MAX_MATRIX_MEDIA = 64 * 1024 * 1024
MATRIX_TEXT_LIMIT = 2000
MEDIA_WAIT = 20.0
PENDING_MAX_AGE = 24 * 3600
PENDING_ATTEMPTS = 8
PENDING_RETRY = 15 * 60
INBOUND_RETRY = 60
INBOUND_MAX_AGE = 3600
INBOUND_ATTEMPTS = 5


# WeCom cannot change a message in place, so an edit is a new message there. One of our own bots
# marks an edit with this key when it is not worth that.
QUIET_EDIT_KEY = "org.glyphatlas.quiet_edit"


def is_edit(content: dict) -> bool:
    if "m.new_content" in content:
        return True
    return (content.get("m.relates_to") or {}).get("rel_type") == "m.replace"


def _media_caption(content: dict) -> str:
    filename = str(content.get("filename") or "").strip()
    if not filename:
        return ""
    body = strip_reply_fallback(str(content.get("body") or "")).strip()
    if not body or body == filename:
        return ""
    return body


# On a bot's welcome to somebody new: {"zh": its Chinese text}, empty on a part whose Chinese stands in another.
WELCOME_CONTENT_KEY = "io.github.mkpoli.fish_bot.welcome"

_EMOJI_ONLY_RE = re.compile(
    "(?:[\U0001f300-\U0001faff\u2600-\u27bf\u2b00-\u2bff\U0001f1e6-\U0001f1ff][\ufe0f\u200d\U0001f3fb-\U0001f3ff]*|[0-9#*]\ufe0f?\u20e3)+")


def _sticker_emoji(body: object) -> str:
    """The emoji a sticker stands for, when its name is one. A name in words describes the picture and is not shown."""
    name = "".join(str(body or "").split())
    return name if len(name) <= 16 and _EMOJI_ONLY_RE.fullmatch(name) else ""


def _utf16_chunks(text: str, limit: int = MATRIX_TEXT_LIMIT) -> list[str]:
    parts: list[str] = []
    remaining = text
    while sum(2 if ord(c) > 0xFFFF else 1 for c in remaining) > limit:
        units = 0
        cut = 0
        for index, char in enumerate(remaining):
            units += 2 if ord(char) > 0xFFFF else 1
            if units > limit:
                break
            cut = index + 1
        break_at = remaining.rfind("\n", 0, cut)
        if break_at < cut // 2:
            break_at = remaining.rfind(" ", 0, cut)
        if break_at < cut // 2:
            break_at = cut
        parts.append(remaining[:break_at].rstrip())
        remaining = remaining[break_at:].lstrip("\n")
    if remaining:
        parts.append(remaining)
    return parts


class Relay:
    def __init__(
        self,
        cfg: Config,
        store: Store,
        matrix: MatrixClient,
        wecom: WeComAIBotClient | WeComWebhookClient,
    ) -> None:
        self.cfg = cfg
        self.store = store
        self.matrix = matrix
        self.wecom = wecom
        self.domain = cfg.matrix.domain
        self.bot_mxid = cfg.matrix.bot_mxid
        self.incoming: asyncio.Queue[tuple[int | None, dict]] = asyncio.Queue()
        self._current: int | None = None
        self._outstanding: dict[int, int] = {}
        self._keep: set[int] = set()
        self._failed_events: set[str] = set()
        self._claimed: set[int] = set()
        self._rooms: dict[str, str] = {}
        self._joined_rooms: set[str] = set()
        self._labels: dict[str, str] = {}
        self._room_chat_ids: dict[str, str] = {}
        self._dedicated_rooms: set[str] = set()
        self._dedicated_chat_aliases: dict[str, str] = {
            room.chat_id: room.alias for room in cfg.rooms if room.chat_id
        }
        self._room_choices: tuple[tuple[str, str], ...] = tuple(
            (room.alias, room.label) for room in cfg.rooms
        )
        self._shared_room_choices: tuple[tuple[str, str], ...] = tuple(
            (room.alias, room.label) for room in cfg.rooms if not room.chat_id
        )
        self._incoming_room: str | None = None
        self._tagged = len(cfg.rooms) > 1
        self._ghosts: dict[str, str] = {}
        self._joined: set[tuple[str, str]] = set()
        self._names: dict[tuple[str, str], tuple[str, float]] = {}
        self._queue: asyncio.Queue[dict] = asyncio.Queue()
        self._images: asyncio.Queue[dict] = asyncio.Queue()
        self._videos: asyncio.Queue[dict] = asyncio.Queue()
        self._limiters: dict[str, RateLimiter] = {}
        self._inbound_busy: set[str] = set()
        self._bg_tasks: set[asyncio.Task] = set()
        self._tasks: list[asyncio.Task] = []

    @property
    def _text_byte_limit(self) -> int:
        if self.cfg.wecom.mode == "webhook" and self.cfg.wecom.msgtype == "text":
            return 2000
        return 4000

    async def start(self) -> None:
        await asyncio.to_thread(sweep_temp)
        await self._ensure_bot()
        for room in self.cfg.rooms:
            try:
                await self._resolve_room(room)
            except Exception as exc:
                log.warning("cannot set up %s yet: %s", room.alias, exc)
        self._tasks = [
            asyncio.create_task(self._consume_matrix()),
            asyncio.create_task(self._send_loop()),
            asyncio.create_task(self._prepare_loop(self._images)),
            asyncio.create_task(self._prepare_loop(self._videos)),
            asyncio.create_task(self._retry_rooms()),
            asyncio.create_task(self._retry_inbound_loop()),
        ]

    def resume_pending(self) -> None:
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
                "gave up on %d Matrix events that never reached WeCom",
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
                log.exception("cannot read pending events")

    async def stop(self) -> None:
        all_tasks = [*self._tasks, *self._bg_tasks]
        for task in all_tasks:
            task.cancel()
        for task in all_tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._bg_tasks.clear()

    async def _ensure_bot(self) -> None:
        try:
            await self.matrix.register_user(self.cfg.matrix.bot_localpart, "WeCom")
        except Exception as exc:
            log.debug("bot user already present or not creatable: %s", exc)

    async def _resolve_room(self, room) -> None:
        room_id = self._rooms.get(room.alias)
        if not room_id:
            room_id = await self.matrix.resolve_alias(room.alias)
            self._rooms[room.alias] = room_id
            self._labels[room_id] = room.label
            self._room_chat_ids[room_id] = self.cfg.room_chat_id(room)
            if room.chat_id:
                self._dedicated_rooms.add(room_id)
            if room.alias == self.cfg.wecom.incoming:
                self._incoming_room = room_id
        if room.alias not in self._joined_rooms:
            try:
                await self.matrix.join(room_id, self.bot_mxid)
                self._joined_rooms.add(room.alias)
            except (MatrixError, aiohttp.ClientError, asyncio.TimeoutError) as exc:
                log.warning("cannot join %s as %s yet: %s", room.alias, self.bot_mxid, exc)
                return
        if await self.matrix.is_encrypted(room_id):
            log.warning("%s is encrypted; WeCom bridge cannot read encrypted events", room.alias)
        log.info("mirroring %s (%s) as [%s]", room.alias, room_id, room.label)

    async def _retry_rooms(self) -> None:
        while True:
            await asyncio.sleep(60)
            for room in self.cfg.rooms:
                if room.alias in self._joined_rooms:
                    continue
                try:
                    await self._resolve_room(room)
                except Exception:
                    pass

    # -- Matrix -> WeCom --------------------------------------------------

    async def _consume_matrix(self) -> None:
        while True:
            seq, event = await self.incoming.get()
            if seq is not None:
                self._claimed.discard(seq)
                if seq in self._outstanding:
                    continue
            self._current = seq
            if seq is not None:
                self._outstanding[seq] = 0
            try:
                await self.handle_matrix_event(event)
            except asyncio.CancelledError:
                self._retry_later()
                raise
            except (MatrixError, aiohttp.ClientError, asyncio.TimeoutError) as exc:
                log.warning("transient error handling Matrix event; keeping for retry: %s", exc)
                self._retry_later()
            except Exception:
                log.exception("failed to relay a Matrix event")
                self._retry_later()
            finally:
                self._current = None
                if seq is not None and not self._outstanding.get(seq):
                    self._outstanding.pop(seq, None)
                    self._settle(seq)

    def _put(self, job: dict) -> None:
        if self._current is not None and "pending" not in job:
            job["pending"] = self._current
        seq = job.get("pending")
        if seq is not None:
            self._outstanding[seq] = self._outstanding.get(seq, 0) + 1
        self._queue.put_nowait(job)

    def _finish(self, job: dict) -> None:
        event_id = job.get("event_id")
        seq = job.get("pending")
        if seq is None:
            if event_id and job.get("final_part", True):
                self._failed_events.discard(event_id)
            return
        left = self._outstanding.get(seq, 1) - 1
        if left > 0:
            self._outstanding[seq] = left
            return
        self._outstanding.pop(seq, None)
        if event_id:
            self._failed_events.discard(event_id)
        self._settle(seq)

    def _retry_later(self, job: dict | None = None) -> None:
        seq = job.get("pending") if job is not None else self._current
        if seq is not None:
            self._keep.add(seq)
        if job is not None:
            event_id = job.get("event_id")
            if event_id:
                self._failed_events.add(event_id)

    def _settle(self, seq: int) -> None:
        if seq in self._keep:
            self._keep.discard(seq)
            return
        try:
            self.store.finish_pending(seq)
        except Exception:
            log.exception("cannot clear pending event %s", seq)

    def _ignored(self, sender: str) -> bool:
        if sender == self.bot_mxid or sender.startswith("@wecom_"):
            return True
        for pattern in self.cfg.ignore_senders:
            if re.fullmatch(pattern, sender):
                return True
        return False

    async def handle_matrix_event(self, event: dict) -> None:
        room_id = event.get("room_id")
        sender = event.get("sender")
        if not room_id or not sender:
            return
        event_type = event.get("type")
        if event_type == "m.room.encrypted":
            log.debug("ignoring encrypted event in %s", room_id)
            return
        if event_type == "m.room.redaction":
            target = event.get("redacts") or (event.get("content") or {}).get("redacts")
            if isinstance(target, str) and target:
                self.store.supersede(target, "redacted")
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
                self._retry_later()
            return
        target_chat = self._room_chat_ids.get(room_id, "")
        if not self.cfg.can_send_to(target_chat):
            log.debug("WeCom outbound target is not configured; dropping %s", event.get("event_id"))
            return
        if event_type == "m.reaction":
            await self._handle_reaction(event, room_id, sender, label, target_chat)
            return

        content = event.get("content") or {}
        welcome = content.get(WELCOME_CONTENT_KEY)
        if isinstance(welcome, dict) and isinstance(welcome.get("zh"), str) and content.get("msgtype") == "m.text" and not is_edit(content):
            if not welcome["zh"].strip():
                log.info("leaving out %s, a further part of a welcome", event.get("event_id"))
                return
            content = {
                **{key: value for key, value in content.items() if key not in ("format", "formatted_body")},
                "body": welcome["zh"].strip(),
            }
        sticker = event_type == "m.sticker"
        if sticker:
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
            await self._handle_edit(event, room_id, sender, label, content, target_chat)
            return

        msgtype = content.get("msgtype")
        event_id = event.get("event_id", "")
        if self.cfg.ignore_notices and msgtype == "m.notice":
            return
        if event_id and self.store.superseded(event_id):
            return

        sent = self.store.sent_count(event_id) if event_id else 0
        if msgtype in ("m.text", "m.emote", "m.notice"):
            body = strip_reply_fallback(str(content.get("body") or "")).strip()
            if not body:
                return
            prefix = await self._sender_prefix(room_id, sender, label)
            reply_name = await self._reply_target_name(room_id, sender, content)
            speaker = f"{prefix} → {reply_name}" if reply_name else prefix
            line = f"{speaker} {body}" if msgtype == "m.emote" else f"{speaker}: {body}"
            parts = chunk_utf8(line, self._text_byte_limit)
            for index, part in enumerate(parts):
                if index < sent:
                    continue
                self._put(
                    {
                        "kind": "text",
                        "room": room_id,
                        "chat_id": target_chat,
                        "event_id": event_id,
                        "text": part,
                        "final_part": index == len(parts) - 1,
                    }
                )
        elif msgtype in WECOM_MEDIA_MSGTYPES:
            if sent > 0:
                return
            prefix = await self._sender_prefix(room_id, sender, label)
            reply_name = await self._reply_target_name(room_id, sender, content)
            speaker = f"{prefix} → {reply_name}" if reply_name else prefix
            caption = "" if sticker else _media_caption(content)
            self._enqueue_media(
                {
                    "kind": "media",
                    "room": room_id,
                    "chat_id": target_chat,
                    "event_id": event_id,
                    "speaker": speaker,
                    "caption": caption,
                    "content": content,
                    "sticker": sticker,
                }
            )

    async def _handle_reaction(
        self, event: dict, room_id: str, sender: str, label: str, target_chat: str
    ) -> None:
        if not self.cfg.relay_reactions:
            return
        if is_network_bot(sender):
            log.debug("ignoring reaction from bridge bot %s", sender)
            return
        event_id = event.get("event_id", "")
        if event_id and self.store.sent_count(event_id):
            return
        content = event.get("content") or {}
        relates = content.get("m.relates_to") or {}
        if relates.get("rel_type") != "m.annotation":
            return
        emoji = format_reaction_key(relates.get("key"), content=content, relates=relates)
        if not emoji:
            return
        prefix = await self._sender_prefix(room_id, sender, label)
        text = chunk_utf8(f"{prefix} reacted with {emoji}", self._text_byte_limit)[0]
        self._put(
            {
                "kind": "text",
                "room": room_id,
                "chat_id": target_chat,
                "event_id": event_id,
                "text": text,
            }
        )

    async def _handle_edit(
        self,
        event: dict,
        room_id: str,
        sender: str,
        label: str,
        content: dict,
        target_chat: str,
    ) -> None:
        target = (content.get("m.relates_to") or {}).get("event_id")
        new = content.get("m.new_content")
        edit_id = event.get("event_id", "")
        if not isinstance(target, str) or not isinstance(new, dict) or not edit_id:
            return
        if self.store.edit_done(edit_id) or self.store.superseded(target) == "redacted":
            return
        msgtype = new.get("msgtype")
        if msgtype not in ("m.text", "m.emote"):
            return
        if sender in self.cfg.bots and content.get(QUIET_EDIT_KEY) is True:
            log.info("leaving WeCom as it is for the quiet edit %s of %s", edit_id, target)
            return
        try:
            original = await self.matrix.event(room_id, target, self.bot_mxid)
        except (MatrixError, aiohttp.ClientError, asyncio.TimeoutError) as exc:
            log.info("cannot verify edit target %s; keeping for retry: %s", target, exc)
            self._retry_later()
            return
        if not isinstance(original, dict) or original.get("sender") != sender:
            log.info("ignoring edit of %s by non-author %s", target, sender)
            return
        if original.get("room_id") and original.get("room_id") != room_id:
            log.info("ignoring cross-room edit of %s", target)
            return
        body = strip_reply_fallback(str(new.get("body") or "")).strip()
        if not body:
            return
        prefix = await self._sender_prefix(room_id, sender, label)
        line = f"{prefix} ✎: {body}"
        self.store.supersede(target, "edited")
        sent = self.store.sent_count(edit_id)
        parts = chunk_utf8(line, self._text_byte_limit)
        for index, part in enumerate(parts):
            if index < sent:
                continue
            self._put(
                {
                    "kind": "edit",
                    "room": room_id,
                    "chat_id": target_chat,
                    "event_id": edit_id,
                    "target": target,
                    "text": part,
                    "final_part": index == len(parts) - 1,
                }
            )

    def _uses_room_label(self, room_id: str) -> bool:
        if self.cfg.wecom.mode == "webhook":
            return self._tagged
        if room_id in self._dedicated_rooms:
            return False
        return self._tagged

    def _limiter_for(self, chat_id: str) -> RateLimiter:
        key = chat_id or "webhook"
        limiter = self._limiters.get(key)
        if limiter is None:
            limiter = RateLimiter(self.cfg.wecom.effective_rate_limit)
            self._limiters[key] = limiter
        return limiter

    def _job_chat_id(self, job: dict | None) -> str:
        if isinstance(self.wecom, WeComWebhookClient):
            return "webhook"
        if job is not None:
            explicit = job.get("chat_id")
            if explicit:
                return explicit
            room = job.get("room")
            if room and room in self._room_chat_ids:
                return self._room_chat_ids[room]
        return self.cfg.wecom.chat_id

    async def _sender_prefix(self, room_id: str, sender: str, label: str) -> str:
        name = await self._display_name(room_id, sender)
        source = f"[{source_tag(sender)}] "
        tag = f"[{label}] " if self._uses_room_label(room_id) else ""
        return f"{source}{tag}{name}"

    async def _display_name(self, room_id: str, user_id: str) -> str:
        key = (room_id, user_id)
        cached = self._names.get(key)
        if cached and time.time() - cached[1] < 3600:
            return cached[0]
        try:
            member = await self.matrix.member(room_id, user_id)
            name = (member or {}).get("displayname")
        except MatrixError:
            name = None
        if not name:
            name = user_id[1:].split(":", 1)[0]
        self._names[key] = (name, time.time())
        return name

    async def _reply_target_name(
        self, room_id: str, sender: str, content: dict
    ) -> str | None:
        relates = content.get("m.relates_to")
        if not isinstance(relates, dict):
            return None
        in_reply_to = relates.get("m.in_reply_to")
        if not isinstance(in_reply_to, dict):
            return None
        target = in_reply_to.get("event_id")
        if not isinstance(target, str) or not target:
            return None
        try:
            original = await self.matrix.event(room_id, target, self.bot_mxid)
        except (MatrixError, aiohttp.ClientError, asyncio.TimeoutError):
            return None
        if not isinstance(original, dict):
            return None
        target_sender = original.get("sender")
        if not isinstance(target_sender, str) or not target_sender or target_sender == sender:
            return None
        try:
            name = await self._display_name(room_id, target_sender)
        except (MatrixError, aiohttp.ClientError, asyncio.TimeoutError):
            return None
        return " ".join(name.split()) or None

    def _enqueue_media(self, job: dict) -> None:
        loop = asyncio.get_running_loop()
        job = {**job, "ready": loop.create_future()}
        self._put(job)
        lane = self._videos if job["content"].get("msgtype") == "m.video" else self._images
        lane.put_nowait(job)

    async def _prepare_loop(self, queue: asyncio.Queue[dict]) -> None:
        while True:
            job = await queue.get()
            try:
                prepared = await self._prepare_media(job)
            except Exception as exc:
                if not job["ready"].done():
                    job["ready"].set_exception(exc)
            else:
                if not job["ready"].done():
                    job["ready"].set_result(prepared)

    async def _prepare_media(self, job: dict) -> Prepared:
        content = job["content"]
        url = content.get("url")
        if not isinstance(url, str) or not url.startswith("mxc://"):
            raise Unfit(UNREADABLE)
        msgtype = str(content.get("msgtype") or "m.file")
        info = content.get("info") if isinstance(content.get("info"), dict) else {}
        mimetype = str(info.get("mimetype") or "")
        filename = sanitize_filename(
            content.get("filename") or content.get("body"),
            "file.bin",
        )
        try:
            raw = await self.matrix.download(url, max_bytes=MAX_MATRIX_MEDIA)
        except MediaTooLarge as exc:
            raise Unfit(TOO_LARGE) from exc
        return await prepare(raw, msgtype, mimetype, filename, mode=self.cfg.wecom.mode)

    async def _send_loop(self) -> None:
        while True:
            job = await self._queue.get()
            handed_off = False
            try:
                handed_off = bool(await self._dispatch_outbound(job))
            except asyncio.CancelledError:
                self._retry_later(job)
                raise
            except Exception:
                log.exception("unexpected error in WeCom send loop")
                self._retry_later(job)
            finally:
                if not handed_off:
                    self._finish(job)

    def _is_suppressed(self, job: dict) -> bool:
        kind = job["kind"]
        event_id = job.get("event_id", "")
        if kind == "edit":
            target = job.get("target", "")
            return (
                (bool(event_id) and self.store.superseded(event_id) == "redacted")
                or (bool(target) and self.store.superseded(target) == "redacted")
            )
        return bool(event_id) and bool(self.store.superseded(event_id))

    async def _send_text(
        self, text: str, *, chat_id: str = "", job: dict | None = None
    ) -> bool:
        target = chat_id or self._job_chat_id(job)
        await self._limiter_for(target).acquire()
        if job is not None and self._is_suppressed(job):
            return False
        if isinstance(self.wecom, WeComWebhookClient):
            if self.cfg.wecom.msgtype == "text":
                await self.wecom.send_text(text)
            else:
                await self.wecom.send_markdown(sanitize_wecom_markdown(text))
        else:
            if not target:
                return False
            await self.wecom.send_markdown(target, sanitize_wecom_markdown(text))
        return True

    async def _upload_media_if_needed(self, prepared: Prepared) -> str | None:
        if isinstance(self.wecom, WeComWebhookClient):
            if prepared.media_type == "image":
                return None
            return await self.wecom.upload_file(prepared.filename, prepared.data)
        return await self.wecom.upload_media(
            prepared.media_type, prepared.filename, prepared.data
        )

    async def _deliver_media(
        self, prepared: Prepared, media_id: str | None, *, chat_id: str = ""
    ) -> None:
        target = chat_id or ("webhook" if isinstance(self.wecom, WeComWebhookClient) else self.cfg.wecom.chat_id)
        await self._limiter_for(target).acquire()
        if isinstance(self.wecom, WeComWebhookClient):
            if prepared.media_type == "image":
                await self.wecom.send_image(prepared.data)
            else:
                assert media_id is not None
                await self.wecom.send_file(media_id)
        else:
            assert media_id is not None
            await self.wecom.send_media(
                target,
                prepared.media_type,
                media_id,
                title=prepared.filename if prepared.media_type == "video" else None,
            )

    async def _send_media_job(self, job: dict, prepared: Prepared) -> None:
        event_id = job.get("event_id", "")
        chat_id = self._job_chat_id(job)
        if not isinstance(self.wecom, WeComWebhookClient) and not chat_id:
            return
        if self._is_suppressed(job):
            return
        speaker = job["speaker"]
        caption = job.get("caption") or ""
        header = f"{speaker}: {caption}" if caption else f"{speaker} sent {prepared.filename}"
        try:
            # Upload media before sending the header so upload failures do not duplicate headers.
            media_id = await self._upload_media_if_needed(prepared)
            if self._is_suppressed(job):
                return
            for part in chunk_utf8(header, self._text_byte_limit):
                if not await self._send_text(part, chat_id=chat_id, job=job):
                    return
            if self._is_suppressed(job):
                return
            await self._deliver_media(prepared, media_id, chat_id=chat_id)
        except WeComError as exc:
            log.warning("WeCom media send failed: %s", exc)
            if exc.transient:
                self._retry_later(job)
            return
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            log.warning("network error sending media to WeCom: %s", exc)
            self._retry_later(job)
            return
        if event_id:
            self.store.record_outbound(event_id, chat_id, job["room"])

    async def _finish_slow_media(self, job: dict) -> None:
        try:
            prepared = await job["ready"]
            await self._send_media_job(job, prepared)
        except asyncio.CancelledError:
            self._retry_later(job)
            raise
        except Exception as exc:
            await self._handle_media_failure(job, exc)
        finally:
            self._finish(job)

    async def _dispatch_outbound(self, job: dict) -> bool:
        kind = job["kind"]
        event_id = job.get("event_id", "")
        seq = job.get("pending")
        if (seq is not None and seq in self._keep) or (
            event_id and event_id in self._failed_events
        ):
            # An earlier part of this event failed; leave later parts for the retry pass.
            return False
        chat_id = self._job_chat_id(job)
        if not isinstance(self.wecom, WeComWebhookClient) and not chat_id:
            return False
        if kind in ("text", "edit"):
            if self._is_suppressed(job):
                return False
            try:
                sent_ok = await self._send_text(job["text"], chat_id=chat_id, job=job)
            except WeComError as exc:
                log.warning("WeCom text send failed: %s", exc)
                if exc.transient:
                    self._retry_later(job)
                return False
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                log.warning("network error sending text to WeCom: %s", exc)
                self._retry_later(job)
                return False
            if not sent_ok:
                return False
            if event_id:
                self.store.record_outbound(event_id, chat_id, job["room"])
            if kind == "edit" and job.get("final_part", True):
                self.store.mark_edit_done(event_id, job["target"])
            return False

        if kind == "media":
            if self._is_suppressed(job):
                return False
            ready: asyncio.Future[Prepared] = job["ready"]
            try:
                prepared = await asyncio.wait_for(asyncio.shield(ready), timeout=MEDIA_WAIT)
            except TimeoutError:
                log.info("media preparation exceeded %.0fs; finishing in background", MEDIA_WAIT)
                task = asyncio.create_task(self._finish_slow_media(job))
                self._bg_tasks.add(task)
                task.add_done_callback(self._bg_tasks.discard)
                return True
            except Exception as exc:
                await self._handle_media_failure(job, exc)
                return False
            await self._send_media_job(job, prepared)
        return False

    async def _handle_media_failure(self, job: dict, exc: Exception) -> None:
        if isinstance(exc, Unfit):
            emoji = _sticker_emoji(job["content"].get("body")) if job.get("sticker") else ""
            if job.get("sticker"):
                log.warning("sticker %s was not sent to WeCom: %s", job.get("event_id"), exc)
                if not emoji:
                    return
            notice = (
                f"{job['speaker']}: {emoji}"
                if emoji
                else f"{job['speaker']}: [{job['content'].get('msgtype', 'media')} {exc}]"
            )
            chat_id = self._job_chat_id(job)
            if not isinstance(self.wecom, WeComWebhookClient) and not chat_id:
                return
            try:
                await self._send_text(notice, chat_id=chat_id)
            except Exception as send_exc:
                log.warning("cannot send media fallback notice: %s", send_exc)
                self._retry_later(job)
                return
            event_id = job.get("event_id", "")
            if event_id:
                self.store.record_outbound(event_id, chat_id, job["room"])
        elif isinstance(exc, (MatrixError, aiohttp.ClientError, asyncio.TimeoutError)):
            log.warning("transient error downloading Matrix media: %s", exc)
            self._retry_later(job)
        else:
            log.warning("unrecoverable media preparation error: %s", exc)

    # -- WeCom -> Matrix --------------------------------------------------

    async def _ensure_ghost(self, userid: str, room_id: str) -> str:
        display = self.cfg.members.get(userid) or userid
        mxid = self._ghosts.get(userid)
        if not mxid:
            localpart = ghost_localpart(userid)
            mxid = await self.matrix.register_user(localpart, display)
            self._ghosts[userid] = mxid
            with contextlib.suppress(MatrixError):
                await self.matrix.set_displayname(mxid, display)
        if (mxid, room_id) not in self._joined:
            await self.matrix.join(room_id, mxid)
            self._joined.add((mxid, room_id))
        return mxid

    def _resolve_inbound_route(
        self, chat_id: str, chattype: str, sender: str, body: dict
    ) -> tuple[str | None, str | None]:
        """Resolve (target_room_alias, stripped_first_text) for an incoming WeCom callback."""
        dedicated = self._dedicated_chat_aliases.get(chat_id)
        if dedicated:
            return dedicated, None

        allowed_shared = bool(self.cfg.wecom.chat_id and chat_id == self.cfg.wecom.chat_id)
        dm_allowed_user = not self.cfg.wecom.dm_users or sender in self.cfg.wecom.dm_users
        allowed_dm = bool(chattype == "single" and self.cfg.wecom.allow_dm and dm_allowed_user)
        if not allowed_shared and not allowed_dm:
            return None, None

        # Shared-group members may only route to rooms on the shared chat; authorized DMs may route to any configured room.
        choices = self._shared_room_choices if allowed_shared else self._room_choices
        is_group = chattype == "group"
        quote = body.get("quote") if isinstance(body.get("quote"), dict) else None
        msgtype = str(body.get("msgtype") or "")
        routed_alias: str | None = None
        stripped_first: str | None = None

        if msgtype == "text":
            raw_text = str((body.get("text") or {}).get("content") or "")
            cleaned = strip_bot_mention(raw_text, self.cfg.wecom.bot_name, is_group=is_group)
            routed_alias, stripped_first = extract_channel_route(cleaned, choices, quote)
        elif msgtype == "mixed":
            items = (body.get("mixed") or {}).get("msg_item") or []
            has_media = any(
                isinstance(it, dict) and it.get("msgtype") == "image" for it in items
            )
            first_text_raw = ""
            for item in items:
                if isinstance(item, dict) and item.get("msgtype") == "text":
                    first_text_raw = str((item.get("text") or {}).get("content") or "")
                    break
            cleaned = strip_bot_mention(
                first_text_raw, self.cfg.wecom.bot_name, is_group=is_group
            )
            routed_alias, stripped_first = extract_channel_route(
                cleaned, choices, quote, allow_empty_body=has_media
            )
        elif quote is not None:
            routed_alias, _ = extract_channel_route("", choices, quote)

        return routed_alias or self.cfg.wecom.incoming or None, stripped_first

    async def on_wecom_frame(self, frame: dict, *, retrying: bool = False) -> None:
        if frame.get("cmd") != "aibot_msg_callback":
            return
        body = frame.get("body")
        if not isinstance(body, dict):
            return
        msgid = str(body.get("msgid") or "")
        chattype = str(body.get("chattype") or "")
        sender = str((body.get("from") or {}).get("userid") or "")
        chat_id = str(body.get("chatid") or (sender if chattype == "single" else ""))
        if not sender or not chat_id:
            return
        if not self.cfg.has_any_chat_id and not self.cfg.wecom.allow_dm:
            log.info(
                "discovered WeCom %s chat_id=%s from userid=%s (set wecom.chat_id or room.chat_id to bridge)",
                chattype or "unknown",
                chat_id,
                sender,
            )
            return
        target_alias, stripped_first = self._resolve_inbound_route(chat_id, chattype, sender, body)
        if not target_alias:
            log.info(
                "discovered WeCom %s chat_id=%s from userid=%s (not configured; ignoring)",
                chattype or "unknown",
                chat_id,
                sender,
            )
            return
        room_id = self._rooms.get(target_alias)
        if not room_id:
            log.warning(
                "incoming Matrix room %s not resolved yet; queueing inbound callback",
                target_alias,
            )
            if msgid:
                self.store.enqueue_inbound(msgid, frame)
            return
        if msgid and not self.store.claim_inbound(msgid, chat_id, room_id):
            log.debug("ignoring duplicate WeCom msgid %s", msgid)
            if retrying:
                self.store.finish_inbound_pending(msgid)
            return
        try:
            event_id = await self._relay_wecom_body(
                body,
                room_id,
                sender,
                chattype == "group",
                msgid=msgid,
                stripped_first_text=stripped_first,
            )
        except Exception as exc:
            if msgid:
                self.store.release_inbound(msgid)
                self.store.enqueue_inbound(msgid, frame)
            if not retrying:
                log.warning("Matrix delivery failed for WeCom msgid %s; queued for retry: %s", msgid, exc)
                return
            raise
        if msgid:
            if event_id:
                self.store.set_inbound_event(msgid, event_id)
            self.store.finish_inbound_pending(msgid)
        if event_id:
            log.info(
                "relayed WeCom %s msgid=%s from %s -> %s (%s)",
                chattype or "unknown",
                msgid or "-",
                sender,
                target_alias,
                event_id,
            )

    async def _retry_inbound_loop(self) -> None:
        while True:
            await asyncio.sleep(INBOUND_RETRY)
            try:
                await self.retry_inbound_once()
            except Exception:
                log.exception("cannot retry pending inbound WeCom callbacks")

    async def retry_inbound_once(self) -> None:
        items = self.store.claim_inbound_pending(
            max_age=INBOUND_MAX_AGE,
            max_attempts=INBOUND_ATTEMPTS,
            busy=self._inbound_busy,
        )
        for msgid, frame in items:
            self._inbound_busy.add(msgid)
            try:
                await self.on_wecom_frame(frame, retrying=True)
            except Exception as exc:
                log.warning("retry failed for WeCom msgid %s: %s", msgid, exc)
            finally:
                self._inbound_busy.discard(msgid)

    async def _relay_wecom_body(
        self,
        body: dict,
        room_id: str,
        userid: str,
        is_group: bool,
        *,
        msgid: str = "",
        stripped_first_text: str | None = None,
    ) -> str:
        mxid = await self._ensure_ghost(userid, room_id)
        msgtype = str(body.get("msgtype") or "")
        quote = body.get("quote") if isinstance(body.get("quote"), dict) else None
        last_event_id = ""
        part_seq = 0

        def next_txn() -> str | None:
            nonlocal part_seq
            if not msgid:
                return None
            txn = f"wecom_{msgid}_{part_seq}"
            part_seq += 1
            return txn

        if msgtype == "text":
            if stripped_first_text is not None:
                cleaned = stripped_first_text
            else:
                raw_text = str((body.get("text") or {}).get("content") or "")
                cleaned = strip_bot_mention(raw_text, self.cfg.wecom.bot_name, is_group=is_group)
            if not cleaned and not quote:
                return ""
            last_event_id = await self._send_matrix_text(
                room_id, mxid, cleaned, quote, next_txn=next_txn
            )
        elif msgtype == "voice":
            raw_text = str((body.get("voice") or {}).get("content") or "").strip()
            text = f"[voice] {raw_text}" if raw_text else "[voice]"
            last_event_id = await self._send_matrix_text(
                room_id, mxid, text, quote, next_txn=next_txn
            )
        elif msgtype in ("image", "file", "video"):
            if quote:
                last_event_id = await self._send_matrix_text(
                    room_id, mxid, "", quote, next_txn=next_txn
                )
            payload = body.get(msgtype) if isinstance(body.get(msgtype), dict) else {}
            last_event_id = (
                await self._relay_wecom_media(
                    room_id, mxid, msgtype, payload, txn_id=next_txn()
                )
                or last_event_id
            )
        elif msgtype == "mixed":
            items = (body.get("mixed") or {}).get("msg_item") or []
            pending_quote = quote
            used_first_text = False
            for item in items:
                if not isinstance(item, dict):
                    continue
                kind = item.get("msgtype")
                if kind == "text":
                    if not used_first_text and stripped_first_text is not None:
                        cleaned = stripped_first_text
                        used_first_text = True
                    else:
                        raw_text = str((item.get("text") or {}).get("content") or "")
                        cleaned = strip_bot_mention(
                            raw_text, self.cfg.wecom.bot_name, is_group=is_group
                        )
                    if cleaned or pending_quote:
                        last_event_id = await self._send_matrix_text(
                            room_id, mxid, cleaned, pending_quote, next_txn=next_txn
                        )
                        pending_quote = None
                elif kind == "image":
                    if pending_quote:
                        last_event_id = await self._send_matrix_text(
                            room_id, mxid, "", pending_quote, next_txn=next_txn
                        )
                        pending_quote = None
                    img = item.get("image") if isinstance(item.get("image"), dict) else {}
                    last_event_id = (
                        await self._relay_wecom_media(
                            room_id, mxid, "image", img, txn_id=next_txn()
                        )
                        or last_event_id
                    )
        else:
            log.info("unsupported WeCom inbound msgtype %r", msgtype)
        return last_event_id

    async def _send_matrix_text(
        self,
        room_id: str,
        mxid: str,
        text: str,
        quote: dict | None,
        *,
        next_txn=None,
    ) -> str:
        plain, formatted = render_matrix_with_quote(text, quote)
        if not plain:
            return ""
        parts = _utf16_chunks(plain, MATRIX_TEXT_LIMIT)
        last_event_id = ""
        for index, part in enumerate(parts):
            content: dict = {"msgtype": "m.text", "body": part}
            if index == 0 and formatted and len(parts) == 1:
                content["format"] = "org.matrix.custom.html"
                content["formatted_body"] = formatted
            txn_id = next_txn() if next_txn else None
            last_event_id = await self.matrix.send_message(
                room_id, mxid, content, txn_id=txn_id
            )
        return last_event_id

    async def _relay_wecom_media(
        self,
        room_id: str,
        mxid: str,
        kind: str,
        media_payload: dict,
        *,
        txn_id: str | None = None,
    ) -> str:
        url = media_payload.get("url")
        if not isinstance(url, str) or not url or not isinstance(self.wecom, WeComAIBotClient):
            return ""
        aes_key = media_payload.get("aeskey")
        try:
            data, header_name, content_type = await self.wecom.download_media(
                url,
                aes_key if isinstance(aes_key, str) else None,
                max_bytes=MAX_MEDIA_DOWNLOAD,
            )
        except (WeComError, aiohttp.ClientError, asyncio.TimeoutError) as exc:
            log.warning("failed to fetch WeCom %s media: %s", kind, exc)
            return await self.matrix.send_message(
                room_id,
                mxid,
                {"msgtype": "m.text", "body": f"[{kind} could not be fetched from WeCom]"},
                txn_id=txn_id,
            )

        detected_mime, ext = sniff_mime(data, content_type or "application/octet-stream")
        if kind == "image" and not detected_mime.startswith("image/"):
            detected_mime = "image/jpeg"
            ext = ext or ".jpg"
        elif kind == "video" and not detected_mime.startswith("video/"):
            detected_mime = "video/mp4"
            ext = ext or ".mp4"
        default_name = f"wecom_{kind}{ext or '.bin'}"
        filename = sanitize_filename(header_name, default_name)
        mxc = await self.matrix.upload(data, detected_mime, filename, mxid)
        matrix_msgtype = {"image": "m.image", "video": "m.video"}.get(kind, "m.file")
        return await self.matrix.send_message(
            room_id,
            mxid,
            {
                "msgtype": matrix_msgtype,
                "body": filename,
                "filename": filename,
                "url": mxc,
                "info": {"mimetype": detected_mime, "size": len(data)},
            },
            txn_id=txn_id,
        )

    async def inject_wecom_message(
        self, chat_id: str, userid: str, text: str
    ) -> str:
        """Inject a synthetic inbound WeCom message (used by `simulate` CLI)."""
        frame = {
            "cmd": "aibot_msg_callback",
            "headers": {"req_id": "simulate"},
            "body": {
                "msgid": f"sim-{time.time_ns()}",
                "chattype": "group",
                "chatid": chat_id,
                "from": {"userid": userid},
                "msgtype": "text",
                "text": {"content": text},
            },
        }
        await self.on_wecom_frame(frame)
        return frame["body"]["msgid"]
