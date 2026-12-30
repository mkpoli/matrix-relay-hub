"""Text conversion between QQ and Matrix."""

from __future__ import annotations

import base64
import html
import json
import mimetypes
import re
from collections.abc import Sequence
from dataclasses import dataclass
from html.parser import HTMLParser
from urllib.parse import parse_qsl, unquote, urlencode, urlparse

from .faces import lookup_qq_face

SPACE_RE = re.compile(r"[ \t]*")
BRACKETED_FACE_RE = re.compile(r"(?<!\[)(?<!\\)\[([^\[\]\n]{1,16})\](?!\]|\()")
_FENCE_OPEN_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})([^\n]*)$")
_BACKTICK_RUN_RE = re.compile(r"`+")
_BLANK_LINE_RE = re.compile(r"\r?\n[ \t]*\r?\n")
FACE_RE = re.compile(r'<faceType=(\d+),faceId="([^"]*)"?,ext="([^"]*)"\s*/?>')
TOKEN_RE = re.compile(
    r'<faceType=(?P<ftype>\d+),faceId="(?P<face_id>[^"]*)"?,ext="(?P<ext>[^"]*)"\s*/?>'
    r"|<@(?P<mention>[^>]+)>"
)

# faceType 1 and 3 are the small yellow faces. faceType 6 is a sticker: its
# faceId is always 0 and the picture arrives in the message's attachments.
STICKER_FACE_TYPE = "6"

# QQ face ids name the system emoji; qzoneCode is 100 + the id, except that
# 微笑 and 惊讶 swapped places in the two lists. Map the common ones to emoji.
FACE_CODE_EMOJI = {
    100: "😊", 101: "😒", 102: "😍", 103: "😳", 104: "😎", 105: "😭",
    106: "😊", 107: "🤐", 108: "😴", 109: "😭", 110: "😅", 111: "😡",
    112: "😜", 113: "😁", 114: "😲", 115: "😞", 116: "😎", 117: "😓",
    118: "😫", 119: "🤮", 120: "🤭", 121: "😊", 122: "🙄", 123: "😤",
    124: "😋", 125: "😪", 126: "😱", 127: "😓", 128: "😄", 129: "😌",
    130: "💪", 131: "🤬", 132: "❓", 133: "🤫", 134: "😵", 135: "😖",
    136: "😔", 137: "💀", 138: "🔨", 139: "👋", 140: "😅",
}

FACE_ID_ALIAS = {0: 114, 14: 100}


def _face_code(face_id: int) -> int | None:
    if face_id in FACE_ID_ALIAS:
        return FACE_ID_ALIAS[face_id]
    code = 100 + face_id
    return code if 100 <= code <= 140 else None


def _face_label(ext: str) -> str:
    if not ext:
        return ""
    try:
        padded = ext + "=" * (-len(ext) % 4)
        data = json.loads(base64.b64decode(padded).decode("utf-8"))
    except Exception:
        return ""
    text = data.get("text") if isinstance(data, dict) else None
    return str(text) if text else ""


def _face_plain(face_type: str, face_id: str, ext: str) -> str:
    label = _face_label(ext)
    if label:
        # QQ sometimes supplies the name already bracketed; keep one pair.
        return label if label.startswith("[") and label.endswith("]") else f"[{label}]"
    if face_type == STICKER_FACE_TYPE:
        return "[表情]"
    try:
        number = int(face_id)
    except (TypeError, ValueError):
        return "[表情]"
    code = _face_code(number)
    return FACE_CODE_EMOJI.get(code, "[表情]") if code else "[表情]"


@dataclass(frozen=True)
class QQFace:
    face_id: int
    label: str


def extract_qq_faces(
    content: str,
    mentions: list[dict] | None = None,
    *,
    sticker_image: bool = False,
) -> tuple[list[QQFace], bool]:
    """Extract unique system QQ faces and whether the message contains only those faces.

    Forwarded chat records return `([], False)` so quoted faces stay inline without
    emitting extra stickers. Bot mentions stripped during rendering are ignored.
    """
    text = content or ""
    if "<faceType=" not in text:
        return [], False
    if split_forwarded(text, mentions) is not None:
        return [], False
    _, bots = _mention_names(mentions)
    faces: list[QQFace] = []
    seen: set[int] = set()
    has_non_face = False
    position = 0
    for match in TOKEN_RE.finditer(text):
        if text[position : match.start()].strip():
            has_non_face = True
        if match.group("mention") is not None:
            openid = match.group("mention")
            if openid.lower() in bots:
                position = SPACE_RE.match(text, match.end()).end()
                continue
            has_non_face = True
        else:
            face_type = match.group("ftype") or ""
            face_id = match.group("face_id") or ""
            ext = match.group("ext") or ""
            if face_type == STICKER_FACE_TYPE:
                if not sticker_image:
                    has_non_face = True
            else:
                try:
                    fid = int(face_id)
                except (TypeError, ValueError):
                    has_non_face = True
                else:
                    if fid not in seen:
                        seen.add(fid)
                        faces.append(QQFace(fid, _face_plain(face_type, face_id, ext)))
        position = match.end()
    if text[position:].strip():
        has_non_face = True
    return faces, bool(faces) and not has_non_face


def _append_inline_code_spans(
    text: str, seg_start: int, seg_end: int, spans: list[tuple[int, int]]
) -> None:
    """Append sorted, non-overlapping inline backtick code spans in `text[seg_start:seg_end]`."""
    if "`" not in text[seg_start:seg_end]:
        return
    # CommonMark inline code spans cannot cross blank lines.
    para_start = seg_start
    for blank in _BLANK_LINE_RE.finditer(text, seg_start, seg_end):
        _append_paragraph_code_spans(text, para_start, blank.start(), spans)
        para_start = blank.end()
    _append_paragraph_code_spans(text, para_start, seg_end, spans)


def _append_paragraph_code_spans(
    text: str, start: int, end: int, spans: list[tuple[int, int]]
) -> None:
    if "`" not in text[start:end]:
        return
    runs = [(m.start(), m.end()) for m in _BACKTICK_RUN_RE.finditer(text, start, end)]
    if len(runs) < 2:
        return
    by_len: dict[int, list[int]] = {}
    for idx, (r_start, r_end) in enumerate(runs):
        by_len.setdefault(r_end - r_start, []).append(idx)
    pos_by_len: dict[int, int] = {length: 0 for length in by_len}
    idx = 0
    while idx < len(runs):
        r_start, r_end = runs[idx]
        length = r_end - r_start
        indices = by_len[length]
        pos = pos_by_len[length]
        while pos < len(indices) and indices[pos] <= idx:
            pos += 1
        pos_by_len[length] = pos
        if pos < len(indices):
            close_idx = indices[pos]
            spans.append((r_start, runs[close_idx][1]))
            idx = close_idx + 1
        else:
            idx += 1


