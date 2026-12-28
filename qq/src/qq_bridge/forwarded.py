"""Chat records that a QQ member forwards: marked in every Matrix message they fill, in words and in a field."""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace

from .formatting import (
    MAX_FORWARDED_ATTACHMENTS,
    _escape,
    _mention_names,
    _render_qq_inline,
    chunk,
    is_trusted_qq_media_url,
    normalize_media_url_key,
    split_forwarded,
    utf16_length,
)

FORWARDED_KEY = "org.glyphatlas.forwarded"
# The `message_type` of a forwarded record.
QQ_RECORD_TYPE = 102
START, GOES_ON, ENDS = "轉發的聊天記錄", "（轉發未完）", "（轉發到此為止）"
# What a line needs at least, so that no part ends with a few characters of the next one.
MIN_PIECE = 200
SHOWN, QUOTE_KEPT, NOTICE = 60, 200, 900

_PILL_RE = re.compile(r'<a href="https://matrix\.to/[^"]*">(.*?)</a>', re.DOTALL)
_AT_NAME_RE = re.compile(r"(?<![\w./+-])@(?=[A-Za-z0-9_])")


def _short(text: str) -> str:
    return text if len(text) <= SHOWN else f"{text[: SHOWN - 1]}…"


@dataclass
class Line:
    """One message of the record, or a piece of a long one."""

    sender: str
    body: str
    time: str = ""
    quotes: list[str] = field(default_factory=list)
    attachments: list[str] = field(default_factory=list)
    shown: str = ""
    continued: bool = False
    # Rendered with inline faces; only for a message that was not cut.
    markup: str = ""

    def content(self) -> dict:
        extra = {"time": self.time, "quotes": self.quotes, "attachments": self.attachments, "continued": self.continued}
        return {"sender": self.sender, "body": self.body, **{key: value for key, value in extra.items() if value}}

    def text(self) -> str:
        quotes = [f"↩ {_short(quote)}" for quote in self.quotes]
        return "\n".join([*quotes, *([body] if (body := self.body.strip("\n")) else []), *([self.shown] if self.shown else [])])

    def html(self) -> str:
        quotes = [f"<em>{_escape(line)}</em>" for line in self.text().split("\n")[: len(self.quotes)]]
        body = self.markup or _escape(self.body.strip("\n"))
        return "<br/>".join([*quotes, *([body] if body else []), *([_escape(self.shown)] if self.shown else [])])

    def head(self) -> str:
        return f"{self.sender}{f' ({self.time})' if self.time else ''}{'（續）' if self.continued else ''}"

    def cost(self) -> int:
        text = self.text()
        return utf16_length(text) + 2 * (text.count("\n") + 1) + utf16_length(self.head()) + 6 + (text + self.head()).count("@")


