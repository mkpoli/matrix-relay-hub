"""Collapse announcements in several languages (ZH/KR/JA/EN, with or without VI) to Chinese only for QQ."""

from __future__ import annotations

import re

from .translate import _CODE_FENCE_RE, _INLINE_CODE_RE, _URL_RE, _is_han, _is_hangul, _is_kana

_BLANK_LINE_RE = re.compile(r"\r?\n[ \t]*\r?\n")
_LATIN_WORD_RE = re.compile(r"[A-Za-z]{2,}")
_EN_FUNCTION_WORD_RE = re.compile(
    r"\b(?:the|and|for|with|from|into|that|this|are|has|have|was|were|now|not|all|its|can|will)\b",
    re.IGNORECASE,
)
_REQUIRED_LANGS = frozenset({"zh", "ko", "ja", "en"})
_VIETNAMESE_RE = re.compile("[ăđơưĂĐƠƯ\u1ea0-\u1ef9]")
_VIETNAMESE_TONE_RE = re.compile("[ăđơưĂĐƠƯ\u1ea0-\u1ef9àáâãèéêìíòóôõùúý]")
_SENTENCE_RE = re.compile(r"(?<=[。！？\n])|(?<=[!?])(?![A-Za-z0-9/=&%!?])|(?<=\.)(?=\s)")
# A part shorter than this is an example or a quotation, no version of the whole post.
_VERSION_MIN = 20
_DECORATION_CHARS = frozenset(" \t\r\n·•|/-–—()[]<>")
# Punctuation / iteration marks inside the Hiragana/Katakana Unicode blocks that
# frequently appear inside Chinese or Korean Hanja prose (e.g. "略字・簡化字").
_NON_LETTER_KANA = frozenset("\u309d\u309e\u30fb\u30fc\u30fd\u30fe")


def _is_emoji_or_modifier(ch: str) -> bool:
    code = ord(ch)
    if code in (0xFE0E, 0xFE0F, 0x200D, 0x2B50, 0x2B55):
        return True
    return (
        0x1F300 <= code <= 0x1FAFF
        or 0x2600 <= code <= 0x27BF
        or 0x2300 <= code <= 0x23FF
    )


def _is_url_or_emoji_only_line(line: str) -> bool:
    """Return True when a line consists solely of URLs, emoji, and/or punctuation."""
    stripped = line.strip()
    if not stripped:
        return True
    without_urls = _URL_RE.sub("", stripped)
    return all(
        ch in _DECORATION_CHARS or _is_emoji_or_modifier(ch)
        for ch in without_urls
    )


def _is_url_or_emoji_only_block(block: str) -> bool:
    lines = [line for line in block.splitlines() if line.strip()]
    return bool(lines) and all(_is_url_or_emoji_only_line(line) for line in lines)


def _extract_trailing_emoji(text: str) -> str:
    """Return a trailing emoji token sequence (e.g. '✨' or '✴️') if present."""
    stripped = text.rstrip()
    if not stripped:
        return ""
    idx = len(stripped)
    found_emoji = False
    while idx > 0:
        ch = stripped[idx - 1]
        if _is_emoji_or_modifier(ch):
            found_emoji = True
            idx -= 1
        elif ch.isspace() and found_emoji:
            # Stop if preceded by non-emoji text; include space only between two emoji.
            prev = idx - 2
            while prev >= 0 and stripped[prev].isspace():
                prev -= 1
            if prev >= 0 and _is_emoji_or_modifier(stripped[prev]):
                idx -= 1
            else:
                break
        else:
            break
    if not found_emoji:
        return ""
    # Only treat as a standalone trailing emoji if preceded by whitespace or punctuation/CJK
    # (never split mid-emoji).
    return stripped[idx:].strip()