def _markdown_code_spans(text: str) -> list[tuple[int, int]]:
    """Return sorted, non-overlapping `(start, end)` ranges of Markdown fenced blocks and inline code."""
    if "`" not in text and "~" not in text:
        return []
    spans: list[tuple[int, int]] = []
    pos = 0
    seg_start = 0
    length = len(text)
    while pos < length:
        nl = text.find("\n", pos)
        line_end = length if nl == -1 else nl
        next_pos = length if nl == -1 else nl + 1
        line = text[pos:line_end].rstrip("\r")
        opener = _FENCE_OPEN_RE.match(line)
        if opener is not None:
            fence = opener.group(1)
            info = opener.group(2)
            fence_char = fence[0]
            fence_len = len(fence)
            # CommonMark: backtick fence info strings cannot contain backticks.
            if fence_char != "`" or "`" not in info:
                if seg_start < pos:
                    _append_inline_code_spans(text, seg_start, pos, spans)
                block_start = pos
                scan = next_pos
                block_end = length
                while scan < length:
                    c_nl = text.find("\n", scan)
                    c_end = length if c_nl == -1 else c_nl
                    c_next = length if c_nl == -1 else c_nl + 1
                    c_line = text[scan:c_end].rstrip("\r")
                    stripped = c_line.lstrip(" ")
                    indent = len(c_line) - len(stripped)
                    if indent <= 3 and stripped.startswith(fence_char * fence_len):
                        rest = stripped.lstrip(fence_char)
                        if not rest.strip(" \t"):
                            block_end = c_next
                            scan = c_next
                            break
                    scan = c_next
                spans.append((block_start, block_end))
                pos = scan
                seg_start = scan
                continue
        pos = next_pos
    if seg_start < length:
        _append_inline_code_spans(text, seg_start, length, spans)
    return spans


def extract_bracketed_qq_faces(text: str) -> tuple[list[QQFace], bool]:
    """Extract unique known QQ faces written as `[name]` and whether the text contains only them.

    Unknown bracketed tokens such as `[图片]` or `[1]`, Markdown links `[OK](url)`,
    escaped brackets `\\[微笑]`, double-bracketed syntax `[[微笑]]`, and inline/fenced
    code spans are treated as ordinary non-face text.
    """
    if not text or "[" not in text:
        return [], False
    code_spans = _markdown_code_spans(text)
    faces: list[QQFace] = []
    seen: set[int] = set()
    has_non_face = False
    position = 0
    span_idx = 0
    span_count = len(code_spans)
    for match in BRACKETED_FACE_RE.finditer(text):
        m_start = match.start()
        m_end = match.end()
        while span_idx < span_count and code_spans[span_idx][1] <= m_start:
            span_idx += 1
        if span_idx < span_count and code_spans[span_idx][0] < m_end:
            continue
        found = lookup_qq_face(match.group(1))
        if found is None:
            continue
        if text[position : m_start].strip():
            has_non_face = True
        face_id, canonical = found
        if face_id not in seen:
            seen.add(face_id)
            faces.append(QQFace(face_id, f"[{canonical}]"))
        position = m_end
    if not faces:
        return [], False
    if text[position:].strip():
        has_non_face = True
    return faces, not has_non_face


def extract_face_ids(content: str) -> list[int]:
    """Ids of the small faces that have a picture in the face mirror.

    Sticker ids are left out: faceType 6 always reports 0, so the mirror's
    face 0 would replace every sticker with the same wrong picture.
    """
    ids: list[int] = []
    for match in FACE_RE.finditer(content or ""):
        if match.group(1) == STICKER_FACE_TYPE:
            continue
        try:
            ids.append(int(match.group(2)))
        except (TypeError, ValueError):
            continue
    return ids


def sticker_labels(content: str) -> str:
    """Readable labels for the faceType 6 stickers in a message."""
    labels: list[str] = []
    for match in FACE_RE.finditer(content or ""):
        if match.group(1) != STICKER_FACE_TYPE:
            continue
        label = _face_plain(
            match.group(1), match.group(2) or "", match.group(3) or ""
        )
        if label:
            labels.append(label)
    return " ".join(labels)


def replace_faces(content: str) -> str:
    """Turn QQ face markup into an emoji or a readable label."""
    return FACE_RE.sub(
        lambda match: _face_plain(
            match.group(1), match.group(2) or "", match.group(3) or ""
        ),
        content or "",
    )


def _escape(text: str) -> str:
    return html.escape(text, quote=False).replace("\n", "<br/>")


def _mention_names(mentions: list[dict] | None) -> tuple[dict[str, str], set[str]]:
    """Names by openid, and the openids of bots. A QQ reply to a relayed message @-mentions the
    bridge's own bot; QQ marks it with `is_you` or `bot`
    (https://github.com/tencent-connect/openclaw-qqbot src/types.ts, read 2026-11-24). No bot can
    be reached from Matrix, so their mentions are left out."""
    names: dict[str, str] = {}
    bots: set[str] = set()
    for mention in mentions or []:
        name = mention.get("username") or mention.get("nickname") or ""
        for key in ("id", "member_openid", "user_openid"):
            value = mention.get(key)
            if value:
                names[str(value).lower()] = name
                if mention.get("is_you") or mention.get("bot"):
                    bots.add(str(value).lower())
    return names, bots


_FORWARD_HEADER_RE = re.compile(r"\[([^\[\]\n]{1,60}聊天记录)\]$")
_MENTION_RE = re.compile(r"<@[^>\s]+>")
_FORWARD_ITEM_RE = re.compile(r"^===\s*消息\s*(\d+)\s*===$")
_FORWARD_FIELD_RE = re.compile(r"^\[(消息内容|发送者|时间|消息类型|卡片消息)\]\s?(.*)$")
_FORWARD_ATTACHMENT_RE = re.compile(r"^\[附件\d+\]\s*(.+)$")
_FORWARD_RELATED_HEADER_RE = re.compile(r"^\[关联消息\]$")
_FORWARD_RELATED_ITEM_RE = re.compile(r"^---\s*第\d+条\s*---$")
_FORWARD_RELATED_FIELD_RE = re.compile(r"^\[(消息内容|消息类型|发送者|时间|附件\d+)\]\s?(.*)$")
_FORWARD_ATT_URL_RE = re.compile(r"(?:^|\s)URL:(https://\S+)", re.IGNORECASE)
_FORWARD_ATT_KIND_RE = re.compile(r"(?:^|\s)类型:(\S+)")
_FORWARD_ATT_NAME_RE = re.compile(r"(?:^|\s)文件名:(.+?)(?=\s+(?:尺寸|大小|URL):|$)", re.IGNORECASE)
_FORWARD_ATT_DIM_RE = re.compile(r"(?:^|\s)尺寸:(\d+)x(\d+)", re.IGNORECASE)

