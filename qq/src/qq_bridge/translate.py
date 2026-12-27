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
_BRACKETS_RE = re.compile(r"（[^（）\n]*）|\([^()\n]*\)|「[^「」\n]*」|『[^『』\n]*』|《[^《》\n]*》|@[^\s，。！？、]{1,20}")
# A web address ends where Chinese text follows it without a space.
_ASCII_URL_RE = re.compile(r"https?://[!-~]+", re.IGNORECASE)
# Sentences, clauses and the signs between two languages on one line. 「、」 is left out, since
# it would cut Japanese lists into parts without kana.
_PART_RE = re.compile("[\n。！？!?，；;·／｜|\U0001f300-\U0001faff\u2600-\u27bf]+| / ")
# Words of Chinese prose that a Japanese heading written without kana does not hold.
_CHINESE_WORD_RE = re.compile(r"[了這这個个們们嗎吗您你我還还把從从請请就都也沒没呢吧啦囉很讓让給给跟]|可以|不要|(?<!目)的|已[經经上]")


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


def has_chinese_version(text: str) -> bool:
    """Return True when Chinese prose stands beside the other languages of a text, so a translation
    would repeat it. A Chinese title or a short quotation inside a text in another language is not enough."""
    cleaned = _ASCII_URL_RE.sub(" ", _CODE_FENCE_RE.sub(" ", text))
    # Readings in brackets and quoted words, as in 「拏乙晏（나을안）」, do not decide a sentence's language.
    cleaned = _BRACKETS_RE.sub(" ", _INLINE_CODE_RE.sub(" ", cleaned))

    kana = {ch for ch in cleaned if _is_kana(ch) and ch not in "・ー"}
    # A lone の is decoration in Chinese; beside other kana it is Japanese.
    japanese = bool(kana - {"の"})
    korean = any(map(_is_hangul, cleaned))

    def weigh(part: str) -> tuple[int, int, float]:
        han = sum(map(_is_han, part))
        other = sum(1 for ch in part if _is_hangul(ch) or (japanese and ch in kana))
        # About three and a half letters of an alphabet say as much as one Han character.
        letters = sum(1 for ch in part if ch.isalpha() and not (_is_han(ch) or _is_kana(ch) or _is_hangul(ch))) / 3.5
        return han, other, letters

    chinese = 0.0
    prose = not japanese or korean
    everything = 0.0
    for part in _PART_RE.split(cleaned):
        han, other, letters = weigh(part)
        everything += han + other + letters
        if han >= 2 and other == 0 and han >= letters:
            chinese += han
            prose = prose or bool(_CHINESE_WORD_RE.search(part))
    # A post that opens with a Chinese paragraph needs a smaller share, as the others follow it.
    han, other, letters = weigh(next((line for line in cleaned.splitlines() if line.strip()), ""))
    opens = han >= 10 and other == 0 and han >= letters
    return prose and chinese > 0 and chinese >= (0.08 if opens else 0.15) * everything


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