def _classify_block(block: str) -> str | None:
    """Classify a prose block as 'zh', 'ko', 'ja', 'vi', 'en', or None."""
    cleaned = _URL_RE.sub(" ", block)
    cleaned = _CODE_FENCE_RE.sub(" ", cleaned)
    cleaned = _INLINE_CODE_RE.sub(" ", cleaned).strip()
    if not cleaned:
        return None

    han = 0
    kana = 0
    non_no_kana = 0
    hangul = 0
    latin = 0
    for ch in cleaned:
        if _is_han(ch):
            han += 1
        elif _is_kana(ch) and ch not in _NON_LETTER_KANA:
            kana += 1
            if ch != "の":
                non_no_kana += 1
        elif _is_hangul(ch):
            hangul += 1
        elif ("A" <= ch <= "Z") or ("a" <= ch <= "z"):
            latin += 1

    total_letters = han + kana + hangul + latin
    if total_letters == 0:
        return None
    kana_ratio = kana / total_letters

    if hangul >= 2 and hangul > non_no_kana * 2:
        return "ko"
    if kana >= 2 and non_no_kana >= 1 and kana > hangul * 2 and kana_ratio >= 0.15:
        return "ja"

    if latin >= 6 and hangul <= 1 and kana_ratio < 0.15 and han < latin and _VIETNAMESE_RE.search(cleaned) and len(_VIETNAMESE_TONE_RE.findall(cleaned)) >= 2:
        return "vi"

    latin_words = len(_LATIN_WORD_RE.findall(cleaned))
    en_function_words = len(_EN_FUNCTION_WORD_RE.findall(cleaned))
    if (
        latin >= 10
        and latin_words >= 3
        and hangul <= 1
        and kana_ratio < 0.15
        and (
            han == 0
            or han / (han + latin) < 0.20
            or (latin > han and en_function_words >= 2)
            or en_function_words >= 3
        )
    ):
        return "en"
    if (
        han >= 3
        and hangul <= 1
        and (non_no_kana <= 1 or kana_ratio < 0.15)
        and (latin == 0 or han / (han + latin) >= 0.25)
    ):
        return "zh"
    return None


def _peel_trailing_url_lines(block: str) -> tuple[str, list[str]]:
    """Split trailing URL/emoji-only lines off the end of a multi-line block."""
    lines = block.splitlines()
    trailing: list[str] = []
    while len(lines) > 1 and _is_url_or_emoji_only_line(lines[-1]):
        line = lines.pop().strip()
        if line:
            trailing.append(line)
    trailing.reverse()
    return "\n".join(lines).strip(), trailing


def _is_shared_footer_block(block: str) -> bool:
    """Return True for a shared citation/source/URL footer after a 4-language broadcast."""
    return bool(_URL_RE.search(block) or " · " in block)


