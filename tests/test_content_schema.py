"""Content (round 3) schema: posts.file_path may be NULL (text posts), new per-post columns,
and an existing database upgrades in place with every row, column, index and trigger kept."""

import json
import os
import sqlite3

import pytest

from config import DATABASE_PATH
from bot.database import Database, init_database

FIXTURE = os.path.join(os.path.dirname(__file__), "data", "round2_bot_data.sql")


def _fresh_file_from_dump(sql_path=FIXTURE):
    """Replace the test database with one made by the round-2 code (dumped to SQL)."""
    for suffix in ("", "-wal", "-shm"):
        if os.path.exists(DATABASE_PATH + suffix):
            os.remove(DATABASE_PATH + suffix)
    conn = sqlite3.connect(DATABASE_PATH)
    with open(sql_path) as f:
        conn.executescript(f.read())
    conn.commit()
    conn.close()


def _schema(conn, table="posts"):
    return {
        (kind, name): sql
        for kind, name, sql in conn.execute(
            "SELECT type, name, sql FROM sqlite_master WHERE tbl_name = ? AND sql IS NOT NULL", (table,))
    }


def _not_null(conn, column):
    return {row[1]: bool(row[3]) for row in conn.execute("PRAGMA table_info(posts)")}[column]


def test_new_database_allows_posts_without_a_file():
    conn = Database.get_connection()
    try:
        assert not _not_null(conn, "file_path")
        columns = {row[1] for row in conn.execute("PRAGMA table_info(posts)")}
    finally:
        conn.close()
    assert {"file_id", "file_unique_id", "buttons_json"} <= columns
    Database.add_user_channel(1, "-1001", "Alpha")
    post_id = Database.add_post(1, None, media_type="text", description="Hello", channel_id="-1001",
                                buttons_json='[[{"text": "Site", "url": "https://example.com"}]]')
    post = Database.get_post_by_id(post_id)
    assert post["file_path"] is None and post["media_type"] == "text"
    assert json.loads(post["buttons_json"]) == [[{"text": "Site", "url": "https://example.com"}]]


def test_round2_database_upgrades_in_place():
    _fresh_file_from_dump()
    conn = sqlite3.connect(DATABASE_PATH)
    old_rows = conn.execute("SELECT * FROM posts ORDER BY id").fetchall()
    old_columns = [row[1] for row in conn.execute("PRAGMA table_info(posts)")]
    old_schema = _schema(conn)
    assert _not_null(conn, "file_path")
    conn.close()

    init_database()

    conn = sqlite3.connect(DATABASE_PATH)
    try:
        assert not _not_null(conn, "file_path")
        new_columns = [row[1] for row in conn.execute("PRAGMA table_info(posts)")]
        # Every old column, in the same order, then the new ones
        assert new_columns[:len(old_columns)] == old_columns
        # other features add their own columns too; these three are content's
        assert {"file_id", "file_unique_id", "buttons_json"} <= set(new_columns[len(old_columns):])
        rows = conn.execute(f"SELECT {', '.join(old_columns)} FROM posts ORDER BY id").fetchall()
        assert rows == old_rows
        # Every index and trigger is back, unchanged
        new_schema = _schema(conn)
        for key, sql in old_schema.items():
            if key[0] != "table":
                assert new_schema.get(key) == sql, key
        assert ("trigger", "posts_forget_replaced_file_id") in new_schema
        # The id counter survives: post 5 was deleted, the next post is 6, not 5
        assert conn.execute("SELECT seq FROM sqlite_sequence WHERE name = 'posts'").fetchone()[0] == 5
        assert conn.execute("SELECT name FROM sqlite_master WHERE name = 'posts_content_rebuild'").fetchone() is None
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        conn.close()

    new_id = Database.add_post(42, None, media_type="text", description="Hi", channel_id="-1001")
    assert new_id == 6
    # The recurring-slot trigger still works on the rebuilt table
    conn = Database.get_connection()
    conn.execute("UPDATE posts SET scheduled_time = '2026-12-21T10:00:00+02:00' WHERE id = 3")
    conn.commit()
    slot = conn.execute("SELECT recurring_slot_time FROM posts WHERE id = 3").fetchone()[0]
    conn.close()
    assert slot == "2026-12-20T10:00:00+02:00"
    # The batch reference (a foreign key) is kept and still enforced
    conn = Database.get_connection()
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE posts SET batch_id = 999 WHERE id = 4")
    conn.close()


def test_upgrade_runs_once_and_again_is_a_no_op():
    _fresh_file_from_dump()
    init_database()
    conn = sqlite3.connect(DATABASE_PATH)
    first = _schema(conn)
    conn.close()
    init_database()
    conn = sqlite3.connect(DATABASE_PATH)
    try:
        assert _schema(conn) == first
        assert conn.execute("SELECT COUNT(*) FROM posts").fetchone()[0] == 4
    finally:
        conn.close()