_TRUSTED_QQ_MEDIA_DOMAINS = (
    "nt.qq.com.cn",
    "nt.qq.com",
    "qpic.cn",
)
_TRUSTED_QQ_AVATAR_DOMAINS = (
    "qlogo.cn",
    "gtimg.cn",
    "qpic.cn",
    "nt.qq.com.cn",
    "nt.qq.com",
)
_VOLATILE_URL_PARAMS = frozenset({"rkey", "sig", "token", "auth_token", "t", "ts"})
MAX_FORWARDED_ATTACHMENTS = 16


@dataclass(frozen=True)
class ForwardedAttachment:
    kind: str
    filename: str
    url: str
    content_type: str
    width: int | None = None
    height: int | None = None


# Sender, content, time, attachments and the messages it quotes.
ForwardedEntry = tuple[str, str, str, tuple[ForwardedAttachment, ...], tuple[str, ...]]


def _is_trusted_https_domain(url: str, domains: tuple[str, ...]) -> bool:
    try:
        parsed = urlparse(url)
        port = parsed.port
    except ValueError:
        return False
    if parsed.scheme != "https" or parsed.username or parsed.password:
        return False
    if port not in (None, 443):
        return False
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host:
        return False
    return any(host == domain or host.endswith("." + domain) for domain in domains)


def is_trusted_qq_media_url(url: str) -> bool:
    """Return True only for HTTPS URLs hosted on Tencent QQ's media domains."""
    return _is_trusted_https_domain(url, _TRUSTED_QQ_MEDIA_DOMAINS)


def is_trusted_qq_avatar_url(url: str) -> bool:
    """Return True only for HTTPS URLs hosted on Tencent QQ's avatar/media domains."""
    return _is_trusted_https_domain(url, _TRUSTED_QQ_AVATAR_DOMAINS)


def normalize_media_url_key(url: str) -> str:
    """Return a stable comparison key for a QQ media URL, ignoring volatile tokens like `rkey`."""
    try:
        parsed = urlparse(url)
    except ValueError:
        return url
    stable_params = sorted(
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=True)
        if k.lower() not in _VOLATILE_URL_PARAMS
    )
    query = urlencode(stable_params)
    return f"{parsed.scheme.lower()}://{(parsed.hostname or '').lower()}{parsed.path}?{query}"


def _guess_forwarded_mime(kind: str, filename: str) -> str:
    guessed, _ = mimetypes.guess_type(filename)
    if kind == "动图":
        return guessed if guessed and guessed.startswith("image/") else "image/gif"
    if kind == "图片":
        return guessed if guessed and guessed.startswith("image/") else "image/jpeg"
    if kind == "视频":
        return guessed if guessed and guessed.startswith("video/") else "video/mp4"
    if kind == "语音":
        return guessed if guessed and guessed.startswith("audio/") else "audio/mpeg"
    return guessed or "application/octet-stream"


def _parse_forwarded_attachment(body: str) -> ForwardedAttachment | None:
    url_match = _FORWARD_ATT_URL_RE.search(body)
    kind_match = _FORWARD_ATT_KIND_RE.search(body)
    name_match = _FORWARD_ATT_NAME_RE.search(body)
    if not url_match and not kind_match and not name_match:
        return None
    url = url_match.group(1).strip() if url_match else ""
    kind = kind_match.group(1).strip() if kind_match else "文件"
    filename = name_match.group(1).strip() if name_match else "file"
    dim_match = _FORWARD_ATT_DIM_RE.search(body)
    width: int | None = None
    height: int | None = None
    if dim_match:
        try:
            w = int(dim_match.group(1))
            h = int(dim_match.group(2))
            if 0 < w <= 100_000 and 0 < h <= 100_000:
                width, height = w, h
        except ValueError:
            pass
    return ForwardedAttachment(
        kind=kind,
        filename=filename,
        url=url,
        content_type=_guess_forwarded_mime(kind, filename),
        width=width,
        height=height,
    )


def _attachment_dedupe_key(att: ForwardedAttachment) -> tuple:
    return (
        att.kind,
        att.filename,
        att.width,
        att.height,
        normalize_media_url_key(att.url),
    )


def _peel_forwarded_related(block: list[str]) -> tuple[str, ...] | None:
    """Peel a trailing `[关联消息]` section from a forwarded-record item block.

    Returns a tuple of quoted content snippets if a valid `[关联消息]` tail was
    removed, or None if the block does not end with a `[关联消息]` section.
    """
    header_idx: int | None = None
    for idx in range(len(block) - 1, -1, -1):
        if _FORWARD_RELATED_HEADER_RE.match(block[idx].rstrip()):
            header_idx = idx
            break
    if header_idx is None:
        return None
    tail = block[header_idx + 1 :]
    has_item = False
    for line in tail:
        rstripped = line.rstrip()
        if not rstripped:
            continue
        if _FORWARD_RELATED_ITEM_RE.match(rstripped):
            has_item = True
            continue
        if has_item and line.startswith((" ", "\t")):
            continue
        return None
    if not has_item:
        return None

    quotes: list[str] = []
    cur_lines: list[str] | None = None

    def flush() -> None:
        nonlocal cur_lines
        if cur_lines is not None:
            joined = " ".join(" ".join(cur_lines).split())
            if joined:
                quotes.append(joined)
            cur_lines = None

    for line in tail:
        rstripped = line.rstrip()
        if not rstripped:
            continue
        if _FORWARD_RELATED_ITEM_RE.match(rstripped):
            flush()
            continue
        stripped = rstripped.lstrip()
        field_match = _FORWARD_RELATED_FIELD_RE.match(stripped)
        if field_match:
            if field_match.group(1) == "消息内容":
                flush()
                cur_lines = [field_match.group(2)]
            else:
                flush()
        elif cur_lines is not None:
            cur_lines.append(stripped)
    flush()

    del block[header_idx:]
    while block and not block[-1].strip():
        block.pop()
    return tuple(quotes)


