from qq_bridge.store import Store


def test_members_and_messages(tmp_path):
    store = Store(tmp_path / "state.sqlite3")
    store.set_member("G", "M", "小明", "member")
    assert store.member_name("G", "M") == "小明"
    store.add_message("Q1", "G", "!r:x", "$e", "REF1", "qq")
    assert store.ref_target("G", "REF1") == ("!r:x", "$e")
    assert store.event_for_ref("G", "REF1") == "$e"
    assert store.event_for_qq("Q1") == "$e"
    assert store.qq_for_event("$e") is None
    store.add_message("Q2", "G", "!r:x", "$e2", "REF2", "matrix")
    assert store.qq_for_event("$e2")["qq_id"] == "Q2"
    store.add_message("Q3", "G", None, "$e3", "REF3", "matrix")
    assert store.ref_target("G", "REF3") == (None, "$e3")
    store.add_message("Q3", "G", "!filled:x", None, None, "matrix")
    assert store.ref_target("G", "REF3") == ("!filled:x", "$e3")
    store.add_message("Q3", "G", None, None, None, "matrix")
    assert store.ref_target("G", "REF3") == ("!filled:x", "$e3")
    store.add_message("Q4", "G", "!r2:x", "$e4", "REF2", "matrix")
    assert store.ref_target("G", "REF2") == ("!r2:x", "$e4")
    assert store.ref_target("OTHER_G", "REF2") is None
    store.close()


def test_replayed_history_is_recorded_once(tmp_path):
    store = Store(tmp_path / "state.sqlite3")
    assert store.relayed_count() == 0
    store.mark_relayed("$e", "QB", "G", "!r:x")
    assert store.relayed_qq("$e") == "QB"
    assert store.relayed_count() == 1
    store.mark_relayed("$e", "QC", "G", "!r:x")
    assert store.relayed_qq("$e") == "QB"
    store.close()


def test_transaction_dedup(tmp_path):
    store = Store(tmp_path / "state.sqlite3")
    assert store.accept_transaction("t1", [{"event_id": "$a"}]) == [1]
    assert store.accept_transaction("t1", [{"event_id": "$a"}]) is None
    assert store.claim_pending(max_age=3600, max_attempts=3) == [(1, {"event_id": "$a"})]
    store.close()


def test_face_cache(tmp_path):
    store = Store(tmp_path / "state.sqlite3")
    assert store.face_mxc(0) is None
    store.set_face(0, "mxc://example.org/face")
    assert store.face_mxc(0) == "mxc://example.org/face"
    store.set_meta("face_source", "apng")
    assert store.meta("face_source") == "apng"
    store.clear_faces()
    assert store.face_mxc(0) is None
    store.close()


def test_pending_events_are_claimed_until_finished_or_given_up(tmp_path):
    store = Store(tmp_path / "s.sqlite3")
    first, second, third = store.accept_transaction(
        "t", [{"event_id": "$a"}, {"event_id": "$b"}, {"event_id": "$c"}]
    )
    store.finish_pending(first)
    claim = lambda **kw: [seq for seq, _ in store.claim_pending(max_age=3600, max_attempts=1, **kw)]
    assert claim(busy={third}) == [second]
    assert claim(idle=60) == []  # third arrived just now
    assert store.dropped_pending == 1  # second has used its one attempt
    assert claim() == [third]
    store.conn.execute("UPDATE pending SET ts = ts - 7200")
    assert claim() == []
    assert store.conn.execute("SELECT count(*) FROM pending").fetchone()[0] == 0
    store.close()


def test_member_avatar_migrates_legacy_table_without_sha256(tmp_path):
    import sqlite3

    db = tmp_path / "legacy.sqlite3"
    conn = sqlite3.connect(str(db))
    conn.execute(
        """
        CREATE TABLE member_avatars (
            member_openid TEXT PRIMARY KEY,
            avatar_key TEXT NOT NULL,
            mxc TEXT NOT NULL,
            updated INTEGER NOT NULL
        )
        """
    )
    conn.execute(
        "INSERT INTO member_avatars(member_openid, avatar_key, mxc, updated) VALUES (?, ?, ?, ?)",
        ("U1", "https://thirdqq.qlogo.cn/g?b=oidb&k=1", "mxc://example.org/old", 100),
    )
    conn.commit()
    conn.close()

    store = Store(db)
    assert store.member_avatar("U1") == (
        "https://thirdqq.qlogo.cn/g?b=oidb&k=1",
        "mxc://example.org/old",
        100,
        "",
    )
    store.set_member_avatar("U1", "https://thirdqq.qlogo.cn/g?b=oidb&k=2", "mxc://example.org/old", "abc123")
    row = store.member_avatar("U1")
    assert row is not None
    assert row[0] == "https://thirdqq.qlogo.cn/g?b=oidb&k=2"
    assert row[1] == "mxc://example.org/old"
    assert row[3] == "abc123"
    store.close()


def test_members_migrates_legacy_table_and_tracks_last_ref(tmp_path):
    import sqlite3

    db = tmp_path / "legacy_members.sqlite3"
    conn = sqlite3.connect(str(db))
    conn.execute(
        """
        CREATE TABLE members (
            group_openid TEXT NOT NULL,
            member_openid TEXT NOT NULL,
            username TEXT,
            role TEXT,
            updated INTEGER NOT NULL,
            PRIMARY KEY (group_openid, member_openid)
        )
        """
    )
    conn.execute(
        "INSERT INTO members(group_openid, member_openid, username, role, updated) VALUES (?, ?, ?, ?, ?)",
        ("G", "ABC123", "渚", "member", 100),
    )
    conn.commit()
    conn.close()

    store = Store(db)
    assert store.member_last_ref("G", "abc123") is None
    store.set_member_last_ref("G", "ABC123", "REF-1")
    assert store.member_last_ref("G", "abc123") == "REF-1"
    refs = store.group_member_refs("G")
    assert len(refs) == 1 and refs[0][0] == "渚" and refs[0][1] == "REF-1"
    store.close()


def test_faces_migrates_legacy_table_and_stores_asset_metadata(tmp_path):
    import sqlite3
    from qq_bridge.store import FaceAsset

    db = tmp_path / "legacy_faces.sqlite3"
    conn = sqlite3.connect(str(db))
    conn.execute(
        """
        CREATE TABLE faces (
            face_id INTEGER PRIMARY KEY,
            mxc TEXT NOT NULL,
            updated INTEGER NOT NULL
        )
        """
    )
    conn.execute(
        "INSERT INTO faces(face_id, mxc, updated) VALUES (?, ?, ?)",
        (297, "mxc://example.org/old297", 100),
    )
    conn.commit()
    conn.close()

    store = Store(db)
    assert store.face_asset(297) == FaceAsset(
        mxc="mxc://example.org/old297",
        mimetype="image/png",
        width=0,
        height=0,
        size=0,
    )
    store.set_face(
        297,
        "mxc://example.org/gif297",
        mimetype="image/gif",
        width=128,
        height=128,
        size=45678,
    )
    assert store.face_mxc(297) == "mxc://example.org/gif297"
    assert store.face_asset(297) == FaceAsset(
        mxc="mxc://example.org/gif297",
        mimetype="image/gif",
        width=128,
        height=128,
        size=45678,
    )
    store.close()