def test_failed_upgrade_leaves_the_old_table(monkeypatch):
    """An error at the very end (after the copy, drop and rename) rolls the whole rebuild back."""
    _fresh_file_from_dump()
    import bot.database as database

    monkeypatch.setattr(database, "_posts_file_path_not_null", lambda conn: True)
    with pytest.raises(RuntimeError):
        init_database()
    monkeypatch.undo()

    conn = sqlite3.connect(DATABASE_PATH)
    try:
        assert _not_null(conn, "file_path")
        assert conn.execute("SELECT COUNT(*) FROM posts").fetchone()[0] == 4
        assert conn.execute("SELECT name FROM sqlite_master WHERE name = 'posts_content_rebuild'").fetchone() is None
        assert ("trigger", "posts_keep_recurring_slot") in _schema(conn)
        assert ("index", "idx_posts_status_sched") in _schema(conn)
    finally:
        conn.close()
    init_database()  # and the next start upgrades it
    conn = sqlite3.connect(DATABASE_PATH)
    assert not _not_null(conn, "file_path")
    conn.close()


def test_replacing_a_posts_file_forgets_its_file_id():
    Database.add_user_channel(1, "-1001", "Alpha")
    post_id = Database.add_post(1, "/tmp/a.jpg", channel_id="-1001", file_id="AgAD1", file_unique_id="u1")
    conn = Database.get_connection()
    conn.execute("UPDATE posts SET file_path = '/tmp/b.jpg' WHERE id = ?", (post_id,))
    conn.commit()
    conn.close()
    post = Database.get_post_by_id(post_id)
    assert post["file_id"] is None and post["file_unique_id"] is None
    # A change that brings its own file id keeps it
    conn = Database.get_connection()
    conn.execute("UPDATE posts SET file_path = '/tmp/c.jpg', file_id = 'AgAD2' WHERE id = ?", (post_id,))
    conn.commit()
    conn.close()
    assert Database.get_post_by_id(post_id)["file_id"] == "AgAD2"


def test_backups_keep_text_posts_file_ids_and_buttons():
    Database.add_user_channel(1, "-1001", "Alpha")
    buttons = '[[{"text": "Site", "url": "https://example.com"}]]'
    text_id = Database.add_post(1, None, media_type="text", description="Hello world", channel_id="-1001",
                                caption_entities='[{"type": "bold", "offset": 0, "length": 5}]',
                                buttons_json=buttons)
    big_id = Database.add_post(1, None, media_type="video", channel_id="-1001", file_id="BAAD", file_unique_id="u9")
    assert "buttons_json" in Database.BACKUP_POST_FIELDS and "file_id" in Database.BACKUP_POST_FIELDS
    assert Database.save_backup(1, "b")
    conn = Database.get_connection()
    conn.execute("DELETE FROM posts")
    conn.commit()
    conn.close()

    result = Database.restore_backup_detailed(1, backup_name="b")

    assert result["ok"] and result["restored"] == 2 and result["missing_skipped"] == 0
    restored = [Database.get_post_by_id(i) for i in result["restored_ids"]]
    text = next(p for p in restored if p["media_type"] == "text")
    assert text["description"] == "Hello world" and text["buttons_json"] == buttons
    assert text["status"] == "pending" and text["caption_entities"]
    big = next(p for p in restored if p["media_type"] == "video")
    assert big["file_id"] == "BAAD" and big["file_unique_id"] == "u9" and big["status"] == "pending"
    assert {text_id, big_id}.isdisjoint(result["restored_ids"])


def _backup_and_restore_album(items):
    Database.add_user_channel(1, "-1001", "Alpha")
    Database.add_post(1, None, media_type="album", channel_id="-1001",
                      media_bundle_json=json.dumps(items))
    assert Database.save_backup(1, "albums")
    conn = Database.get_connection()
    conn.execute("DELETE FROM posts")
    conn.commit()
    conn.close()
    return Database.restore_backup_detailed(1, backup_name="albums")


def test_backups_restore_an_album_kept_only_on_telegram():
    items = [{"media_type": "photo", "file_path": None, "file_id": "AgAD1"},
             {"media_type": "video", "file_path": None, "file_id": "BAAD2"}]

    result = _backup_and_restore_album(items)

    assert result["ok"] and result["restored"] == 1 and result["missing_skipped"] == 0
    (post,) = [Database.get_post_by_id(i) for i in result["restored_ids"]]
    assert post["status"] == "pending" and post["media_type"] == "album"
    assert [i["file_id"] for i in json.loads(post["media_bundle_json"])] == ["AgAD1", "BAAD2"]


def test_backups_skip_an_album_with_an_item_that_has_no_file_and_no_id():
    items = [{"media_type": "photo", "file_path": None, "file_id": "AgAD1"},
             {"media_type": "photo", "file_path": "/nowhere/gone.jpg"}]

    result = _backup_and_restore_album(items)

    assert result["restored"] == 0 and result["missing_skipped"] == 1
