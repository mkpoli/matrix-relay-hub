"""SQLite state: member names, message ids, replayed events, transactions and
Matrix events still on their way to QQ."""

from __future__ import annotations

import json
import re
import secrets
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class FaceAsset:
    mxc: str
    mimetype: str = "image/png"
    width: int = 0
    height: int = 0
    size: int = 0

SCHEMA = """
CREATE TABLE IF NOT EXISTS members (
    group_openid TEXT NOT NULL,
    member_openid TEXT NOT NULL,
    username TEXT,
    role TEXT,
    updated INTEGER NOT NULL,
    last_ref TEXT,
    last_ref_ts INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (group_openid, member_openid)
);

CREATE TABLE IF NOT EXISTS messages (
    qq_id TEXT PRIMARY KEY,
    group_openid TEXT,
    room_id TEXT,
    event_id TEXT,
    ref_idx TEXT,
    direction TEXT NOT NULL,
    ts INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS messages_event ON messages(event_id);
CREATE INDEX IF NOT EXISTS messages_ref ON messages(group_openid, ref_idx);

CREATE TABLE IF NOT EXISTS message_events (
    event_id TEXT NOT NULL,
    group_openid TEXT NOT NULL,
    qq_id TEXT NOT NULL,
    ref_idx TEXT,
    direction TEXT NOT NULL,
    ts INTEGER NOT NULL,
    PRIMARY KEY (event_id, group_openid, qq_id)
);
CREATE INDEX IF NOT EXISTS message_events_lookup ON message_events(event_id, group_openid);
CREATE INDEX IF NOT EXISTS message_events_qq ON message_events(qq_id);

CREATE TABLE IF NOT EXISTS relayed (
    event_id TEXT PRIMARY KEY,
    qq_id TEXT,
    group_openid TEXT,
    room_id TEXT,
    ts INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS transactions (
    txn_id TEXT PRIMARY KEY,
    ts INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS pending (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    event TEXT NOT NULL,
    ts INTEGER NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS faces (
    face_id INTEGER PRIMARY KEY,
    mxc TEXT NOT NULL,
    mimetype TEXT NOT NULL DEFAULT 'image/png',
    width INTEGER NOT NULL DEFAULT 0,
    height INTEGER NOT NULL DEFAULT 0,
    size INTEGER NOT NULL DEFAULT 0,
    updated INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS superseded (
    event_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    ts INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS held (
    event_id TEXT PRIMARY KEY,
    ts INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS waiting (
    event_id TEXT PRIMARY KEY,
    sender TEXT NOT NULL,
    event TEXT NOT NULL,
    ts INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS edits (
    edit_id TEXT PRIMARY KEY,
    target TEXT NOT NULL,
    ts INTEGER NOT NULL,
    sent_ts INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS tweets (
    group_openid TEXT NOT NULL,
    status_id TEXT NOT NULL,
    ts INTEGER NOT NULL,
    PRIMARY KEY (group_openid, status_id)
);

CREATE TABLE IF NOT EXISTS og_previews (
    group_openid TEXT NOT NULL,
    url_key TEXT NOT NULL,
    ts INTEGER NOT NULL,
    PRIMARY KEY (group_openid, url_key)
);

CREATE TABLE IF NOT EXISTS media_progress (
    event_id TEXT PRIMARY KEY,
    labels_sent INTEGER NOT NULL DEFAULT 0,
    labels_done INTEGER NOT NULL DEFAULT 0,
    media_sent INTEGER NOT NULL DEFAULT 0,
    done INTEGER NOT NULL DEFAULT 0,
    sent_mxcs TEXT NOT NULL DEFAULT '[]',
    ts INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS member_avatars (
    member_openid TEXT PRIMARY KEY,
    avatar_key TEXT NOT NULL,
    mxc TEXT NOT NULL,
    updated INTEGER NOT NULL,
    sha256 TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS file_links (
    token TEXT PRIMARY KEY,
    event_id TEXT NOT NULL,
    mxc TEXT NOT NULL,
    filename TEXT NOT NULL,
    expires INTEGER NOT NULL,
    UNIQUE (event_id, mxc)
);

CREATE TABLE IF NOT EXISTS media_refs (
    group_openid TEXT NOT NULL,
    filename TEXT NOT NULL,
    room_id TEXT NOT NULL,
    event_id TEXT NOT NULL,
    ts INTEGER NOT NULL,
    PRIMARY KEY (group_openid, filename)
);
"""