def _parse_forwarded_record(
    text: str,
) -> tuple[str, list[ForwardedEntry]] | None:
    """Parse QQ Bot API's flattened merged-forward text into `(header, entries)`.

    Each entry is `(sender, content, time, attachments, related_quotes)`. Returns None
    if `text` does not match QQ's `[...聊天记录]` / `=== 消息 N ===` layout.
    """
    lines = text.replace("\r\n", "\n").strip().split("\n")
    if len(lines) < 3:
        return None
    header_match = _FORWARD_HEADER_RE.fullmatch(lines[0].strip())
    if not header_match:
        return None
    header = header_match.group(1)

    blocks: list[tuple[int, list[str]]] = []
    current_num: int | None = None
    current: list[str] | None = None
    for line in lines[1:]:
        stripped = line.strip()
        item_match = _FORWARD_ITEM_RE.match(stripped)
        if item_match:
            if current is not None and current_num is not None:
                blocks.append((current_num, current))
            current_num = int(item_match.group(1))
            current = []
        elif current is None:
            if stripped:
                return None
        else:
            current.append(line)
    if current is not None and current_num is not None:
        blocks.append((current_num, current))
    if not blocks:
        return None

    # Require strict 1..N numbering so nested forwards or literal markers in content
    # bail out safely instead of splitting or misattributing messages.
    if [num for num, _ in blocks] != list(range(1, len(blocks) + 1)):
        return None

    entries: list[ForwardedEntry] = []
    for _, raw_block in blocks:
        block = list(raw_block)
        while block and not block[-1].strip():
            block.pop()
        while block and not block[0].strip():
            block.pop(0)
        if not block:
            return None

        sender = ""
        timestamp = ""
        tail_attachments: list[ForwardedAttachment] = []
        related_quotes: tuple[str, ...] = ()
        related_peeled = False
        # Peel trailing metadata lines ([关联消息], [附件N], [发送者], [时间]) from the bottom
        # first so literal `[发送者] ...` or `[关联消息]` lines inside `[消息内容]` stay intact.
        while block:
            if not related_peeled and not sender:
                peeled = _peel_forwarded_related(block)
                if peeled is not None:
                    related_quotes = peeled
                    related_peeled = True
                    continue
            att_match = _FORWARD_ATTACHMENT_RE.match(block[-1])
            if att_match:
                parsed_att = _parse_forwarded_attachment(att_match.group(1))
                if parsed_att is None:
                    break
                tail_attachments.append(parsed_att)
                block.pop()
                continue
            tail_match = _FORWARD_FIELD_RE.match(block[-1])
            if not tail_match:
                break
            tag, value = tail_match.group(1), tail_match.group(2).strip()
            if tag == "发送者" and not sender:
                sender = value
                block.pop()
            elif tag == "时间" and not timestamp:
                timestamp = value
                block.pop()
            elif tag in ("消息类型", "卡片消息") and not sender:
                block.pop()
            else:
                break
        tail_attachments.reverse()

        # Also support leading [发送者]/[时间] before [消息内容].
        while block:
            head_match = _FORWARD_FIELD_RE.match(block[0])
            if not head_match:
                break
            tag, value = head_match.group(1), head_match.group(2).strip()
            if tag == "发送者" and not sender:
                sender = value
                block.pop(0)
            elif tag == "时间" and not timestamp:
                timestamp = value
                block.pop(0)
            else:
                break

        if not sender:
            return None

        if block:
            content_match = _FORWARD_FIELD_RE.match(block[0])
            if not content_match or content_match.group(1) != "消息内容":
                return None
            content_lines = [content_match.group(2), *block[1:]]
            content = "\n".join(content_lines).strip()
        else:
            content = ""

        entries.append((sender, content, timestamp, tuple(tail_attachments), related_quotes))

    # QQ Bot API sometimes flattens a merged forward twice ([1..k, 1..k]),
    # issuing fresh volatile `rkey` tokens on the second copy's attachment URLs.
    if len(entries) >= 2 and len(entries) % 2 == 0:
        half = len(entries) // 2
        keys = [
            (sender, content, timestamp, tuple(_attachment_dedupe_key(a) for a in atts), related)
            for sender, content, timestamp, atts, related in entries
        ]
        if keys[:half] == keys[half:]:
            entries = entries[:half]
    return header, entries


def split_forwarded(
    text: str, mentions: list[dict] | None = None, *, certain: bool = False
) -> tuple[str, str, list[ForwardedEntry] | None, str] | None:
    """Split a QQ message at a forwarded record: `(own words before it, title, entries, record)`.

    `entries` is None for a record in a shape this parser does not know. Without `certain`, which
    says that QQ itself calls the message a record, its first line and first item must be there.
    """
    lines = (text or "").replace("\r\n", "\n").split("\n")
    for index, line in enumerate(lines):
        match = _FORWARD_HEADER_RE.search(line.strip())
        if not match:
            continue
        own, header = line.strip()[: match.start()], match.group(0)
        following = next((rest.strip() for rest in lines[index + 1 :] if rest.strip()), "")
        if _FORWARD_ITEM_RE.match(following) or (certain and not _MENTION_RE.sub("", own).strip()):
            record = "\n".join([header, *lines[index + 1 :]])
            parsed = _parse_forwarded_record(record)
            return (
                "\n".join([*lines[:index], own]).strip(),
                match.group(1),
                parsed[1] if parsed else None,
                "\n".join(lines[index + 1 :]).strip(),
            )
    return ("", "聊天记录", None, text.strip()) if certain and text.strip() else None


def extract_forwarded_attachments(
    content: str, mentions: list[dict] | None = None
) -> list[dict]:
    """Extract deduplicated, trusted QQ media attachments from a forwarded chat record."""
    forwarded = split_forwarded(content, mentions)
    if forwarded is None or forwarded[2] is None:
        return []
    entries = forwarded[2]
    result: list[dict] = []
    seen: set[str] = set()
    for _, _, _, atts, _ in entries:
        for att in atts:
            if not is_trusted_qq_media_url(att.url):
                continue
            key = normalize_media_url_key(att.url)
            if key in seen:
                continue
            seen.add(key)
            item: dict = {
                "url": att.url,
                "filename": att.filename,
                "content_type": att.content_type,
                "trusted_qq_media": True,
            }
            if att.width:
                item["width"] = att.width
            if att.height:
                item["height"] = att.height
            result.append(item)
            if len(result) >= MAX_FORWARDED_ATTACHMENTS:
                return result
    return result


@dataclass(frozen=True)
class MentionTarget:
    """A Matrix room member that a plain-text `@name` in QQ can resolve to."""

    name: str
    mxid: str
    display_name: str = ""
    priority: int = 0
    last_active: float = 0.0


_MENTION_PREFIX_PUNCT = "(（[【{「『<《,，、:：;；!！?？。…·—–~"
_URL_SPAN_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_BRIDGE_SUFFIX_RE = re.compile(
    r"\s+\((?:Discord|Telegram|IRC|WeCom|QQ|Matrix|Bridge|bot)\)$",
    re.IGNORECASE,
)


def strip_bridge_suffix(name: str) -> str:
    """Drop a trailing bridge-network suffix such as ` (Discord)` from a Matrix display name."""
    return _BRIDGE_SUFFIX_RE.sub("", name).strip()


def has_plain_at_mention(content: str) -> bool:
    """Return True if `content` contains `@` or `＠` outside QQ `<@...>` / `<faceType=...>` tokens."""
    if not content or ("@" not in content and "＠" not in content):
        return False
    stripped = TOKEN_RE.sub("", content)
    return "@" in stripped or "＠" in stripped


