"""What a room is told about a file that QQ did not take, and the link that stands in for it."""

from __future__ import annotations

from pathlib import PurePath

from .fit import TOO_LARGE, TOO_LONG, UNAVAILABLE, UNREADABLE

LINK_DAYS = 7
_NAME_LENGTH = 100

_KINDS = {
    "en": {"image": "image", "video": "video", "audio": "audio", "file": "file"},
    "zh": {"image": "圖片", "video": "視頻", "audio": "音頻", "file": "文件"},
    "ja": {"image": "画像", "video": "動画", "audio": "音声", "file": "ファイル"},
    "ko": {"image": "이미지", "video": "동영상", "audio": "오디오", "file": "파일"},
    "vi": {"image": "hình ảnh", "video": "video", "audio": "âm thanh", "file": "tệp"},
}
_REASONS = {
    "en": {
        TOO_LARGE: TOO_LARGE,
        TOO_LONG: TOO_LONG,
        UNREADABLE: UNREADABLE,
        UNAVAILABLE: UNAVAILABLE,
    },
    "zh": {
        TOO_LARGE: "太大，QQ發不了",
        TOO_LONG: "太長，QQ發不了",
        UNREADABLE: "QQ沒有接收",
        UNAVAILABLE: "原文件取不到",
    },
    "ja": {
        TOO_LARGE: "大きすぎてQQに送れません",
        TOO_LONG: "長すぎてQQに送れません",
        UNREADABLE: "QQが受け付けませんでした",
        UNAVAILABLE: "元のファイルを取得できませんでした",
    },
    "ko": {
        TOO_LARGE: "너무 커서 QQ로 보낼 수 없습니다",
        TOO_LONG: "너무 길어서 QQ로 보낼 수 없습니다",
        UNREADABLE: "QQ에서 받지 않았습니다",
        UNAVAILABLE: "원본 파일을 가져올 수 없습니다",
    },
    "vi": {
        TOO_LARGE: "quá lớn để gửi qua QQ",
        TOO_LONG: "quá dài để gửi qua QQ",
        UNREADABLE: "QQ không nhận",
        UNAVAILABLE: "không lấy được tệp gốc",
    },
}
_LINK = {
    "en": f"Download (for {LINK_DAYS} days): ",
    "zh": f"下載（{LINK_DAYS}天內有效）：",
    "ja": f"ダウンロード（{LINK_DAYS}日間有効）：",
    "ko": f"다운로드({LINK_DAYS}일간 유효): ",
    "vi": f"Tải về (trong {LINK_DAYS} ngày): ",
}
LANGUAGES = tuple(_KINDS)


def file_name(content: dict) -> str:
    """The name of the file in a media event, or '' when the event gives none."""
    name = content.get("filename")
    if not isinstance(name, str) or not name.strip():
        body = content.get("body")
        # Without a filename the body is one, unless it reads like a caption.
        name = body if isinstance(body, str) and _suffix(body) else ""
    name = " ".join(name.split())
    if len(name) > _NAME_LENGTH:
        suffix = _suffix(name)
        name = name[: _NAME_LENGTH - len(suffix)] + "…" + suffix
    return name


def _suffix(name: str) -> str:
    suffix = PurePath(name.strip()).suffix
    return suffix if 1 < len(suffix) <= 8 and suffix[1:].isascii() and suffix[1:].isalnum() else ""


def _size(info: object) -> str:
    size = info.get("size") if isinstance(info, dict) else None
    if isinstance(size, bool) or not isinstance(size, int) or size <= 0:
        return ""
    return f"{size / 1_000_000:.1f} MB" if size >= 100_000 else f"{max(size / 1000, 0.1):.1f} KB"


def notice(content: dict, reason: str, language: str = "en", link: str = "") -> str:
    """One line on a file QQ did not take: its name, type and size, the reason, and where to get it."""
    kind = str(content.get("msgtype", "m.file"))[2:]
    kind = _KINDS[language].get(kind, _KINDS[language]["file"])
    why = _REASONS[language].get(reason, _REASONS[language][UNREADABLE])
    name = file_name(content)
    facts = [fact for fact in (_suffix(name)[1:].upper(), _size(content.get("info"))) if fact]
    if language in ("zh", "ja"):
        named = f"「{name}」" if name else ""
        sized = f"（{'，'.join(facts)}）" if facts else ""
        between = "：" if name or facts else ""
        text = f"[{kind}{named}{sized}{between}{why}]"
    else:
        named = f" “{name}”" if name else ""
        sized = f" ({', '.join(facts)})" if facts else ""
        text = f"[{kind}{named}{sized}{':' if name or facts else ''} {why}]"
    return f"{text}\n{_LINK[language]}{link}" if link else text