_HASH_MEDIA_FILENAME_RE = re.compile(r"^[0-9a-f]{32}\.[a-z0-9]{1,8}$")


class Store:
    def __init__(self, path: str | Path) -> None:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path), isolation_level=None, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        # FULL, so a transaction acknowledged to the homeserver survives power loss.
        self.conn.execute("PRAGMA synchronous=FULL")
        self.conn.executescript(SCHEMA)
        avatar_cols = {
            row["name"]
            for row in self.conn.execute("PRAGMA table_info(member_avatars)").fetchall()
        }
        if "sha256" not in avatar_cols:
            self.conn.execute(
                "ALTER TABLE member_avatars ADD COLUMN sha256 TEXT NOT NULL DEFAULT ''"
            )
        member_cols = {
            row["name"]
            for row in self.conn.execute("PRAGMA table_info(members)").fetchall()
        }
        if "last_ref" not in member_cols:
            self.conn.execute("ALTER TABLE members ADD COLUMN last_ref TEXT")
        if "last_ref_ts" not in member_cols:
            self.conn.execute(
                "ALTER TABLE members ADD COLUMN last_ref_ts INTEGER NOT NULL DEFAULT 0"
            )
        face_cols = {
            row["name"]
            for row in self.conn.execute("PRAGMA table_info(faces)").fetchall()
        }
        if "mimetype" not in face_cols:
            self.conn.execute(
                "ALTER TABLE faces ADD COLUMN mimetype TEXT NOT NULL DEFAULT 'image/png'"
            )
        if "width" not in face_cols:
            self.conn.execute(
                "ALTER TABLE faces ADD COLUMN width INTEGER NOT NULL DEFAULT 0"
            )
        if "height" not in face_cols:
            self.conn.execute(
                "ALTER TABLE faces ADD COLUMN height INTEGER NOT NULL DEFAULT 0"
            )
        if "size" not in face_cols:
            self.conn.execute(
                "ALTER TABLE faces ADD COLUMN size INTEGER NOT NULL DEFAULT 0"
            )
        progress_cols = {
            row["name"]
            for row in self.conn.execute("PRAGMA table_info(media_progress)").fetchall()
        }
        if "sent_mxcs" not in progress_cols:
            self.conn.execute(
                "ALTER TABLE media_progress ADD COLUMN sent_mxcs TEXT NOT NULL DEFAULT '[]'"
            )
        # Bindings moved into the configuration; a state file from the single-room
        # layout keeps its reply map under a table this version never reads.
        self.conn.execute("DROP TABLE IF EXISTS bindings")

    def close(self) -> None:
        self.conn.close()

    # -- members ----------------------------------------------------------

    def set_member(
        self, group_openid: str, member_openid: str, username: str | None, role: str | None
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO members(group_openid, member_openid, username, role, updated)
            VALUES(?, ?, ?, ?, ?)
            ON CONFLICT(group_openid, member_openid) DO UPDATE SET
                username = COALESCE(excluded.username, members.username),
                role = COALESCE(excluded.role, members.role),
                updated = excluded.updated
            """,
            (group_openid, member_openid, username, role, int(time.time())),
        )

    def member_name(self, group_openid: str, member_openid: str) -> str | None:
        row = self.conn.execute(
            "SELECT username FROM members WHERE group_openid = ? AND member_openid = ?",
            (group_openid, member_openid),
        ).fetchone()
        return row["username"] if row else None

    def set_member_last_ref(
        self, group_openid: str, member_openid: str, ref_id: str
    ) -> None:
        now = int(time.time())
        now_ns = time.time_ns()
        self.conn.execute(
            """
            INSERT INTO members(group_openid, member_openid, updated, last_ref, last_ref_ts)
            VALUES(?, ?, ?, ?, ?)
            ON CONFLICT(group_openid, member_openid) DO UPDATE SET
                last_ref = excluded.last_ref,
                last_ref_ts = excluded.last_ref_ts
            """,
            (group_openid, member_openid, now, ref_id, now_ns),
        )

    def member_last_ref(self, group_openid: str, member_openid: str) -> str | None:
        row = self.conn.execute(
            """
            SELECT last_ref FROM members
            WHERE group_openid = ? AND LOWER(member_openid) = LOWER(?)
              AND last_ref IS NOT NULL AND last_ref != ''
            ORDER BY last_ref_ts DESC LIMIT 1
            """,
            (group_openid, member_openid),
        ).fetchone()
        return row["last_ref"] if row else None

    def group_member_refs(self, group_openid: str) -> list[tuple[str, str, int]]:
        """Return `(username, last_ref, last_ref_ts)` for members with a known last message ref."""
        rows = self.conn.execute(
            """
            SELECT username, last_ref, last_ref_ts FROM members
            WHERE group_openid = ? AND username IS NOT NULL AND username != ''
              AND last_ref IS NOT NULL AND last_ref != ''
            ORDER BY last_ref_ts DESC
            """,
            (group_openid,),
        ).fetchall()
        return [(row["username"], row["last_ref"], int(row["last_ref_ts"])) for row in rows]

    def member_avatar(self, member_openid: str) -> tuple[str, str, int, str] | None:
        row = self.conn.execute(
            "SELECT avatar_key, mxc, updated, sha256 FROM member_avatars WHERE member_openid = ?",
            (member_openid,),
        ).fetchone()
        return (
            (row["avatar_key"], row["mxc"], int(row["updated"]), row["sha256"] or "")
            if row
            else None
        )

    def set_member_avatar(
        self, member_openid: str, avatar_key: str, mxc: str, sha256: str = ""
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO member_avatars(member_openid, avatar_key, mxc, updated, sha256)
            VALUES(?, ?, ?, ?, ?)
            ON CONFLICT(member_openid) DO UPDATE SET
                avatar_key = excluded.avatar_key,
                mxc = excluded.mxc,
                updated = excluded.updated,
                sha256 = excluded.sha256
            """,
            (member_openid, avatar_key, mxc, int(time.time()), sha256),
        )

    # -- messages ---------------------------------------------------------

    def add_message(
        self,
        qq_id: str,
        group_openid: str,
        room_id: str | None,
        event_id: str | None,
        ref_idx: str | None,
        direction: str,
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO messages(qq_id, group_openid, room_id, event_id, ref_idx, direction, ts)
            VALUES(?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(qq_id) DO UPDATE SET
                room_id = COALESCE(excluded.room_id, messages.room_id),
                event_id = COALESCE(excluded.event_id, messages.event_id),
                ref_idx = COALESCE(excluded.ref_idx, messages.ref_idx)
            """,
            (qq_id, group_openid, room_id, event_id, ref_idx, direction, int(time.time())),
        )

    def add_message_events(
        self,
        qq_id: str,
        group_openid: str,
        event_ids: list[str] | tuple[str, ...],
        ref_idx: str | None,
        direction: str,
    ) -> None:
        """Record additional Matrix events emitted for the same QQ message (e.g. attachments)."""
        now = int(time.time())
        rows = [
            (ev_id, group_openid, qq_id, ref_idx, direction, now)
            for ev_id in event_ids
            if ev_id
        ]
        if not rows:
            return
        self.conn.executemany(
            """
            INSERT INTO message_events(event_id, group_openid, qq_id, ref_idx, direction, ts)
            VALUES(?, ?, ?, ?, ?, ?)
            ON CONFLICT(event_id, group_openid, qq_id) DO UPDATE SET
                ref_idx = COALESCE(excluded.ref_idx, message_events.ref_idx)
            """,
            rows,
        )

    def message_reference(
        self,
        event_id: str,
        group_openid: str | None = None,
        *,
        qq_only: bool = False,
    ) -> str | None:
        """Return the QQ `ref_idx` (or `qq_id`) for any Matrix event mapped to a QQ message."""
        dir_clause = "direction = 'qq'" if qq_only else "direction != 'translation'"
        for table in ("messages", "message_events"):
            if group_openid is not None:
                row = self.conn.execute(
                    f"SELECT qq_id, ref_idx FROM {table} WHERE event_id = ? AND group_openid = ? AND {dir_clause} ORDER BY rowid LIMIT 1",
                    (event_id, group_openid),
                ).fetchone()
            else:
                row = self.conn.execute(
                    f"SELECT qq_id, ref_idx FROM {table} WHERE event_id = ? AND {dir_clause} ORDER BY rowid LIMIT 1",
                    (event_id,),
                ).fetchone()
            if row:
                return row["ref_idx"] or row["qq_id"]
        return None

    def ref_target(self, group_openid: str, ref_idx: str) -> tuple[str | None, str] | None:
        """Return `(room_id, event_id)` for the most recent stored message with `ref_idx`."""
        row = self.conn.execute(
            """
            SELECT room_id, event_id FROM messages
            WHERE group_openid = ? AND ref_idx = ? AND event_id IS NOT NULL
            ORDER BY ts DESC, rowid DESC LIMIT 1
            """,
            (group_openid, ref_idx),
        ).fetchone()
        if not row:
            return None
        return (row["room_id"] or None, row["event_id"])

    def event_for_ref(self, group_openid: str, ref_idx: str) -> str | None:
        target = self.ref_target(group_openid, ref_idx)
        return target[1] if target else None

    def event_for_qq(self, qq_id: str) -> str | None:
        row = self.conn.execute(
            "SELECT event_id FROM messages WHERE qq_id = ?", (qq_id,)
        ).fetchone()
        return row["event_id"] if row else None

    def qq_target(self, qq_id: str) -> tuple[str | None, str] | None:
        """Return `(room_id, event_id)` for a stored QQ message ID."""
        row = self.conn.execute(
            "SELECT room_id, event_id FROM messages WHERE qq_id = ? AND event_id IS NOT NULL",
            (qq_id,),
        ).fetchone()
        if not row:
            return None
        return (row["room_id"] or None, row["event_id"])

    def set_media_target(
        self, group_openid: str, filename: str, room_id: str, event_id: str
    ) -> None:
        key = filename.strip().lower()
        if not group_openid or not key or not room_id or not event_id:
            return
        if not _HASH_MEDIA_FILENAME_RE.match(key):
            return
        self.conn.execute(
            """
            INSERT INTO media_refs(group_openid, filename, room_id, event_id, ts)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(group_openid, filename) DO UPDATE SET
                room_id = excluded.room_id,
                event_id = excluded.event_id,
                ts = excluded.ts
            """,
            (group_openid, key, room_id, event_id, int(time.time())),
        )
        self.conn.commit()

    def media_target(self, group_openid: str, filename: str) -> tuple[str, str] | None:
        key = filename.strip().lower()
        if not group_openid or not key or not _HASH_MEDIA_FILENAME_RE.match(key):
            return None
        row = self.conn.execute(
            "SELECT room_id, event_id FROM media_refs WHERE group_openid = ? AND filename = ?",
            (group_openid, key),
        ).fetchone()
        if not row:
            return None
        return (row["room_id"], row["event_id"])

    def sent_count(self, event_id: str) -> int:
        """QQ messages posted for a Matrix event (a long text posts several)."""
        return self.conn.execute(
            "SELECT count(*) FROM messages WHERE event_id = ? AND direction = 'matrix'",
            (event_id,),
        ).fetchone()[0]

    def qq_messages_for_event(self, event_id: str) -> list[sqlite3.Row]:
        """Every QQ message a Matrix event was sent as (including translations), in send order."""
        return self.conn.execute(
            "SELECT * FROM messages WHERE event_id = ? AND direction IN ('matrix', 'translation') ORDER BY rowid",
            (event_id,),
        ).fetchall()

    def last_group_message(self, group_openid: str) -> tuple[str, str | None] | None:
        """Return `(direction, event_id)` for the most recent stored message in `group_openid`."""
        row = self.conn.execute(
            "SELECT direction, event_id FROM messages WHERE group_openid = ? ORDER BY rowid DESC LIMIT 1",
            (group_openid,),
        ).fetchone()
        return (row["direction"], row["event_id"]) if row else None

    def forget_messages(self, qq_ids: list[str]) -> None:
        params = [(qq_id,) for qq_id in qq_ids]
        self.conn.executemany("DELETE FROM messages WHERE qq_id = ?", params)
        self.conn.executemany("DELETE FROM message_events WHERE qq_id = ?", params)

    def media_progress(self, event_id: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT labels_sent, labels_done, media_sent, done, sent_mxcs FROM media_progress WHERE event_id = ?",
            (event_id,),
        ).fetchone()

    def note_media_progress(
        self,
        event_id: str,
        *,
        labels_sent: int | None = None,
        labels_done: bool | None = None,
        media_sent: int | None = None,
        media_mxc: str | None = None,
        media_total: int | None = None,
        done: bool | None = None,
    ) -> None:
        if not event_id:
            return
        row = self.media_progress(event_id)
        cur_labels = int(row["labels_sent"]) if row else 0
        cur_labels_done = int(row["labels_done"]) if row else 0
        cur_media = int(row["media_sent"]) if row else 0
        cur_done = int(row["done"]) if row else 0
        cur_mxcs: list[str] = []
        if row and row["sent_mxcs"]:
            try:
                loaded = json.loads(row["sent_mxcs"])
                if isinstance(loaded, list):
                    cur_mxcs = [m for m in loaded if isinstance(m, str)]
            except (TypeError, ValueError):
                cur_mxcs = []
        if labels_sent is not None:
            cur_labels = max(cur_labels, labels_sent)
        if labels_done is not None:
            cur_labels_done = 1 if labels_done else cur_labels_done
        if media_mxc:
            if media_mxc not in cur_mxcs:
                cur_mxcs.append(media_mxc)
            cur_media = max(cur_media, len(cur_mxcs))
            if media_total is not None and len(cur_mxcs) >= media_total:
                cur_done = 1
        if media_sent is not None:
            cur_media = max(cur_media, media_sent)
        if done is not None:
            cur_done = 1 if done else cur_done
        self.conn.execute(
            """
            INSERT INTO media_progress(
                event_id, labels_sent, labels_done, media_sent, done, sent_mxcs, ts
            )
            VALUES(?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(event_id) DO UPDATE SET
                labels_sent = excluded.labels_sent,
                labels_done = excluded.labels_done,
                media_sent = excluded.media_sent,
                done = excluded.done,
                sent_mxcs = excluded.sent_mxcs,
                ts = excluded.ts
            """,
            (
                event_id,
                cur_labels,
                cur_labels_done,
                cur_media,
                cur_done,
                json.dumps(cur_mxcs),
                int(time.time()),
            ),
        )

    # -- edits and redactions -------------------------------------------------

    def supersede(self, event_id: str, kind: str) -> None:
        """Record that an event was edited or redacted, so its old text is never sent again."""
        self.conn.execute(
            """
            INSERT INTO superseded(event_id, kind, ts) VALUES(?, ?, ?)
            ON CONFLICT(event_id) DO UPDATE SET
                kind = CASE WHEN superseded.kind = 'redacted' THEN 'redacted' ELSE excluded.kind END,
                ts = excluded.ts
            """,
            (event_id, kind, int(time.time())),
        )

    def link_file(self, event_id: str, mxc: str, filename: str, days: int) -> str:
        """The token under which a file can be fetched for some days; the same one when asked again."""
        now = int(time.time())
        self.conn.execute("DELETE FROM file_links WHERE expires < ?", (now,))
        row = self.conn.execute(
            """
            INSERT INTO file_links(token, event_id, mxc, filename, expires) VALUES(?, ?, ?, ?, ?)
            ON CONFLICT(event_id, mxc) DO UPDATE SET expires = excluded.expires
            RETURNING token
            """,
            (secrets.token_urlsafe(24), event_id, mxc, filename, now + days * 86_400),
        ).fetchone()
        return row["token"]

    def linked_file(self, token: str) -> sqlite3.Row | None:
        """The file behind a token, unless its time is over or its message was taken back."""
        return self.conn.execute(
            """
            SELECT mxc, filename FROM file_links WHERE token = ? AND expires >= ? AND NOT EXISTS
                (SELECT 1 FROM superseded WHERE event_id = file_links.event_id AND kind = 'redacted')
            """,
            (token, int(time.time())),
        ).fetchone()

    def superseded(self, event_id: str) -> str | None:
        row = self.conn.execute(
            "SELECT kind FROM superseded WHERE event_id = ?", (event_id,)
        ).fetchone()
        return row["kind"] if row else None

    def hold(self, event_id: str) -> None:
        """Record that an event was left out of QQ on purpose, so that answers to it can be left out too."""
        self.conn.execute(
            "INSERT OR IGNORE INTO held(event_id, ts) VALUES(?, ?)", (event_id, int(time.time()))
        )

    def held(self, event_id: str) -> bool:
        return self.conn.execute(
            "SELECT 1 FROM held WHERE event_id = ?", (event_id,)
        ).fetchone() is not None

    def edit_done(self, edit_id: str) -> bool:
        return self.conn.execute(
            "SELECT 1 FROM edits WHERE edit_id = ?", (edit_id,)
        ).fetchone() is not None

    def mark_edit_done(self, edit_id: str, target: str, sent_ts: int = 0) -> None:
        """Record an edit as applied; `sent_ts` is when its author made it, to order edits."""
        self.conn.execute(
            "INSERT OR IGNORE INTO edits(edit_id, target, ts, sent_ts) VALUES(?, ?, ?, ?)",
            (edit_id, target, int(time.time()), sent_ts),
        )

    def newest_edit(self, target: str) -> int:
        """When the newest edit applied to an event was made, or 0."""
        row = self.conn.execute(
            "SELECT max(sent_ts) AS ts FROM edits WHERE target = ?", (target,)
        ).fetchone()
        return int(row["ts"] or 0)

    def qq_for_event(self, event_id: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM messages WHERE event_id = ? AND direction = 'matrix'",
            (event_id,),
        ).fetchone()

    # -- replayed history -------------------------------------------------

    def mark_relayed(
        self, event_id: str, qq_id: str, group_openid: str, room_id: str
    ) -> None:
        """Record an event carried to QQ inside a batch message."""
        self.conn.execute(
            """
            INSERT INTO relayed(event_id, qq_id, group_openid, room_id, ts)
            VALUES(?, ?, ?, ?, ?)
            ON CONFLICT(event_id) DO NOTHING
            """,
            (event_id, qq_id, group_openid, room_id, int(time.time())),
        )

    def relayed_qq(self, event_id: str) -> str | None:
        row = self.conn.execute(
            "SELECT qq_id FROM relayed WHERE event_id = ?", (event_id,)
        ).fetchone()
        return row["qq_id"] if row else None

    def relayed_count(self) -> int:
        return self.conn.execute("SELECT count(*) FROM relayed").fetchone()[0]

    # -- faces ------------------------------------------------------------

    def face_mxc(self, face_id: int) -> str | None:
        asset = self.face_asset(face_id)
        return asset.mxc if asset else None

    def face_asset(self, face_id: int) -> FaceAsset | None:
        row = self.conn.execute(
            "SELECT mxc, mimetype, width, height, size FROM faces WHERE face_id = ?",
            (face_id,),
        ).fetchone()
        if not row:
            return None
        return FaceAsset(
            mxc=row["mxc"],
            mimetype=row["mimetype"] or "image/png",
            width=int(row["width"] or 0),
            height=int(row["height"] or 0),
            size=int(row["size"] or 0),
        )

    def set_face(
        self,
        face_id: int,
        mxc: str,
        *,
        mimetype: str = "image/png",
        width: int = 0,
        height: int = 0,
        size: int = 0,
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO faces(face_id, mxc, mimetype, width, height, size, updated)
            VALUES(?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(face_id) DO UPDATE SET
                mxc = excluded.mxc,
                mimetype = excluded.mimetype,
                width = excluded.width,
                height = excluded.height,
                size = excluded.size,
                updated = excluded.updated
            """,
            (face_id, mxc, mimetype, width, height, size, int(time.time())),
        )

    def clear_faces(self) -> None:
        self.conn.execute("DELETE FROM faces")

    def meta(self, key: str) -> str | None:
        row = self.conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None

    def set_meta(self, key: str, value: str) -> None:
        self.conn.execute(
            """
            INSERT INTO meta(key, value) VALUES(?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (key, value),
        )

    # -- expanded tweets --------------------------------------------------

    def tweet_recent(self, group_openid: str, status_id: str, seconds: int) -> bool:
        """Whether this group already got the post within `seconds`."""
        row = self.conn.execute(
            "SELECT 1 FROM tweets WHERE group_openid = ? AND status_id = ? AND ts >= ?",
            (group_openid, status_id, int(time.time()) - seconds),
        ).fetchone()
        return row is not None

    def mark_tweet(self, group_openid: str, status_id: str) -> None:
        now = int(time.time())
        # A day is far longer than the duplicate window; keeping the table
        # small costs one delete per expansion.
        self.conn.execute("DELETE FROM tweets WHERE ts < ?", (now - 86_400,))
        self.conn.execute(
            """
            INSERT INTO tweets(group_openid, status_id, ts) VALUES(?, ?, ?)
            ON CONFLICT(group_openid, status_id) DO UPDATE SET ts = excluded.ts
            """,
            (group_openid, status_id, now),
        )

    # -- Open Graph previews ----------------------------------------------

    def og_recent(self, group_openid: str, url_key: str, seconds: int) -> bool:
        """Whether this group already got an OG preview for `url_key` within `seconds`."""
        row = self.conn.execute(
            "SELECT 1 FROM og_previews WHERE group_openid = ? AND url_key = ? AND ts >= ?",
            (group_openid, url_key, int(time.time()) - seconds),
        ).fetchone()
        return row is not None

    def mark_og(self, group_openid: str, url_key: str) -> None:
        now = int(time.time())
        self.conn.execute("DELETE FROM og_previews WHERE ts < ?", (now - 86_400,))
        self.conn.execute(
            """
            INSERT INTO og_previews(group_openid, url_key, ts) VALUES(?, ?, ?)
            ON CONFLICT(group_openid, url_key) DO UPDATE SET ts = excluded.ts
            """,
            (group_openid, url_key, now),
        )

    # -- transactions -----------------------------------------------------

    def accept_transaction(self, txn_id: str, events: list[dict]) -> list[int] | None:
        """Record a transaction and keep its events until they reach QQ.

        Returns each event's pending id, or None for a transaction already seen.
        Both happen in one database transaction, so a crash cannot lose events
        the homeserver was told were delivered.
        """
        now = int(time.time())
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            if self.conn.execute(
                "SELECT 1 FROM transactions WHERE txn_id = ?", (txn_id,)
            ).fetchone():
                self.conn.execute("COMMIT")
                return None
            self.conn.execute(
                "INSERT INTO transactions(txn_id, ts) VALUES(?, ?)", (txn_id, now)
            )
            seqs = [
                self.conn.execute(
                    "INSERT INTO pending(event, ts) VALUES(?, ?)",
                    (json.dumps(event, ensure_ascii=False), now),
                ).lastrowid
                for event in events
            ]
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        return seqs

    def claim_pending(
        self,
        *,
        max_age: int,
        max_attempts: int,
        idle: int = 0,
        busy: set[int] | frozenset[int] = frozenset(),
    ) -> list[tuple[int, dict]]:
        """Unfinished events to try again, oldest first, counting the attempt.

        Rows older than `max_age` or tried `max_attempts` times are dropped;
        rows received less than `idle` seconds ago, or in `busy`, are left alone.
        """
        now = int(time.time())
        dropped = self.conn.execute(
            "DELETE FROM pending WHERE ts < ? OR attempts >= ?",
            (now - max_age, max_attempts),
        ).rowcount
        rows = [
            row
            for row in self.conn.execute(
                "SELECT seq, event FROM pending WHERE ts <= ? ORDER BY seq",
                (now - idle,),
            )
            if row["seq"] not in busy
        ]
        for row in rows:
            self.conn.execute(
                "UPDATE pending SET attempts = attempts + 1 WHERE seq = ?", (row["seq"],)
            )
        self.dropped_pending = dropped
        return [(row["seq"], json.loads(row["event"])) for row in rows]

    # -- posts of a bot that QQ does not let in ----------------------------

    def keep_waiting(self, event: dict, ts: int) -> None:
        self.conn.execute(
            "INSERT INTO waiting(event_id, sender, event, ts) VALUES(?, ?, ?, ?) "
            "ON CONFLICT(event_id) DO UPDATE SET event = excluded.event",
            (event["event_id"], event["sender"], json.dumps(event, ensure_ascii=False), ts),
        )

    def waiting(self, senders: tuple[str, ...]) -> list[dict]:
        """The events of these senders that wait, in the order they were sent."""
        marks = ",".join("?" * len(senders))
        return [
            json.loads(row["event"])
            for row in self.conn.execute(
                f"SELECT event FROM waiting WHERE sender IN ({marks}) ORDER BY ts, rowid", senders
            )
        ]

    def waiting_event(self, event_id: str) -> dict | None:
        row = self.conn.execute(
            "SELECT event FROM waiting WHERE event_id = ?", (event_id,)
        ).fetchone()
        return json.loads(row["event"]) if row else None

    def drop_waiting(self, event_id: str) -> None:
        self.conn.execute("DELETE FROM waiting WHERE event_id = ?", (event_id,))

    def release_waiting(self, event_id: str) -> int | None:
        """Move an event that waits to the pending ones, both or neither, and return its pending id."""
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            row = self.conn.execute(
                "SELECT event FROM waiting WHERE event_id = ?", (event_id,)
            ).fetchone()
            seq = None
            if row:
                self.conn.execute("DELETE FROM waiting WHERE event_id = ?", (event_id,))
                seq = self.conn.execute(
                    "INSERT INTO pending(event, ts) VALUES(?, ?)", (row["event"], int(time.time()))
                ).lastrowid
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        return seq

    def on_qq(self, event_id: str) -> bool:
        """Whether QQ has a Matrix event, either way."""
        return self.conn.execute(
            "SELECT 1 FROM messages WHERE event_id = ? UNION ALL SELECT 1 FROM message_events WHERE event_id = ? LIMIT 1",
            (event_id, event_id),
        ).fetchone() is not None

    def pending_event(self, seq: int) -> dict | None:
        row = self.conn.execute("SELECT event FROM pending WHERE seq = ?", (seq,)).fetchone()
        return json.loads(row["event"]) if row else None

    def finish_pending(self, seq: int) -> None:
        self.conn.execute("DELETE FROM pending WHERE seq = ?", (seq,))
