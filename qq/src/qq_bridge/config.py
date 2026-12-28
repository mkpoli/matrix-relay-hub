"""Configuration loading for the QQ bridge."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path

from .refusal import LANGUAGES


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class MatrixConfig:
    homeserver: str
    domain: str
    as_token: str
    hs_token: str
    bot_mxid: str
    listen_host: str = "127.0.0.1"
    listen_port: int = 29335
    admin_room: str | None = None
    # Public address of `/qq-files` on the listener; without it no link stands in for a refused file.
    file_links: str = ""

    @property
    def bot_localpart(self) -> str:
        return self.bot_mxid.split(":", 1)[0].lstrip("@")


@dataclass(frozen=True)
class QQConfig:
    app_id: str
    app_secret: str
    group: str
    incoming: str
    api_base: str = "https://api.bot.qq.com"
    intents: int = 1 << 25
    group_per_day: int | None = None

    @property
    def enabled(self) -> bool:
        return bool(self.app_id and self.app_secret)


@dataclass(frozen=True)
class RoomConfig:
    """A Matrix room mirrored into the QQ group, named by its label there."""

    alias: str
    label: str
    # Language of what the relay itself says about a message of this room.
    language: str = "en"


@dataclass(frozen=True)
class OGConfig:
    """Open Graph link preview generation for QQ."""

    enabled: bool = True
    allow_domains: tuple[str, ...] = ()
    deny_domains: tuple[str, ...] = ()
    dynamic_image_only_domains: tuple[str, ...] = ()


@dataclass(frozen=True)
class TranslateConfig:
    """QQ-only translation of non-Chinese Matrix messages via an HTTP endpoint."""

    enabled: bool = False
    url: str = ""
    token: str = ""
    label: str = "譯"
    target_language: str = "zh-Hant"
    skip_senders: tuple[str, ...] = ()
    # The community's own bots: translated outside qq.incoming, except scheduled posts and posts
    # that already hold a Chinese version.
    bot_senders: tuple[str, ...] = ()
    timeout: float = 20.0


@dataclass(frozen=True)
class PersonaConfig:
    """Dedicated QQ bot account that speaks natively for specific Matrix user(s)."""

    name: str
    matrix_users: tuple[str, ...]
    app_id: str
    app_secret: str
    group: str = ""
    strip_prefix: bool = True
    api_base: str = "https://api.bot.qq.com"
    intents: int = 1 << 25
    group_per_day: int | None = None

    @property
    def enabled(self) -> bool:
        return bool(self.app_id and self.app_secret)


@dataclass(frozen=True)
class AttachmentNoticeConfig:
    """Names a relayed QQ file in text when it is larger than another bridged network accepts."""

    above_bytes: int | None = None
    label: str = ""


@dataclass(frozen=True)
class Config:
    matrix: MatrixConfig
    qq: QQConfig
    rooms: tuple[RoomConfig, ...]
    ignore_senders: tuple[str, ...]
    ignore_notices: bool
    state_path: Path
    relay_reactions: bool = True
    chinese_only_announcements: bool = True
    skip_non_incoming_digests: bool = True
    bots: tuple[str, ...] = ()
    twitter: bool = True
    og: OGConfig = OGConfig()
    translate: TranslateConfig = TranslateConfig()
    personas: tuple[PersonaConfig, ...] = ()
    attachment_notice: AttachmentNoticeConfig = AttachmentNoticeConfig()


def _require(section: dict, key: str, where: str) -> str:
    value = section.get(key)
    if not isinstance(value, str) or not value:
        raise ConfigError(f"{where}.{key} is required")
    return value


def load(path: str | Path) -> Config:
    path = Path(path)
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ConfigError(f"cannot read {path}: {exc}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path}: {exc}") from exc

    matrix_raw = raw.get("matrix")
    if not isinstance(matrix_raw, dict):
        raise ConfigError("missing [matrix] section")
    matrix = MatrixConfig(
        homeserver=_require(matrix_raw, "homeserver", "matrix").rstrip("/"),
        domain=_require(matrix_raw, "domain", "matrix"),
        as_token=_require(matrix_raw, "as_token", "matrix"),
        hs_token=_require(matrix_raw, "hs_token", "matrix"),
        bot_mxid=_require(matrix_raw, "bot_mxid", "matrix"),
        listen_host=matrix_raw.get("listen_host", "127.0.0.1"),
        listen_port=int(matrix_raw.get("listen_port", 29335)),
        admin_room=matrix_raw.get("admin_room"),
        file_links=str(matrix_raw.get("file_links", "")).strip().rstrip("/"),
    )
    if matrix.file_links and not matrix.file_links.startswith("https://"):
        raise ConfigError("matrix.file_links must be an https address")
    if not matrix.bot_mxid.startswith("@"):
        raise ConfigError("matrix.bot_mxid must be a full user id")

    qq_raw = raw.get("qq")
    if not isinstance(qq_raw, dict):
        raise ConfigError("missing [qq] section")
    group_per_day_raw = qq_raw.get("group_per_day")
    if group_per_day_raw is not None:
        if isinstance(group_per_day_raw, bool) or not isinstance(group_per_day_raw, int) or group_per_day_raw <= 0:
            raise ConfigError("qq.group_per_day must be a positive integer")
    qq = QQConfig(
        app_id=qq_raw.get("app_id", ""),
        app_secret=qq_raw.get("app_secret", ""),
        group=_require(qq_raw, "group", "qq"),
        incoming=_require(qq_raw, "incoming", "qq"),
        api_base=qq_raw.get("api_base", "https://api.bot.qq.com").rstrip("/"),
        intents=int(qq_raw.get("intents", 1 << 25)),
        group_per_day=group_per_day_raw,
    )
    if not qq.incoming.startswith("#"):
        raise ConfigError("qq.incoming must be a room alias")

    rooms_raw = raw.get("room")
    if not isinstance(rooms_raw, list) or not rooms_raw:
        raise ConfigError("at least one [[room]] entry is required")
    rooms: list[RoomConfig] = []
    seen_aliases: set[str] = set()
    seen_labels: set[str] = set()
    for index, entry in enumerate(rooms_raw):
        if not isinstance(entry, dict):
            raise ConfigError(f"room[{index}] must be a table")
        alias = _require(entry, "alias", f"room[{index}]")
        label = _require(entry, "label", f"room[{index}]")
        if not alias.startswith("#"):
            raise ConfigError(f"room[{index}].alias must be a room alias")
        if alias in seen_aliases:
            raise ConfigError(f"duplicate room alias {alias!r}")
        if label in seen_labels:
            raise ConfigError(f"duplicate room label {label!r}")
        seen_aliases.add(alias)
        seen_labels.add(label)
        language = entry.get("language", "en")
        if language not in LANGUAGES:
            raise ConfigError(f"room[{index}].language must be one of {', '.join(LANGUAGES)}")
        rooms.append(RoomConfig(alias=alias, label=label, language=language))
    if qq.incoming not in seen_aliases:
        raise ConfigError("qq.incoming must name one of the [[room]] aliases")

    ignore_raw = raw.get("ignore_senders", [])
    if not isinstance(ignore_raw, list) or not all(isinstance(x, str) for x in ignore_raw):
        raise ConfigError("ignore_senders must be a list of strings")

    notice_raw = raw.get("attachment_notice", {})
    if not isinstance(notice_raw, dict):
        raise ConfigError("[attachment_notice] must be a table")
    notice_above = notice_raw.get("above_mb")
    if notice_above is not None and (
        isinstance(notice_above, bool)
        or not isinstance(notice_above, (int, float))
        or not 0 < notice_above <= 1024 * 1024
    ):
        raise ConfigError("attachment_notice.above_mb must be a positive number of megabytes")
    notice_label = notice_raw.get("label", "")
    if not isinstance(notice_label, str):
        raise ConfigError("attachment_notice.label must be a string")
    attachment_notice = AttachmentNoticeConfig(
        above_bytes=int(notice_above * 1024 * 1024) if notice_above is not None else None,
        label=notice_label.strip(),
    )

    twitter_raw = raw.get("twitter", {})
    if not isinstance(twitter_raw, dict):
        raise ConfigError("[twitter] must be a table")
    twitter_enabled = twitter_raw.get("enabled", True)
    if not isinstance(twitter_enabled, bool):
        raise ConfigError("twitter.enabled must be a boolean")

    og_raw = raw.get("og", {})
    if not isinstance(og_raw, dict):
        raise ConfigError("[og] must be a table")
    og_enabled = og_raw.get("enabled", True)
    if not isinstance(og_enabled, bool):
        raise ConfigError("og.enabled must be a boolean")
    og_allow_raw = og_raw.get("allow_domains", [])
    if not isinstance(og_allow_raw, list) or not all(isinstance(x, str) for x in og_allow_raw):
        raise ConfigError("og.allow_domains must be a list of strings")
    og_deny_raw = og_raw.get("deny_domains", [])
    if not isinstance(og_deny_raw, list) or not all(isinstance(x, str) for x in og_deny_raw):
        raise ConfigError("og.deny_domains must be a list of strings")
    og_dynamic_raw = og_raw.get("dynamic_image_only_domains", [])
    if not isinstance(og_dynamic_raw, list) or not all(
        isinstance(x, str) for x in og_dynamic_raw
    ):
        raise ConfigError("og.dynamic_image_only_domains must be a list of strings")
    og_cfg = OGConfig(
        enabled=og_enabled,
        allow_domains=tuple(
            cleaned for x in og_allow_raw if (cleaned := x.strip().lower().strip("."))
        ),
        deny_domains=tuple(
            cleaned for x in og_deny_raw if (cleaned := x.strip().lower().strip("."))
        ),
        dynamic_image_only_domains=tuple(
            cleaned for x in og_dynamic_raw if (cleaned := x.strip().lower().strip("."))
        ),
    )

    translate_raw = raw.get("translate", {})
    if not isinstance(translate_raw, dict):
        raise ConfigError("[translate] must be a table")
    translate_enabled = translate_raw.get("enabled", False)
    if not isinstance(translate_enabled, bool):
        raise ConfigError("translate.enabled must be a boolean")
    translate_url = translate_raw.get("url", "")
    if not isinstance(translate_url, str):
        raise ConfigError("translate.url must be a string")
    translate_url = translate_url.strip()
    if translate_enabled and not translate_url.startswith(("http://", "https://")):
        raise ConfigError("translate.url must be an http(s) URL when translate.enabled is true")
    translate_token = translate_raw.get("token", "")
    if not isinstance(translate_token, str):
        raise ConfigError("translate.token must be a string")
    translate_label = translate_raw.get("label", "譯")
    if not isinstance(translate_label, str):
        raise ConfigError("translate.label must be a string")
    translate_target = translate_raw.get("target_language", "zh-Hant")
    if not isinstance(translate_target, str) or not translate_target.strip():
        raise ConfigError("translate.target_language must be a non-empty string")
    translate_skip_raw = translate_raw.get("skip_senders", [])
    if not isinstance(translate_skip_raw, list) or not all(
        isinstance(x, str) for x in translate_skip_raw
    ):
        raise ConfigError("translate.skip_senders must be a list of strings")
    translate_bots_raw = translate_raw.get("bot_senders", [])
    if not isinstance(translate_bots_raw, list) or not all(
        isinstance(x, str) for x in translate_bots_raw
    ):
        raise ConfigError("translate.bot_senders must be a list of strings")
    translate_timeout = translate_raw.get("timeout", 20.0)
    if (
        isinstance(translate_timeout, bool)
        or not isinstance(translate_timeout, (int, float))
        or translate_timeout <= 0
    ):
        raise ConfigError("translate.timeout must be a positive number")
    translate_cfg = TranslateConfig(
        enabled=translate_enabled,
        url=translate_url,
        token=translate_token.strip(),
        label=translate_label.strip(),
        target_language=translate_target.strip(),
        skip_senders=tuple(cleaned for x in translate_skip_raw if (cleaned := x.strip())),
        bot_senders=tuple(cleaned for x in translate_bots_raw if (cleaned := x.strip())),
        timeout=float(translate_timeout),
    )

    personas_raw = raw.get("persona", [])
    if not isinstance(personas_raw, list):
        raise ConfigError("[[persona]] must be a list of tables")
    personas: list[PersonaConfig] = []
    seen_persona_names: set[str] = set()
    seen_persona_users: set[str] = set()
    for index, entry in enumerate(personas_raw):
        if not isinstance(entry, dict):
            raise ConfigError(f"persona[{index}] must be a table")
        pname = _require(entry, "name", f"persona[{index}]").strip()
        if not pname or pname in seen_persona_names:
            raise ConfigError(f"duplicate or empty persona name {pname!r}")
        users_raw = entry.get("matrix_users")
        if (
            not isinstance(users_raw, list)
            or not users_raw
            or not all(isinstance(u, str) and u.strip().startswith("@") for u in users_raw)
        ):
            raise ConfigError(f"persona[{index}].matrix_users must be a non-empty list of Matrix user IDs")
        users = tuple(u.strip() for u in users_raw)
        for u in users:
            if u in seen_persona_users:
                raise ConfigError(f"Matrix user {u!r} assigned to multiple personas")
            seen_persona_users.add(u)
        strip_prefix = entry.get("strip_prefix", True)
        if not isinstance(strip_prefix, bool):
            raise ConfigError(f"persona[{index}].strip_prefix must be a boolean")
        p_group_per_day = entry.get("group_per_day")
        if p_group_per_day is not None:
            if isinstance(p_group_per_day, bool) or not isinstance(p_group_per_day, int) or p_group_per_day <= 0:
                raise ConfigError(f"persona[{index}].group_per_day must be a positive integer")
        p_group = entry.get("group", "")
        if not isinstance(p_group, str):
            raise ConfigError(f"persona[{index}].group must be a string")
        seen_persona_names.add(pname)
        personas.append(
            PersonaConfig(
                name=pname,
                matrix_users=users,
                app_id=str(entry.get("app_id", "")).strip(),
                app_secret=str(entry.get("app_secret", "")).strip(),
                group=p_group.strip(),
                strip_prefix=strip_prefix,
                api_base=str(entry.get("api_base", qq.api_base)).rstrip("/"),
                intents=int(entry.get("intents", qq.intents)),
                group_per_day=p_group_per_day,
            )
        )

    chinese_only_announcements = raw.get("chinese_only_announcements", True)
    if not isinstance(chinese_only_announcements, bool):
        raise ConfigError("chinese_only_announcements must be a boolean")

    skip_non_incoming_digests = raw.get("skip_non_incoming_digests", True)
    if not isinstance(skip_non_incoming_digests, bool):
        raise ConfigError("skip_non_incoming_digests must be a boolean")

    bots = raw.get("bots", [])
    if not isinstance(bots, list) or not all(isinstance(user, str) and user.startswith("@") for user in bots):
        raise ConfigError("bots must be a list of Matrix user IDs")

    state = raw.get("state")
    state_path = Path(state) if state else path.parent / "state.sqlite3"

    return Config(
        matrix=matrix,
        qq=qq,
        rooms=tuple(rooms),
        ignore_senders=tuple(ignore_raw),
        ignore_notices=bool(raw.get("ignore_notices", True)),
        state_path=state_path,
        relay_reactions=bool(raw.get("relay_reactions", True)),
        chinese_only_announcements=chinese_only_announcements,
        skip_non_incoming_digests=skip_non_incoming_digests,
        bots=tuple(bots),
        twitter=twitter_enabled,
        og=og_cfg,
        translate=translate_cfg,
        personas=tuple(personas),
        attachment_notice=attachment_notice,
    )