def _is_mention_prefix_boundary(prev: str) -> bool:
    return (
        prev.isspace()
        or prev in _MENTION_PREFIX_PUNCT
        or (not prev.isascii() and prev.isalnum())
    )


def _prepare_mention_targets(
    targets: Sequence[MentionTarget] | None,
) -> list[tuple[MentionTarget, str]]:
    if not targets:
        return []
    prepared: list[tuple[MentionTarget, str]] = []
    for target in targets:
        name = target.name.strip()
        if not name or not target.mxid:
            continue
        if len(name) == 1 and name.isascii():
            continue
        normalized = (
            target
            if name == target.name
            else MentionTarget(
                name=name,
                mxid=target.mxid,
                display_name=target.display_name,
                priority=target.priority,
                last_active=target.last_active,
            )
        )
        prepared.append((normalized, name.casefold()))
    prepared.sort(
        key=lambda item: (
            -len(item[1]),
            item[0].priority,
            -item[0].last_active,
            item[0].mxid,
        )
    )
    return prepared


def _render_plain_segment(
    segment: str,
    prepared_targets: list[tuple[MentionTarget, str]],
    resolved_mentions: list[str],
) -> tuple[str, str]:
    if not segment or not prepared_targets or ("@" not in segment and "＠" not in segment):
        return segment, _escape(segment)
    url_spans = [(m.start(), m.end()) for m in _URL_SPAN_RE.finditer(segment)]
    plain_parts: list[str] = []
    html_parts: list[str] = []
    cursor = 0
    pos = 0
    length = len(segment)
    while pos < length:
        ch = segment[pos]
        if ch not in ("@", "＠"):
            pos += 1
            continue
        if any(start <= pos < end for start, end in url_spans):
            pos += 1
            continue
        if pos > 0 and not _is_mention_prefix_boundary(segment[pos - 1]):
            pos += 1
            continue
        after = pos + 1
        matched: tuple[MentionTarget, int] | None = None
        for target, folded_name in prepared_targets:
            end = after + len(target.name)
            if end > length:
                continue
            if segment[after:end].casefold() != folded_name:
                continue
            if end < length:
                next_ch = segment[end]
                if (
                    target.name[-1].isascii()
                    and (target.name[-1].isalnum() or target.name[-1] == "_")
                    and next_ch.isascii()
                    and (next_ch.isalnum() or next_ch == "_")
                ):
                    continue
                # Do not match `@alice` inside `@alice:elsewhere.org` or `@alice.org`.
                if (
                    next_ch in (":", ".")
                    and end + 1 < length
                    and segment[end + 1].isascii()
                    and (
                        segment[end + 1].isalnum()
                        if next_ch == ":"
                        else segment[end + 1].isalpha()
                    )
                ):
                    continue
            matched = (target, end)
            break
        if matched is None:
            pos += 1
            continue
        target, end = matched
        if pos > cursor:
            plain_parts.append(segment[cursor:pos])
            html_parts.append(_escape(segment[cursor:pos]))
        matched_text = segment[after:end]
        plain_parts.append(f"@{matched_text}")
        html_parts.append(
            f'<a href="https://matrix.to/#/{html.escape(target.mxid, quote=True)}">'
            f"@{_escape(matched_text)}</a>"
        )
        if target.mxid not in resolved_mentions:
            resolved_mentions.append(target.mxid)
        cursor = end
        pos = end
    if cursor < length:
        plain_parts.append(segment[cursor:])
        html_parts.append(_escape(segment[cursor:]))
    return "".join(plain_parts), "".join(html_parts)


def render_plain_mentions(
    text: str, mention_targets: Sequence[MentionTarget] | None
) -> tuple[str, str, list[str]]:
    """Render plain-text `@name`/`＠name` mentions in an already-rendered text chunk."""
    resolved: list[str] = []
    prepared = _prepare_mention_targets(mention_targets)
    plain, html_body = _render_plain_segment(text, prepared, resolved)
    return plain, html_body, resolved


def _render_qq_inline(
    text: str,
    names: dict[str, str],
    bots: set[str],
    domain: str,
    face_images: dict[int, str] | None = None,
    sticker_image: bool = False,
    prepared_targets: list[tuple[MentionTarget, str]] | None = None,
    resolved_mentions: list[str] | None = None,
) -> tuple[str, str]:
    body: list[str] = []
    markup: list[str] = []
    targets = prepared_targets or []
    mentions_out = resolved_mentions if resolved_mentions is not None else []
    position = 0
    for match in TOKEN_RE.finditer(text):
        seg_plain, seg_html = _render_plain_segment(
            text[position : match.start()], targets, mentions_out
        )
        body.append(seg_plain)
        markup.append(seg_html)
        if match.group("mention") is not None:
            openid = match.group("mention")
            if openid.lower() in bots:
                position = SPACE_RE.match(text, match.end()).end()
                continue
            if openid.lower() == "all":
                body.append("@全体成员")
                markup.append("<strong>@全体成员</strong>")
            else:
                name = names.get(openid.lower()) or openid[:8]
                body.append(f"@{name}")
                ghost = f"@qq_{openid.lower()}:{domain}"
                markup.append(
                    f'<a href="https://matrix.to/#/{html.escape(ghost, quote=True)}">@{_escape(name)}</a>'
                )
        else:
            face_type = match.group("ftype") or ""
            face_id = match.group("face_id") or ""
            sticker = face_type == STICKER_FACE_TYPE
            plain = (
                ""
                if sticker and sticker_image
                else _face_plain(face_type, face_id, match.group("ext") or "")
            )
            if plain:
                body.append(plain)
                mxc = None
                if face_images and not sticker:
                    try:
                        mxc = face_images.get(int(face_id))
                    except (TypeError, ValueError):
                        mxc = None
                if mxc:
                    escaped = html.escape(plain, quote=True)
                    markup.append(
                        f'<img data-mx-emoticon src="{html.escape(mxc, quote=True)}"'
                        f' alt="{escaped}" title="{escaped}" height="32" />'
                        f"{_escape(plain)}"
                    )
                else:
                    markup.append(_escape(plain))
        position = match.end()
    tail_plain, tail_html = _render_plain_segment(text[position:], targets, mentions_out)
    body.append(tail_plain)
    markup.append(tail_html)
    return "".join(body).strip(), "".join(markup).strip()