@dataclass
class Record:
    title: str
    own: str
    lines: list[Line]

    def parts(self, limit: int) -> list[list[Line]]:
        """The lines, shared out so that each part fits one Matrix message."""
        parts: list[list[Line]] = [[]]
        room = limit
        for line in self.lines:
            while line.cost() > room:
                spare = room - replace(line, body="").cost() - 3
                if spare < min(MIN_PIECE, limit // 2) and parts[-1]:
                    parts.append([])
                    room = limit
                    continue
                cut = _cut(line.body, max(spare, 1))
                if cut >= len(line.body):
                    break
                head, rest = line.body[:cut], line.body[cut:]
                parts[-1].append(Line(line.sender, head, line.time, line.quotes, continued=line.continued))
                parts.append([])
                room = limit
                line = Line(line.sender, rest, line.time, [], line.attachments, line.shown, continued=True)
            parts[-1].append(line)
            room -= line.cost()
        return [part for part in parts if part]


def _cut(text: str, units: int) -> int:
    """Where to cut a text so that it takes at most `units`, with two more for each line
    and one more for each @; just after a line end if one is near."""
    cut = len(text)
    for index, char in enumerate(text):
        units -= 3 if char == "\n" else 2 if ord(char) > 0xFFFF or char == "@" else 1
        if units < 0:
            cut = max(1, index)
            break
    end = text.rfind("\n", 0, cut)
    return end + 1 if cut < len(text) and end > cut // 2 else cut


def read_record(
    content: str, mentions: list[dict] | None, domain: str, *, message_type: object = None,
    face_images: dict[int, str] | None = None, sticker_image: bool = False,
) -> Record | None:
    """The forwarded record in a QQ message, or None. `own` is what the member wrote in front of it, still raw."""
    found = split_forwarded(content, mentions, certain=message_type == QQ_RECORD_TYPE)
    if found is None:
        return None
    own, title, entries, raw = found
    names, bots = _mention_names(mentions)

    def plain(text: str) -> str:
        return _render_qq_inline(text, names, set(), domain, sticker_image=sticker_image)[0]

    if entries is None:
        return Record(title, own, [Line("", plain(raw) or "[消息]")])
    lines: list[Line] = []
    downloaded: set[str] = set()
    for sender, raw_item, time, atts, related in entries:
        labels = []
        for att in atts:
            if att.url and is_trusted_qq_media_url(att.url):
                key = normalize_media_url_key(att.url)
                if key in downloaded:
                    continue
                if len(downloaded) < MAX_FORWARDED_ATTACHMENTS:
                    # It follows as a message of its own.
                    downloaded.add(key)
                    continue
            labels.append(f"[{att.kind}: {_short(att.filename)}]")
        body = plain(raw_item)
        _, markup = _render_qq_inline(raw_item, names, set(), domain, face_images, sticker_image=sticker_image)
        shown = " ".join(labels)
        if not body and not shown:
            shown = " ".join(f"[{att.kind}]" for att in atts) or ("[图片]" if sticker_image else "[消息]")
        lines.append(Line(sender, body, time, [quote[:QUOTE_KEPT] for item in related if (quote := plain(item))],
                          [f"{att.kind}: {att.filename}" for att in atts], shown, markup=_PILL_RE.sub(r"\1", markup)))
    return Record(title, own, lines)


def calls_nobody(text: str) -> str:
    """An @ before a Latin user name pings that person on Telegram even without a mention; an invisible joiner stops it."""
    return _AT_NAME_RE.sub("@\u2060", text)


def render_part(lines: list[Line], title: str, number: int, count: int) -> tuple[str, str]:
    """Return `(plain_body, html_body)` of one part, with its start and its end marked."""
    groups: list[list[Line]] = []
    for line in lines:
        if groups and groups[-1][0].head() == line.head():
            groups[-1].append(line)
        else:
            groups.append([line])
    plain, markup = [], []
    for group in groups:
        head, texts = group[0].head(), [line.text() for line in group]
        name = f"<strong>{_escape(head)}</strong>:" if head else ""
        if len(group) == 1 and "\n" not in texts[0]:
            plain.append(f"> {head}: {texts[0]}" if head else f"> {texts[0]}")
            markup.append(f"<p>{name}{' ' if name else ''}{group[0].html()}</p>")
        else:
            rows = [*([f"{head}:"] if head else []), *(row for text in texts for row in text.split("\n"))]
            plain.append("\n".join(f"> {row}" if row else ">" for row in rows))
            markup.append(f"<p>{'<br/>'.join([*([name] if name else []), *(line.html() for line in group)])}</p>")
    start = f"{START}{f'（{number}/{count}）' if count > 1 else ''} · {title}"
    end = ENDS if number == count else GOES_ON
    return (
        calls_nobody(f"{start}\n" + "\n>\n".join(plain) + f"\n{end}"),
        calls_nobody(f"<p>{_escape(start)}</p><blockquote>{''.join(markup)}</blockquote><p>{_escape(end)}</p>"),
    )


def notice(title: str, text: str) -> str:
    """A word of the bridge about files out of the record, marked like the record itself."""
    text = text if len(text) <= NOTICE else f"{text[: NOTICE - 1]}…"
    return calls_nobody("\n".join([f"{START} · {title}", *(f"> {line}" for line in text.split("\n")), ENDS]))


def mark(title: str, record_id: str, **more: object) -> dict:
    """The field that says a Matrix message belongs to a forwarded record."""
    return {FORWARDED_KEY: {"from": "qq", "title": title, "id": record_id, **more}}


def record_messages(
    record: Record, record_id: str, limit: int, own: tuple[str, str] = ("", ""), *, by: str = ""
) -> list[dict]:
    """The Matrix contents that carry a record; `own` is the member's rendered text in front of it.
    `by` names the member where the message cannot be sent in their own name."""
    own_plain, own_html = own
    messages: list[dict] = []
    if utf16_length(own_plain) > limit // 4:
        # Too long to stand in front of the record: the member's words go first, as messages of their own.
        messages = [{"msgtype": "m.text", "body": piece} for piece in chunk(f"{by}: {own_plain}" if by else own_plain, limit)]
        own_plain = own_html = ""
    # Room for the lines that mark the start and the end, and for the member's own words.
    spare = limit - utf16_length(record.title) - record.title.count("@") - 60 - utf16_length(own_plain) - utf16_length(by) - 3
    parts = record.parts(spare)
    for number, lines in enumerate(parts, 1):
        body, markup = render_part(lines, record.title, number, len(parts))
        more: dict = {"part": number, "parts": len(parts), "lines": [line.content() for line in lines]}
        if number == 1 and own_plain:
            body, markup = f"{own_plain}\n{body}", f"<p>{own_html}</p>{markup}"
            more["own"] = own_plain
        if number == 1 and by:
            body, markup = f"{by}: {body}", f"<strong>{_escape(by)}</strong>: {markup}"
        messages.append({"msgtype": "m.text", "body": body, "format": "org.matrix.custom.html", "formatted_body": markup,
                         **mark(record.title, record_id, **more)})
    return messages
