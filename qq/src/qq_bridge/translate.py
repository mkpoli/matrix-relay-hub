"""QQ-only translation of non-Chinese Matrix messages via a configured HTTP endpoint."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Collection

import aiohttp

log = logging.getLogger(__name__)

_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_CODE_FENCE_RE = re.compile(r"```.*?```", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`[^`\n]+`")


def _is_han(ch: str) -> bool:
    code = ord(ch)
    return (
        0x3400 <= code <= 0x4DBF
        or 0x4E00 <= code <= 0x9FFF
        or 0xF900 <= code <= 0xFAFF
        or 0x20000 <= code <= 0x3347F
    )


def _is_kana(ch: str) -> bool:
    code = ord(ch)
    return (
        0x3040 <= code <= 0x309F
        or 0x30A0 <= code <= 0x30FF
        or 0x31F0 <= code <= 0x31FF
        or 0xFF66 <= code <= 0xFF9F
    )


def _is_hangul(ch: str) -> bool:
    code = ord(ch)
    return (
        0x1100 <= code <= 0x11FF
        or 0x3130 <= code <= 0x318F
        or 0xAC00 <= code <= 0xD7AF
    )


def should_translate(
    text: str,
    *,
    sender: str = "",
    skip_senders: Collection[str] = (),
) -> bool:
    """Return True when text appears to contain non-Chinese prose worth translating."""
    if sender and sender in skip_senders:
        return False
    cleaned = _URL_RE.sub(" ", text)
    cleaned = _CODE_FENCE_RE.sub(" ", cleaned)
    cleaned = _INLINE_CODE_RE.sub(" ", cleaned).strip()
    if not cleaned:
        return False

    han = 0
    kana = 0
    non_no_kana = 0
    hangul = 0
    other_letters = 0
    for ch in cleaned:
        if _is_han(ch):
            han += 1
        elif _is_kana(ch):
            kana += 1
            if ch != "の":
                non_no_kana += 1
        elif _is_hangul(ch):
            hangul += 1
        elif ch.isalpha():
            other_letters += 1

    # Japanese (hiragana/katakana) or Korean (hangul), even when mixed with Kanji/Hanja.
    # Suppress a lone decorative 'の' inside otherwise Chinese text.
    if kana + hangul >= 2:
        return True
    if hangul == 1 and (han + other_letters >= 1):
        return True
    if non_no_kana == 1 and (han + other_letters >= 2):
        return True

    # Primarily Chinese text (including Chinese mixed with short English/technical terms).
    if han > 0 and non_no_kana == 0 and hangul == 0:
        if other_letters < 6 or (han / (han + other_letters)) >= 0.25:
            return False

    # Other languages (English, Cyrillic, Vietnamese, etc.): skip tiny fragments like "ok".
    return other_letters >= 4


def format_translation(translation: str, label: str = "譯") -> str:
    """Format a translated string for QQ."""
    cleaned = translation.strip()
    prefix = label.strip()
    if prefix:
        return f"[{prefix}] {cleaned}"
    return cleaned


async def request_translation(
    session: aiohttp.ClientSession,
    *,
    url: str,
    token: str,
    text: str,
    target_language: str = "zh-Hant",
    sender: str = "",
    room: str = "",
    timeout: float = 20.0,
) -> str | None:
    """Call the configured translation HTTP endpoint; returns None on skip or error."""
    payload: dict[str, str] = {
        "text": text[:4000],
        "target_language": target_language,
    }
    if sender:
        payload["sender"] = sender[:100]
    if room:
        payload["room"] = room[:100]
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        async with session.post(
            url,
            json=payload,
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=timeout),
        ) as response:
            if response.status != 200:
                log.warning("translate endpoint answered HTTP %s", response.status)
                return None
            data = await response.json(content_type=None)
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
        log.warning("translate request failed: %s", exc)
        return None
    if not isinstance(data, dict):
        return None
    translated = data.get("translation")
    if not isinstance(translated, str):
        return None
    cleaned = translated.strip()
    return cleaned or None