def render_qq_text_with_mentions(
    content: str,
    mentions: list[dict] | None,
    domain: str,
    face_images: dict[int, str] | None = None,
    sticker_image: bool = False,
    mention_targets: Sequence[MentionTarget] | None = None,
) -> tuple[str, str, list[str]]:
    """Return `(plain_body, html_body, resolved_mxids)` for a QQ message.

    In addition to QQ's native `<@openid>` mentions, plain-text `@name` / `＠name`
    references are matched against `mention_targets` and rendered as Matrix user pills so downstream bridges (e.g. Discord) ping them.
    """
    text = content or ""
    names, bots = _mention_names(mentions)
    resolved: list[str] = []
    prepared = _prepare_mention_targets(mention_targets)
    plain_body, html_body = _render_qq_inline(
        text,
        names,
        bots,
        domain,
        face_images,
        sticker_image,
        prepared_targets=prepared,
        resolved_mentions=resolved,
    )
    return plain_body, html_body, resolved


def render_qq_text(
    content: str,
    mentions: list[dict] | None,
    domain: str,
    face_images: dict[int, str] | None = None,
    sticker_image: bool = False,
) -> tuple[str, str]:
    """Return the plain body and the HTML body for a QQ message.

    `sticker_image` says the message carries an image attachment, which is
    how a faceType 6 sticker arrives; its markup is then dropped from the
    text because the attachment is the sticker.
    """
    plain_body, html_body, _ = render_qq_text_with_mentions(
        content, mentions, domain, face_images, sticker_image=sticker_image
    )
    return plain_body, html_body


REPLY_FALLBACK = re.compile(r"> (?:\* )?<[@!#][^\s>]+>")


def strip_reply_fallback(body: str) -> str:
    """Drop the `> <@user> ...` block Matrix clients put in front of replies. Only a block that
    opens the way the spec writes a fallback is dropped: a message that is itself a quote (a
    Markdown blockquote ends up as `> ...` lines) is kept whole."""
    lines = body.replace("\r\n", "\n").split("\n")
    if not lines or not REPLY_FALLBACK.match(lines[0].lstrip()):
        return body
    index = 0
    while index < len(lines) and lines[index].lstrip().startswith(">"):
        index += 1
    if index < len(lines) and lines[index].strip() == "":
        return "\n".join(lines[index + 1 :])
    return body


def utf16_length(text: str) -> int:
    """The text's length in UTF-16 code units, the unit Matrix bridges and Discord count."""
    return sum(2 if ord(char) > 0xFFFF else 1 for char in text)


def _prefix_within(text: str, limit: int) -> int:
    """The length of the longest prefix of `text` that is at most `limit` code units."""
    units = 0
    for index, char in enumerate(text):
        units += 2 if ord(char) > 0xFFFF else 1
        if units > limit:
            return index
    return len(text)


def chunk(text: str, limit: int = 1800) -> list[str]:
    """Split a long message on paragraph or line boundaries, each part at most `limit` code units."""
    chunks: list[str] = []
    while utf16_length(text) > limit:
        cut = _prefix_within(text, limit)
        break_at = text.rfind("\n", 0, cut)
        if break_at < cut // 2:
            break_at = text.rfind(" ", 0, cut)
        if break_at < cut // 2:
            break_at = cut
        chunks.append(text[:break_at].rstrip())
        text = text[break_at:].lstrip("\n")
    if text:
        chunks.append(text)
    return chunks


def strip_leading_mentions(text: str) -> str:
    """Drop the <@bot> prefix QQ puts in front of an @-message."""
    return re.sub(r"^(?:\s*(?:<@[^>]+>|@[^\s@]+))+\s*", "", text).strip()


def _clean_shortcode(value: object) -> str:
    if not isinstance(value, str):
        return ""
    code = " ".join(value.split()).strip(":")
    return f":{code[:64]}:" if code else ""


def format_reaction_key(
    key: object,
    *,
    content: dict | None = None,
    relates: dict | None = None,
) -> str:
    """Turn a Matrix reaction key into safe, readable text for QQ."""
    if not isinstance(key, str):
        return ""
    cleaned = " ".join(key.split())
    if not cleaned:
        return ""
    if cleaned.startswith("mxc://"):
        candidates: list[object] = []
        if isinstance(relates, dict):
            candidates.append(relates.get("shortcode"))
        if isinstance(content, dict):
            candidates.append(content.get("shortcode"))
            candidates.append(content.get("com.beeper.reaction.shortcode"))
            discord_reaction = content.get("fi.mau.discord.reaction")
            if isinstance(discord_reaction, dict):
                candidates.append(discord_reaction.get("name"))
        for candidate in candidates:
            formatted = _clean_shortcode(candidate)
            if formatted:
                return formatted
        return "[custom emoji]"
    if len(cleaned) > 100:
        return cleaned[:100] + "..."
    return cleaned


@dataclass(frozen=True)
class CustomEmoji:
    mxc: str
    shortcode: str
    animated: bool = False
    filename_stem: str = ""


_BLOCK_TAGS = frozenset(
    {"p", "div", "blockquote", "pre", "li", "h1", "h2", "h3", "h4", "h5", "h6", "tr"}
)


