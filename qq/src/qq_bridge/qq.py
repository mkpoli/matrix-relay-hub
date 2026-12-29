"""QQ official bot API and gateway client."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
import logging
import time

import aiohttp

from .config import QQConfig
from .fit import QQ_AUDIO, QQ_FILE

log = logging.getLogger(__name__)

RATE_LIMIT_CODES = {1100100, 304044, 304045, 304046, 304047, 304048, 304049, 304050}
# Retryable chunked-upload business error codes (40093001: upload failed, 850012: bdh need retry, 850027: timeout).
RETRYABLE_UPLOAD_CODES = {40093001, 850012, 850027}
# QQ does not know the bot, or refuses its secret. Another try within minutes answers the same.
SIGN_IN_REFUSED_CODES = {100007, 100016}
SIGN_IN_PAUSE = 15 * 60
# Answers to a post that say nothing about the bot: a repeated number, a withdrawal that is too late,
# an old message to answer, a format, an upload to try again.
EVERYDAY_CODES = {40054005, 40062003, 40034146, 40034002} | RETRYABLE_UPLOAD_CODES
TOKEN_TIMEOUT = aiohttp.ClientTimeout(total=20)
REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=30)
UPLOAD_TIMEOUT = aiohttp.ClientTimeout(total=60)
CHUNK_UPLOAD_TIMEOUT = aiohttp.ClientTimeout(total=120)
# A direct upload carries up to about 14 MB of base64 in one request.
DIRECT_UPLOAD_TIMEOUT = aiohttp.ClientTimeout(total=120)
HEARTBEAT_SEND_TIMEOUT = 15.0
DIRECT_UPLOAD_LIMIT = 5 * 1024 * 1024
# Pause before a chunked upload whose merge kept failing starts again from the beginning.
FRESH_UPLOAD_PAUSE = 5.0
# The chunk merge answers 40034002 for pictures and videos of any size, so only
# audio and files take the chunked flow.
CHUNKED_FILE_TYPES = frozenset({QQ_AUDIO, QQ_FILE})
MD5_10M_BYTES = 10_002_432


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _md5_hex(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()


def _file_hashes(data: bytes) -> tuple[str, str, str]:
    md5 = hashlib.md5(data).hexdigest()
    sha1 = hashlib.sha1(data).hexdigest()
    md5_10m = (
        md5
        if len(data) <= MD5_10M_BYTES
        else hashlib.md5(data[:MD5_10M_BYTES]).hexdigest()
    )
    return md5, sha1, md5_10m


def _plan(parts: list[dict], default_block_size: int, size: int) -> list[tuple[dict, int, int]]:
    """Each part with its place in the file and its length, in order.

    QQ numbers the parts from 1, so the place comes from the parts before it. A plan
    that does not cover the file exactly is refused before anything is uploaded.
    """
    ordered = sorted(parts, key=lambda part: int(part["index"]))
    indexes = [int(part["index"]) for part in ordered]
    if indexes[0] not in (0, 1) or indexes != list(range(indexes[0], indexes[0] + len(indexes))):
        raise QQError("upload_prepare", f"parts are numbered {indexes[:20]}")
    planned = []
    offset = 0
    for part in ordered:
        length = min(int(part.get("block_size") or default_block_size), size - offset)
        if length <= 0:
            raise QQError("upload_prepare", f"part {part['index']} has no place in {size} bytes")
        planned.append((part, offset, length))
        offset += length
    if offset != size:
        raise QQError("upload_prepare", f"parts cover {offset} of {size} bytes")
    return planned


class QQError(Exception):
    def __init__(
        self,
        code: int | str,
        message: str,
        *,
        status: int | None = None,
        trace_id: str | None = None,
    ) -> None:
        super().__init__(f"QQ error {code}: {message}")
        self.code = code
        self.message = message
        self.status = status
        self.trace_id = trace_id

    @property
    def rate_limited(self) -> bool:
        return self.status == 429 or self.code in RATE_LIMIT_CODES

    @property
    def retryable(self) -> bool:
        return (
            self.rate_limited
            or (self.status or 0) >= 500
            or self.code in RETRYABLE_UPLOAD_CODES
        )


class QQSignInError(QQError):
    """QQ gave no access token. Nothing was sent, so whatever was to be sent can go later."""

    @property
    def retryable(self) -> bool:
        return True


class QQClient:
    def __init__(self, cfg: QQConfig, session: aiohttp.ClientSession) -> None:
        self.cfg = cfg
        self.session = session
        self._access_token: str | None = None
        self._expires_at = 0.0
        self._token_lock = asyncio.Lock()
        self._refusal: QQSignInError | None = None
        self._refused_until = 0.0
        self.trouble: QQError | None = None  # The first limit or error that QQ answered to a post.
        self._events: asyncio.Queue[tuple[str, dict]] = asyncio.Queue()
        self._handler = None
        self._worker: asyncio.Task | None = None
        self.bot_username: str = ""
        self.bot_id: str = ""

    @property
    def refused(self) -> bool:
        """Whether QQ refused the sign-in the last time."""
        return self._refusal is not None

    async def access_token(self, force: bool = False) -> str:
        async with self._token_lock:
            if (
                not force
                and self._access_token
                and time.time() < self._expires_at - 60
            ):
                return self._access_token
            if self._refusal and time.monotonic() < self._refused_until:
                raise self._refusal
            async with self.session.post(
                f"{self.cfg.api_base}/app/getAppAccessToken",
                json={"appId": self.cfg.app_id, "clientSecret": self.cfg.app_secret},
                timeout=TOKEN_TIMEOUT,
            ) as response:
                data = await response.json(content_type=None)
            if not isinstance(data, dict) or not data.get("access_token"):
                error = QQSignInError(
                    data.get("code", "token") if isinstance(data, dict) else "token",
                    data.get("message", "no access token") if isinstance(data, dict) else "bad response",
                )
                if error.code in SIGN_IN_REFUSED_CODES:
                    self._refusal = error
                    self._refused_until = time.monotonic() + SIGN_IN_PAUSE
                raise error
            if self._refusal:
                log.info("QQ accepts the sign-in again")
                self._refusal = None
            self._access_token = data["access_token"]
            self._expires_at = time.time() + int(data.get("expires_in", 7200))
            return self._access_token

    async def request(self, method: str, path: str, **kwargs) -> dict:
        try:
            return await self._request(method, path, **kwargs)
        except QQSignInError:
            raise  # Its posts are held, and go on when the sign-in works again.
        except QQError as exc:
            if method == "POST" and exc.code not in EVERYDAY_CODES and not self.trouble:
                self.trouble = exc
            raise

    async def _request(self, method: str, path: str, **kwargs) -> dict:
        last_error: Exception | None = None
        kwargs.setdefault("timeout", REQUEST_TIMEOUT)
        for attempt in range(2):
            token = await self.access_token(force=attempt > 0)
            headers = {"Authorization": f"QQBot {token}"}
            async with self.session.request(
                method, f"{self.cfg.api_base}{path}", headers=headers, **kwargs
            ) as response:
                text = await response.text()
                try:
                    data = json.loads(text) if text else {}
                except json.JSONDecodeError:
                    data = {}
                if response.status == 401 and attempt == 0:
                    last_error = QQError(401, "unauthorized", status=401)
                    continue
                if response.status == 429:
                    raise QQError(429, "rate limited", status=429)
                if response.status >= 400:
                    raise QQError(
                        data.get("err_code", response.status),
                        data.get("message", text),
                        status=response.status,
                        trace_id=data.get("trace_id"),
                    )
                if isinstance(data, dict) and data.get("err_code"):
                    raise QQError(
                        data["err_code"],
                        data.get("message", ""),
                        status=response.status,
                        trace_id=data.get("trace_id"),
                    )
                return data
        raise last_error or QQError("request", "request failed")

    # -- sending ----------------------------------------------------------

    async def send_group_text(
        self,
        group_openid: str,
        content: str,
        *,
        reference: str | None = None,
        msg_id: str | None = None,
        msg_seq: int = 1,
    ) -> dict:
        payload: dict = {"content": content, "msg_type": 0}
        if reference:
            payload["message_reference"] = {"message_id": reference}
        if msg_id:
            payload["msg_id"] = msg_id
            payload["msg_seq"] = msg_seq
        return await self.request(
            "POST", f"/v2/groups/{group_openid}/messages", json=payload
        )

    async def upload_group_media(
        self, group_openid: str, data: bytes, filename: str, file_type: int
    ) -> str:
        """Upload a file and return its file_info.

        Audio and files above 5 MiB use the chunked flow. Pictures and videos
        always go up directly, because the chunk merge refuses both.
        """
        if len(data) > DIRECT_UPLOAD_LIMIT and file_type in CHUNKED_FILE_TYPES:
            try:
                return await self._upload_group_media_chunked(
                    group_openid, data, filename, file_type
                )
            except QQError as exc:
                if exc.code != 850012:
                    raise
                log.warning(
                    "chunked upload of %d bytes failed (%s, trace %s); starting it again",
                    len(data),
                    exc,
                    exc.trace_id,
                )
            await asyncio.sleep(FRESH_UPLOAD_PAUSE)
            return await self._upload_group_media_chunked(
                group_openid, data, filename, file_type
            )
        payload = {
            "file_type": file_type,
            "file_name": filename,
            "file_data": await asyncio.to_thread(_b64, data),
            "srv_send_msg": False,
        }
        response = await self.request(
            "POST",
            f"/v2/groups/{group_openid}/files",
            json=payload,
            timeout=DIRECT_UPLOAD_TIMEOUT,
        )
        return response["file_info"]

    async def _upload_group_media_chunked(
        self, group_openid: str, data: bytes, filename: str, file_type: int
    ) -> str:
        md5, sha1, md5_10m = await asyncio.to_thread(_file_hashes, data)
        prepared = await self.request(
            "POST",
            f"/v2/groups/{group_openid}/upload_prepare",
            json={
                "file_type": file_type,
                "file_size": str(len(data)),
                "file_name": filename,
                "md5": md5,
                "sha1": sha1,
                "md5_10m": md5_10m,
            },
            timeout=UPLOAD_TIMEOUT,
        )
        if prepared.get("file_info"):
            log.info("QQ has these %d bytes already", len(data))
            return prepared["file_info"]
        upload_id = prepared.get("upload_id")
        if not upload_id:
            raise QQError("upload_prepare", "missing upload_id")
        parts = prepared.get("parts") or []
        default_block_size = int(prepared.get("block_size") or 0)
        if parts and not prepared.get("skip_upload"):
            plan = _plan(parts, default_block_size, len(data))
            log.info(
                "uploading %d bytes in %d parts, numbered from %s, block size %d",
                len(data), len(plan), plan[0][0]["index"], default_block_size,
            )
            for part, offset, part_size in plan:
                part_index = int(part["index"])
                presigned_url = part["presigned_url"]
                chunk = data[offset : offset + part_size]
                async with self.session.put(
                    presigned_url, data=chunk, timeout=CHUNK_UPLOAD_TIMEOUT
                ) as response:
                    if response.status >= 400:
                        text = await response.text()
                        raise QQError(
                            response.status,
                            text or "chunk upload failed",
                            status=response.status,
                        )
                chunk_md5 = await asyncio.to_thread(_md5_hex, chunk)
                for attempt in range(3):
                    try:
                        await self.request(
                            "POST",
                            f"/v2/groups/{group_openid}/upload_part_finish",
                            json={
                                "upload_id": upload_id,
                                "part_index": part_index,
                                "block_size": str(len(chunk)),
                                "md5": chunk_md5,
                            },
                            timeout=UPLOAD_TIMEOUT,
                        )
                        break
                    except QQError as exc:
                        if exc.retryable and attempt < 2:
                            await asyncio.sleep(0.5 * (attempt + 1))
                            continue
                        raise
        for attempt in range(5):
            try:
                response = await self.request(
                    "POST",
                    f"/v2/groups/{group_openid}/files",
                    json={
                        "file_type": file_type,
                        "file_name": filename,
                        "upload_id": upload_id,
                        "srv_send_msg": False,
                    },
                    timeout=UPLOAD_TIMEOUT,
                )
                return response["file_info"]
            except QQError as exc:
                if exc.retryable and attempt < 4:
                    await asyncio.sleep(1.0 * (2**attempt))
                    continue
                raise
        raise AssertionError("unreachable")

    async def send_group_media(
        self,
        group_openid: str,
        file_info: str,
        *,
        content: str | None = None,
        reference: str | None = None,
        msg_id: str | None = None,
        msg_seq: int = 1,
    ) -> dict:
        payload: dict = {"msg_type": 7, "media": {"file_info": file_info}}
        if content:
            payload["content"] = content
        if reference:
            payload["message_reference"] = {"message_id": reference}
        if msg_id:
            payload["msg_id"] = msg_id
            payload["msg_seq"] = msg_seq
        return await self.request(
            "POST", f"/v2/groups/{group_openid}/messages", json=payload
        )

    async def delete_group_message(self, group_openid: str, message_id: str) -> None:
        await self.request(
            "DELETE", f"/v2/groups/{group_openid}/messages/{message_id}"
        )

    async def gateway_url(self) -> str:
        data = await self.request("GET", "/gateway")
        return data["url"]

    # -- gateway ----------------------------------------------------------

    async def run(self, handler) -> None:
        self._handler = handler
        self._worker = asyncio.create_task(self._dispatch())
        session_id: str | None = None
        seq: int | None = None
        backoff = 1
        while True:
            try:
                token = await self.access_token()
                url = await self.gateway_url()
                connected_ok = False
                async with self.session.ws_connect(
                    url, heartbeat=None, max_msg_size=32 * 1024 * 1024
                ) as ws:
                    hello = await ws.receive_json(timeout=30)
                    interval = float((hello.get("d") or {}).get("heartbeat_interval") or 0) / 1000
                    if interval <= 0:
                        raise RuntimeError("gateway hello missing heartbeat_interval")
                    state = {"seq": seq, "acked": True}
                    heartbeat = asyncio.create_task(
                        self._heartbeat(ws, interval, state)
                    )
                    try:
                        if session_id and seq is not None:
                            await ws.send_json(
                                {
                                    "op": 6,
                                    "d": {
                                        "token": f"QQBot {token}",
                                        "session_id": session_id,
                                        "seq": seq,
                                    },
                                }
                            )
                            log.info("gateway resuming session %s", session_id)
                        else:
                            await ws.send_json(
                                {
                                    "op": 2,
                                    "d": {
                                        "token": f"QQBot {token}",
                                        "intents": self.cfg.intents,
                                        "shard": [0, 1],
                                        "properties": {
                                            "$os": "linux",
                                            "$browser": "qq-bridge",
                                            "$device": "qq-bridge",
                                        },
                                    },
                                }
                            )
                        async for message in ws:
                            if message.type != aiohttp.WSMsgType.TEXT:
                                if message.type in (
                                    aiohttp.WSMsgType.CLOSED,
                                    aiohttp.WSMsgType.CLOSE,
                                    aiohttp.WSMsgType.ERROR,
                                ):
                                    break
                                continue
                            payload = json.loads(message.data)
                            op = payload.get("op")
                            if op == 0:
                                seq = payload.get("s", seq)
                                state["seq"] = seq
                                event_type = payload.get("t")
                                if event_type == "READY":
                                    session_id = payload["d"].get("session_id")
                                    connected_ok = True
                                    backoff = 1
                                    user = payload["d"].get("user", {})
                                    self.bot_username = str(user.get("username") or "")
                                    self.bot_id = str(user.get("id") or "")
                                    log.info(
                                        "gateway ready as %s (%s)",
                                        user.get("username"),
                                        user.get("id"),
                                    )
                                elif event_type == "RESUMED":
                                    connected_ok = True
                                    backoff = 1
                                    log.info("gateway session resumed")
                                elif event_type:
                                    self._events.put_nowait((event_type, payload["d"]))
                            elif op == 11:
                                state["acked"] = True
                            elif op == 1:
                                await asyncio.wait_for(
                                    ws.send_json({"op": 1, "d": state["seq"]}),
                                    timeout=HEARTBEAT_SEND_TIMEOUT,
                                )
                            elif op == 9:
                                log.info("gateway session invalid, reconnecting")
                                session_id = None
                                seq = None
                                break
                            elif op == 7:
                                log.info("gateway asked to reconnect")
                                break
                    finally:
                        heartbeat.cancel()
                        with contextlib.suppress(asyncio.CancelledError):
                            await heartbeat
                if connected_ok:
                    backoff = 1
                else:
                    await asyncio.sleep(backoff)
                    backoff = min(backoff * 2, 60)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("gateway connection failed: %s", exc)
                await asyncio.sleep(max(backoff, self._refused_until - time.monotonic()) if self.refused else backoff)
                backoff = min(backoff * 2, 60)

    async def _heartbeat(self, ws, interval: float, state: dict) -> None:
        try:
            while True:
                await asyncio.sleep(interval)
                if not state["acked"]:
                    log.warning("gateway heartbeat ACK missed; closing connection")
                    with contextlib.suppress(Exception):
                        await ws.close()
                    return
                state["acked"] = False
                await asyncio.wait_for(
                    ws.send_json({"op": 1, "d": state["seq"]}),
                    timeout=HEARTBEAT_SEND_TIMEOUT,
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("gateway heartbeat failed: %s", exc)
            with contextlib.suppress(Exception):
                await ws.close()

    async def _dispatch(self) -> None:
        while True:
            event_type, data = await self._events.get()
            try:
                await self._handler(event_type, data)
            except Exception:
                log.exception("failed to handle %s", event_type)

    async def close(self) -> None:
        if self._worker:
            self._worker.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._worker