def _try_extract(blocks: list[str], full_text: str, *, joiner: str) -> str | None:
    """If blocks form a 4-language (ZH/KR/JA/EN) broadcast, return the Chinese portion."""
    content = list(blocks)
    trailing_blocks: list[str] = []
    while content and _is_url_or_emoji_only_block(content[-1]):
        trailing_blocks.append(content.pop())
    trailing_blocks.reverse()

    if len(content) < 4:
        return None

    # Peel standalone trailing URL/emoji lines off the final block (e.g. EN + \nURL).
    last_body, last_trailing_lines = _peel_trailing_url_lines(content[-1])
    if last_trailing_lines:
        content[-1] = last_body
        trailing_blocks = [*last_trailing_lines, *trailing_blocks]

    def _group_runs(items: list[str]) -> dict[str, list[str]] | None:
        runs: list[tuple[str, list[str]]] = []
        seen: set[str] = set()
        for item in items:
            lang = _classify_block(item)
            if lang is None:
                return None
            if runs and runs[-1][0] == lang:
                runs[-1][1].append(item)
            else:
                if lang in seen:
                    return None
                seen.add(lang)
                runs.append((lang, [item]))
        if frozenset(seen) - {"vi"} != _REQUIRED_LANGS:
            return None
        if any(len(items_for_lang) > 2 for _, items_for_lang in runs):
            return None
        return dict(runs)

    shared_footer: str | None = None
    grouped: dict[str, list[str]] | None = None
    if len(content) >= 5 and _is_shared_footer_block(content[-1]):
        candidate_footer = content[-1].strip()
        grouped = _group_runs(content[:-1])
        if grouped is not None:
            shared_footer = candidate_footer
    if grouped is None:
        grouped = _group_runs(content)

    if grouped is None:
        return None

    zh = joiner.join(part.strip() for part in grouped["zh"])

    # Preserve a shared attribution/citation footer block (e.g. "漢字吧《…》 · …").
    parts = [zh]
    if shared_footer:
        parts.append(shared_footer)

    # Preserve shared trailing URL lines not already present in the kept text.
    kept_urls = set(_URL_RE.findall("\n".join(parts)))
    extra_lines: list[str] = []
    for tail in trailing_blocks:
        for line in tail.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            line_urls = _URL_RE.findall(stripped)
            if line_urls and any(u not in kept_urls for u in line_urls):
                extra_lines.append(stripped)
                kept_urls.update(line_urls)

    result = "\n\n".join(parts)
    if extra_lines:
        result = "\n".join([result, *extra_lines])

    # Preserve a trailing model/bot emoji (e.g. ✨, ✴️, 🌀, 🐳) from the original broadcast.
    tail_emoji = _extract_trailing_emoji(full_text)
    if tail_emoji and not result.rstrip().endswith(tail_emoji):
        result = f"{result.rstrip()} {tail_emoji}"

    return result


def languages(text: str) -> list[tuple[str, str]]:
    """The parts of a text in order, each with its language. What tells no language goes with the part before it."""
    parts: list[tuple[str, str]] = []
    for piece in _SENTENCE_RE.split(text):
        lang = _classify_block(piece) if piece.strip() else None
        if parts and lang in (None, parts[-1][0]):
            parts[-1] = (parts[-1][0], parts[-1][1] + piece)
        elif lang:
            parts.append((lang, piece))
    return [(lang, part.strip()) for lang, part in parts]


def chinese_of_a_bot_post(text: str) -> str | None:
    """The Chinese text that opens a bot's post when the same is said after it in two or more languages,
    each once, also without a line break between them."""
    parts = languages(text)
    langs = [lang for lang, _ in parts]
    versions = len(langs) >= 3 and len(set(langs)) == len(langs) and all(len(part) >= _VERSION_MIN for _, part in parts)
    return parts[0][1] if versions and langs[0] == "zh" else None


def has_no_chinese(text: str) -> bool:
    """Whether a text is in languages other than Chinese, apart from a name or a greeting."""
    parts = languages(text)
    chinese = "".join(part for lang, part in parts if lang == "zh")
    return bool(parts) and len(chinese) * 5 < len(text) and not re.search("[，。！？]", chinese)


def collapse_multilingual_to_chinese(text: str) -> str:
    """Return only the Chinese section when text is a 4-language (ZH/KR/JA/EN) broadcast.

    Preserves shared trailing URL lines and trailing bot/model emoji. Non-matching messages
    (single-language, bilingual, or general prose) are returned unchanged.
    """
    stripped = text.strip()
    if not stripped:
        return text

    # 1. Paragraph mode (blank-line separated blocks).
    paragraphs = [p.strip() for p in _BLANK_LINE_RE.split(stripped) if p.strip()]
    if len(paragraphs) >= 4:
        extracted = _try_extract(paragraphs, stripped, joiner="\n\n")
        if extracted is not None:
            return extracted

    # 2. Line mode (single-newline separated blocks, with optional blank line before trailing URL).
    lines = [line.strip() for line in stripped.splitlines() if line.strip()]
    if len(lines) >= 4:
        extracted = _try_extract(lines, stripped, joiner="\n")
        if extracted is not None:
            return extracted

    return text