class _EmoticonHTMLParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.non_emoji_parts: list[str] = []
        self.face_scan_parts: list[str] = []
        self.emojis: list[CustomEmoji] = []
        self._seen_mxc: set[str] = set()
        self._mx_reply_depth = 0
        self._code_depth = 0
        self._link_stack: list[tuple[str, int]] = []
        self._last_emoji_alt: str | None = None

    def _append_break(self) -> None:
        if self.parts and not self.parts[-1].endswith("\n"):
            self.parts.append("\n")
        if self.non_emoji_parts and not self.non_emoji_parts[-1].endswith("\n"):
            self.non_emoji_parts.append("\n")
        if self.face_scan_parts and not self.face_scan_parts[-1].endswith("\n"):
            self.face_scan_parts.append("\n")
        self._last_emoji_alt = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if tag == "mx-reply":
            self._mx_reply_depth += 1
            return
        if self._mx_reply_depth:
            return
        if tag in ("code", "pre"):
            self._code_depth += 1
            if self.face_scan_parts and not self.face_scan_parts[-1].endswith("\n"):
                self.face_scan_parts.append("\n")
        attr_map = {k.lower(): v for k, v in attrs}
        if tag == "br":
            self.parts.append("\n")
            self.non_emoji_parts.append("\n")
            self.face_scan_parts.append("\n")
            self._last_emoji_alt = None
            return
        if tag in _BLOCK_TAGS:
            self._append_break()
        if tag == "a":
            href = (attr_map.get("href") or "").strip()
            self._link_stack.append((href, len(self.parts)))
        elif tag == "img":
            self._handle_img(attr_map)

    def handle_startendtag(
        self, tag: str, attrs: list[tuple[str, str | None]]
    ) -> None:
        tag = tag.lower()
        if tag == "mx-reply" or self._mx_reply_depth:
            return
        if tag == "br":
            self.parts.append("\n")
            self.non_emoji_parts.append("\n")
            self.face_scan_parts.append("\n")
            self._last_emoji_alt = None
            return
        if tag == "img":
            self._handle_img({k.lower(): v for k, v in attrs})

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag == "mx-reply":
            self._mx_reply_depth = max(0, self._mx_reply_depth - 1)
            return
        if self._mx_reply_depth:
            return
        if tag in ("code", "pre"):
            self._code_depth = max(0, self._code_depth - 1)
            if self.face_scan_parts and not self.face_scan_parts[-1].endswith("\n"):
                self.face_scan_parts.append("\n")
        if tag == "a" and self._link_stack:
            href, start_index = self._link_stack.pop()
            if href.startswith(("http://", "https://")):
                is_user_pill = href.startswith("https://matrix.to/#/") and unquote(
                    href[len("https://matrix.to/#/") :]
                ).startswith("@")
                if not is_user_pill:
                    inner = "".join(self.parts[start_index:]).strip()
                    if inner and href not in inner:
                        suffix = f" ({href})"
                        self.parts.append(suffix)
                        self.non_emoji_parts.append(suffix)
                        if not self._code_depth:
                            self.face_scan_parts.append(suffix)
            self._last_emoji_alt = None
        elif tag in _BLOCK_TAGS:
            self._append_break()

    def handle_data(self, data: str) -> None:
        if self._mx_reply_depth or not data:
            return
        text = data
        if self._last_emoji_alt and text.startswith(self._last_emoji_alt):
            # Avoid duplicating the shortcode when HTML already repeats it right after <img>.
            text = text[len(self._last_emoji_alt) :]
        self._last_emoji_alt = None
        if text:
            self.parts.append(text)
            self.non_emoji_parts.append(text)
            if not self._code_depth:
                self.face_scan_parts.append(text)

    def _handle_img(self, attrs: dict[str, str | None]) -> None:
        src = (attrs.get("src") or "").strip()
        alt = (attrs.get("alt") or "").strip()
        is_emoticon = "data-mx-emoticon" in attrs
        if is_emoticon and src.startswith("mxc://") and alt:
            animated = "data-mau-animated-emoji" in attrs
            if src not in self._seen_mxc:
                self._seen_mxc.add(src)
                self.emojis.append(
                    CustomEmoji(mxc=src, shortcode=alt, animated=animated)
                )
            self.parts.append(alt)
            # Keep a separator so adjacent fragments around an emoticon cannot merge into `[face]`.
            self.non_emoji_parts.append("\n")
            self.face_scan_parts.append("\n")
            self._last_emoji_alt = alt
            return
        if alt:
            self.parts.append(alt)
            self.non_emoji_parts.append(alt)
            if not self._code_depth:
                self.face_scan_parts.append(alt)
            self._last_emoji_alt = None


def strip_html_code_text(formatted_body: str) -> tuple[str, bool]:
    """Return `(non_code_text, had_code_text)` for Matrix HTML outside `<mx-reply>`."""
    if not formatted_body:
        return "", False
    parser = _EmoticonHTMLParser()
    parser.feed(formatted_body)
    parser.close()
    non_emoji = "".join(parser.non_emoji_parts).strip()
    face_scan = "".join(parser.face_scan_parts).strip()
    return face_scan, face_scan != non_emoji


def extract_custom_emojis_with_remainder(
    formatted_body: str,
) -> tuple[str, str, list[CustomEmoji], bool, bool]:
    """Extract Matrix custom emoticons (`<img data-mx-emoticon>`) from HTML.

    Returns `(plain_text, face_scan_text, unique_emojis, emoji_only, had_code_text)`
    while ignoring `<mx-reply>` fallback blocks and empty-alt decorative icons such as
    Discord embed author avatars.
    """
    if not formatted_body or "data-mx-emoticon" not in formatted_body.lower():
        return "", "", [], False, False
    parser = _EmoticonHTMLParser()
    parser.feed(formatted_body)
    parser.close()
    if not parser.emojis:
        return "", "", [], False, False
    text = re.sub(r"\n{3,}", "\n\n", "".join(parser.parts)).strip()
    non_emoji = "".join(parser.non_emoji_parts).strip()
    face_scan = "".join(parser.face_scan_parts).strip()
    return text, face_scan, parser.emojis, not non_emoji, face_scan != non_emoji


def extract_custom_emojis(formatted_body: str) -> tuple[str, list[CustomEmoji], bool]:
    """Extract Matrix custom emoticons (`<img data-mx-emoticon>`) from HTML.

    Returns `(plain_text, unique_emojis, emoji_only)` while ignoring `<mx-reply>`
    fallback blocks and empty-alt decorative icons such as Discord embed author
    avatars.
    """
    text, _, emojis, emoji_only, _ = extract_custom_emojis_with_remainder(formatted_body)
    return text, emojis, emoji_only


class _DiscordEmbedStripper(HTMLParser):
    """Strip `<mx-reply>` and `<blockquote class="...discord-embed...">` subtrees from HTML."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.parts: list[str] = []
        self._embed_depth = 0
        self._reply_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower = tag.lower()
        if self._reply_depth:
            if lower == "mx-reply":
                self._reply_depth += 1
            return
        if self._embed_depth:
            if lower == "blockquote":
                self._embed_depth += 1
            return
        if lower == "mx-reply":
            self._reply_depth = 1
            return
        if lower == "blockquote":
            classes = {
                cls
                for key, val in attrs
                if key.lower() == "class" and val
                for cls in val.split()
            }
            if "discord-embed" in classes:
                self._embed_depth = 1
                return
        raw = self.get_starttag_text()
        if raw is not None:
            self.parts.append(raw)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self._reply_depth or self._embed_depth:
            return
        raw = self.get_starttag_text()
        if raw is not None:
            self.parts.append(raw)

    def handle_endtag(self, tag: str) -> None:
        lower = tag.lower()
        if self._reply_depth:
            if lower == "mx-reply":
                self._reply_depth -= 1
            return
        if self._embed_depth:
            if lower == "blockquote":
                self._embed_depth -= 1
            return
        self.parts.append(f"</{lower}>")

    def handle_data(self, data: str) -> None:
        if not self._reply_depth and not self._embed_depth:
            self.parts.append(data)

    def handle_entityref(self, name: str) -> None:
        if not self._reply_depth and not self._embed_depth:
            self.parts.append(f"&{name};")

    def handle_charref(self, name: str) -> None:
        if not self._reply_depth and not self._embed_depth:
            self.parts.append(f"&#{name};")


def strip_discord_embed_html(formatted_body: str) -> str:
    """Return `formatted_body` with `<mx-reply>` and `<blockquote class="discord-embed">` removed."""
    if not formatted_body:
        return ""
    parser = _DiscordEmbedStripper()
    parser.feed(formatted_body)
    parser.close()
    return "".join(parser.parts).strip()


_DISCORD_FORWARD_HTML_RE = re.compile(
    r"^\s*(?:<mx-reply>.*?</mx-reply>\s*)?"
    r"<blockquote\b[^>]*>\s*<p>↷ Forwarded</p>.*</blockquote>\s*$",
    re.IGNORECASE | re.DOTALL,
)
_DISCORD_FORWARD_MATRIX_FOOTER_RE = re.compile(
    r"^(?:https://matrix\.to/#/\S+|.+\(https://matrix\.to/#/\S+\))"
    r"(?:\s+•\s+\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}\s+\S+)?$"
)
_DISCORD_FORWARD_CHANNEL_FOOTER_RE = re.compile(
    r"^.+?\s+•\s+\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}\s+\S+$"
)


def format_discord_forward(body: str, formatted_body: str = "") -> str:
    """Reformat mautrix-discord's `> ↷ Forwarded` blockquote for compact display on QQ.

    Strips raw Markdown quote markers and the trailing `matrix.to` permalink / UTC
    timestamp footer so QQ users see a clean quote block instead of raw `>` lines
    and an unusable Matrix URI.
    """
    if not body or "↷ Forwarded" not in body:
        return body
    raw_lines = body.replace("\r\n", "\n").split("\n")
    non_empty = [line for line in raw_lines if line.strip()]
    if not non_empty:
        return body

    if all(line.lstrip().startswith(">") for line in non_empty):
        inner: list[str] = []
        for line in raw_lines:
            stripped = line.lstrip()
            if not stripped:
                inner.append("")
                continue
            after = stripped[1:]
            inner.append(after[1:] if after.startswith(" ") else after)
    elif (
        non_empty[0].strip() == "↷ Forwarded"
        and _DISCORD_FORWARD_HTML_RE.match(formatted_body)
    ):
        inner = list(raw_lines)
    else:
        return body

    while inner and not inner[0].strip():
        inner.pop(0)
    if not inner or inner[0].strip() != "↷ Forwarded":
        return body
    inner.pop(0)
    while inner and not inner[0].strip():
        inner.pop(0)
    while inner and not inner[-1].strip():
        inner.pop()
    if inner:
        last = inner[-1].strip()
        if (
            _DISCORD_FORWARD_MATRIX_FOOTER_RE.match(last)
            or _DISCORD_FORWARD_CHANNEL_FOOTER_RE.match(last)
        ):
            inner.pop()
            while inner and not inner[-1].strip():
                inner.pop()
    if not inner:
        return "↷ 转发"
    quoted = [f"▎ {line}" if line.strip() else "▎" for line in inner]
    return "↷ 转发\n" + "\n".join(quoted)


_TELEGRAM_FORWARD_RE = re.compile(
    r"^Forwarded message from ([^\r\n]+?)(?:\r?\n(?:\r?\n)?([\s\S]*))?$"
)
_SYSTEMIC_EXACT_PATTERNS: tuple[tuple[re.Pattern[str], str, bool], ...] = (
    (re.compile(r"^pinned a message$", re.IGNORECASE), "置顶了一条消息", False),
    (re.compile(r'^pinned\s+"(.+)"$', re.IGNORECASE | re.DOTALL), r"置顶了消息：\1", True),
    (re.compile(r"^unpinned a message$", re.IGNORECASE), "取消置顶了一条消息", False),
    (re.compile(r"^unpinned all messages$", re.IGNORECASE), "取消置顶了所有消息", False),
    (re.compile(r"^changed the (?:room|group) (?:name|title) to (.+)$", re.IGNORECASE), r"将群名改为 \1", False),
    (re.compile(r"^changed the (?:room|group) (?:avatar|photo)$", re.IGNORECASE), "更换了群头像", False),
    (re.compile(r"^removed the (?:room|group) (?:avatar|photo)$", re.IGNORECASE), "移除了群头像", False),
    (re.compile(r"^joined the (?:room|group)$", re.IGNORECASE), "加入了群聊", False),
    (re.compile(r"^left the (?:room|group)$", re.IGNORECASE), "退出了群聊", False),
    (re.compile(r"^started a (?:voice chat|call|group call)$", re.IGNORECASE), "发起了语音通话", False),
    (re.compile(r"^ended the (?:voice chat|call|group call)$", re.IGNORECASE), "结束了语音通话", False),
    (re.compile(r"^created a poll:\s*(.+)$", re.IGNORECASE | re.DOTALL), r"发起了投票：\1", True),
    (re.compile(r"^created a poll$", re.IGNORECASE), "发起了投票", False),
)


def _strip_quote_prefix(text: str) -> str:
    """Strip Markdown `> ` quote prefixes from forwarded message body lines."""
    out: list[str] = []
    for line in text.replace("\r\n", "\n").split("\n"):
        stripped = line.lstrip()
        if stripped.startswith(">"):
            after = stripped[1:]
            out.append(after[1:] if after.startswith(" ") else after)
        else:
            out.append(line)
    return "\n".join(out).strip()


def localize_systemic_message(
    body: str,
    formatted_body: str = "",
    *,
    msgtype: str = "",
    sender: str = "",
    from_html: bool = False,
) -> tuple[str, str, bool]:
    """Localize bridge-generated English systemic messages directly to Chinese for QQ.

    Returns ``(localized_body, translatable_body, is_systemic)``. When ``is_systemic`` is True,
    ``translatable_body`` contains only the user-authored payload (if any), so systemic wrappers
    like ``Forwarded message from NGWU YOH`` or ``pinned a message`` are never sent to translation.
    """
    if not body:
        return body, body, False

    normalized = body.replace("\r\n", "\n")
    m = _TELEGRAM_FORWARD_RE.match(normalized)
    if m and (
        "data-telegram-forward" in formatted_body
        or sender.startswith("@telegram_")
        or "\n>" in normalized
        or (not sender and normalized.startswith("Forwarded message from "))
    ):
        origin = m.group(1).strip()
        raw_rest = m.group(2) or ""
        rest_lines = [line.rstrip() for line in raw_rest.split("\n")]
        if not from_html:
            while rest_lines and rest_lines[-1] in ("", ">"):
                rest_lines.pop()
        else:
            while rest_lines and not rest_lines[-1]:
                rest_lines.pop()
        while rest_lines and not rest_lines[0]:
            rest_lines.pop(0)
        rest = "\n".join(rest_lines).strip()
        header = f"转发自 {origin} 的消息"
        if not rest:
            return header, "", True
        payload = rest if from_html else _strip_quote_prefix(rest)
        return f"{header}\n\n{rest}", payload, True

    if msgtype in ("", "m.notice", "m.emote"):
        stripped = normalized.strip()
        for pattern, replacement, translate_group1 in _SYSTEMIC_EXACT_PATTERNS:
            match = pattern.match(stripped)
            if match:
                localized = pattern.sub(replacement, stripped)
                translatable = match.group(1).strip() if translate_group1 and match.lastindex else ""
                return localized, translatable, True

    return body, body, False
