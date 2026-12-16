"""Reuse old posts when a channel's queue runs low (evergreen): the core, the hourly refill,
the owner's notice, and the media cleanup keeping reusable posts' files."""

import asyncio
import json
import os
import sqlite3
from datetime import timedelta

import pytest

from bot import evergreen
from bot.database import Database, init_database, serialize_dt
from bot.utils import cleanup_old_media_files, get_current_kyiv_time
from publisher_fakes import CHANNEL, USER, FakeBot, insert_post, publisher, raw
from publisher_fakes import media_file as _media_file

NOW = get_current_kyiv_time()
_names = iter(range(10**6))


def media_file():
    # The shared helper names files by count, so a removed file's name comes back; keep names unique.
    return _media_file(f"evergreen_{next(_names)}.jpg")


def album_columns(size):
    items = [{"file_path": media_file(), "media_type": "photo"} for _ in range(size)]
    return {"media_type": "album", "file_path": items[0]["file_path"], "media_bundle_json": json.dumps(items)}


def _published(days_ago=40, channel_id=CHANNEL, reuse=True, user_id=USER, **cols):
    """A post published `days_ago` days ago, marked for reuse unless told otherwise."""
    cols.setdefault("file_path", media_file())
    return insert_post(
        status="posted", posted_at=serialize_dt(NOW - timedelta(days=days_ago)), channel_id=channel_id,
        user_id=user_id, evergreen=1 if reuse else 0, **cols,
    )


def _turn_on(threshold=3, min_days=30, channel_id=CHANNEL, user_id=USER):
    Database.add_user_channel(user_id, channel_id, "Alpha")
    assert evergreen.update_settings(user_id, channel_id, enabled=True, threshold=threshold, min_days=min_days)


def _status(post_id):
    return raw(post_id, "status", "scheduled_time")


# --- settings -------------------------------------------------------------------------


def test_settings_default_off_and_only_the_owner_changes_them():
    Database.add_user_channel(USER, CHANNEL, "Alpha")
    assert evergreen.get_settings(USER, CHANNEL) == {
        "enabled": False, "threshold": 3, "min_days": 30, "channel_name": "Alpha",
    }
    assert evergreen.update_settings(USER, CHANNEL, enabled=True, threshold=5, min_days=60)
    assert evergreen.get_settings(USER, CHANNEL)["threshold"] == 5
    assert evergreen.update_settings(2, CHANNEL, enabled=False) is False
    assert evergreen.get_settings(2, CHANNEL) is None
    with pytest.raises(ValueError):
        evergreen.update_settings(USER, CHANNEL, threshold=4)
    assert evergreen.enabled_channels() == [{"user_id": USER, "channel_id": CHANNEL, "channel_name": "Alpha"}]


def _columns(table):
    conn = Database.get_connection()
    try:
        return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
    finally:
        conn.close()


def test_old_databases_get_the_columns():
    conn = Database.get_connection()
    for table, column in (("posts", "evergreen"), ("user_channels", "evergreen_enabled"),
                          ("user_channels", "evergreen_threshold"), ("user_channels", "evergreen_min_days")):
        conn.execute(f"ALTER TABLE {table} DROP COLUMN {column}")  # as a database from before this feature
    conn.commit()
    conn.close()
    assert "evergreen" not in _columns("posts")

    init_database()

    assert "evergreen" in _columns("posts")
    assert {"evergreen_enabled", "evergreen_threshold", "evergreen_min_days"} <= _columns("user_channels")
    init_database()  # running the migration again is harmless
    assert "evergreen" in Database.BACKUP_POST_FIELDS  # the mark survives a backup and restore
    assert "evergreen" in Database.BACKUP_POST_FIELDS


def test_marking_posts():
    _turn_on()
    mine = _published(reuse=False)
    recurring = _published(reuse=False, is_recurring=1, recurring_interval_hours=24)
    theirs = _published(reuse=False, user_id=2)

    assert evergreen.set_post_reuse(USER, mine, True) is True
    assert evergreen.set_post_reuse(USER, recurring, True) is None
    assert evergreen.set_post_reuse(USER, theirs, True) is None
    assert raw(theirs, "evergreen") == (0,)

    other = _published(reuse=False)
    assert evergreen.set_channel_reuse(USER, CHANNEL, True) == 1  # `other`; recurring stays out
    assert raw(other, "evergreen") == (1,) and raw(recurring, "evergreen") == (0,)
    assert evergreen.set_channel_reuse(USER, CHANNEL, False) == 2


# --- refill ---------------------------------------------------------------------------


def test_refill_tops_up_to_the_threshold_oldest_published_first():
    _turn_on(threshold=3)
    insert_post(scheduled=NOW + timedelta(days=1))  # one post still to go
    newest = _published(days_ago=35)
    oldest = _published(days_ago=90)
    middle = _published(days_ago=60)

    result = evergreen.refill_queue(USER, CHANNEL, now=NOW)

    assert result["post_ids"] == [oldest, middle]
    assert result["upcoming"] == 1 and result["threshold"] == 3
    assert _status(oldest) == ("pending", None) and _status(middle) == ("pending", None)
    assert _status(newest)[0] == "posted"
    # Behind the queue already there, in publication order.
    queued_later = Database.add_post(USER, media_file(), mode=1, channel_id=CHANNEL)
    order = [post["id"] for post in Database.get_pending_posts(USER, CHANNEL, unscheduled_only=True)]
    assert order.index(oldest) < order.index(middle)
    assert set(order) == {oldest, middle, queued_later}
    # The queue is full now: nothing more goes back.
    assert evergreen.refill_queue(USER, CHANNEL, now=NOW)["post_ids"] == []


def test_refill_respects_min_days_the_flag_and_the_opt_in():
    _turn_on(threshold=5, min_days=30)
    too_recent = _published(days_ago=10)
    not_marked = _published(days_ago=100, reuse=False)
    other_channel = _published(days_ago=100, channel_id="-1002")
    recurring = _published(days_ago=100, is_recurring=1, recurring_interval_hours=24)
    assert evergreen.refill_queue(USER, CHANNEL, now=NOW)["post_ids"] == []

    ready = _published(days_ago=31)
    evergreen.update_settings(USER, CHANNEL, enabled=False)
    assert evergreen.refill_queue(USER, CHANNEL, now=NOW)["post_ids"] == []
    evergreen.update_settings(USER, CHANNEL, enabled=True)
    assert evergreen.refill_queue(USER, CHANNEL, now=NOW)["post_ids"] == [ready]
    for post_id in (too_recent, not_marked, other_channel, recurring):
        assert _status(post_id)[0] == "posted"


def test_refill_skips_posts_whose_media_is_gone():
    _turn_on(threshold=5)
    gone = _published(days_ago=90)
    os.remove(raw(gone, "file_path")[0])
    album = _published(days_ago=80, **album_columns(2))
    broken_album = _published(days_ago=70, **album_columns(2))
    os.remove(json.loads(raw(broken_album, "media_bundle_json")[0])[1]["file_path"])
    single = _published(days_ago=60)

    assert evergreen.refill_queue(USER, CHANNEL, now=NOW)["post_ids"] == [album, single]
    assert _status(gone)[0] == "posted" and _status(broken_album)[0] == "posted"


def test_a_file_id_column_makes_a_post_without_its_file_reusable():
    # Another feature adds posts.file_id; where it exists, a stored id stands in for the file.
    conn = Database.get_connection()
    try:
        conn.execute("ALTER TABLE posts ADD COLUMN file_id TEXT")
        conn.commit()
    except sqlite3.OperationalError:
        pass  # the column is already there
    conn.close()
    _turn_on(threshold=5)
    by_id = _published(days_ago=90, file_id="AgACAgIAAx")
    os.remove(raw(by_id, "file_path")[0])
    nothing = _published(days_ago=80)
    os.remove(raw(nothing, "file_path")[0])
    items = [{"file_path": "/nowhere/a.jpg", "media_type": "photo", "file_id": "AgAC1"},
             {"file_path": media_file(), "media_type": "photo"}]
    album = _published(days_ago=70, media_type="album", file_path=items[0]["file_path"],
                       media_bundle_json=json.dumps(items))

    assert evergreen.refill_queue(USER, CHANNEL, now=NOW)["post_ids"] == [by_id, album]
    assert evergreen.media_available({"file_path": "", "media_type": "text"}) is True


def test_a_re_queued_post_is_an_ordinary_queued_post_again():
    _turn_on(threshold=1)
    post_id = _published(days_ago=40, retry_count=2, failure_reason="old", cleanup_date=serialize_dt(NOW))

    assert evergreen.refill_queue(USER, CHANNEL, now=NOW)["post_ids"] == [post_id]
    status, retry, reason, cleanup, mark = raw(post_id, "status", "retry_count", "failure_reason",
                                               "cleanup_date", "evergreen")
    assert (status, retry, reason, cleanup, mark) == ("pending", 0, None, None, 1)
    assert [p["id"] for p in Database.get_pending_posts(USER, CHANNEL, unscheduled_only=True)] == [post_id]


# --- the hourly job ---------------------------------------------------------------------


def test_hourly_refill_requeues_and_tells_the_owner():
    _turn_on(threshold=2)
    first = _published(days_ago=50)
    second = _published(days_ago=45)
    bot = FakeBot()

    asyncio.run(publisher(bot)._refill_evergreen_queues())

    assert _status(first)[0] == "pending" and _status(second)[0] == "pending"
    (chat_id, text, kwargs), = bot.messages
    assert chat_id == USER and kwargs["parse_mode"] == "HTML"
    assert "2 older posts" in text and f"#{first}" in text and f"#{second}" in text
    assert "Alpha" in text
    buttons = [b.callback_data for row in kwargs["reply_markup"].inline_keyboard for b in row]
    assert "upload_done" in buttons


def test_hourly_refill_escapes_the_channel_name_and_skips_users_off_the_allowlist(monkeypatch):
    import config
    _published(days_ago=50)
    Database.add_user_channel(USER, CHANNEL, "<b>Tom & Jerry</b>")  # renames the channel
    evergreen.update_settings(USER, CHANNEL, enabled=True, threshold=1)
    Database.add_user_channel(2, "-1002", "Other")
    evergreen.update_settings(2, "-1002", enabled=True, threshold=1)
    theirs = _published(days_ago=50, user_id=2, channel_id="-1002")
    monkeypatch.setattr(config, "ALLOWED_USER_IDS", {USER})
    bot = FakeBot()

    asyncio.run(publisher(bot)._refill_evergreen_queues())

    (chat_id, text, _kwargs), = bot.messages
    assert chat_id == USER
    assert "&lt;b&gt;Tom &amp; Jerry&lt;/b&gt;" in text
    assert _status(theirs)[0] == "posted"


def test_hourly_refill_says_nothing_when_nothing_was_requeued():
    _turn_on(threshold=1)
    insert_post(scheduled=NOW + timedelta(days=1))
    _published(days_ago=50)
    bot = FakeBot()
    asyncio.run(publisher(bot)._refill_evergreen_queues())
    assert bot.messages == []


def test_the_reminder_check_refills_first(monkeypatch):
    calls = []
    p = publisher(FakeBot())

    async def refill():
        calls.append("refill")

    monkeypatch.setattr(p, "_refill_evergreen_queues", refill)
    monkeypatch.setattr(Database, "get_users_for_reminders", staticmethod(lambda: calls.append("remind") or []))
    asyncio.run(p._check_and_send_reminders())
    assert calls == ["refill", "remind"]


def test_a_failing_refill_does_not_stop_the_others(monkeypatch):
    _turn_on(threshold=1)
    Database.add_user_channel(USER, "-1002", "Beta")
    evergreen.update_settings(USER, "-1002", enabled=True, threshold=1)
    good = _published(days_ago=50, channel_id="-1002")
    real = evergreen.refill_queue

    def flaky(user_id, channel_id, now=None):
        if channel_id == CHANNEL:
            raise RuntimeError("disk on fire")
        return real(user_id, channel_id, now)

    monkeypatch.setattr(evergreen, "refill_queue", flaky)
    asyncio.run(publisher(FakeBot())._refill_evergreen_queues())
    assert _status(good)[0] == "pending"


# --- publishing and cleanup ---------------------------------------------------------------


def test_media_cleanup_keeps_the_files_of_posts_marked_for_reuse():
    keep = _published(days_ago=10)
    drop = _published(days_ago=10, reuse=False)
    keep_path, drop_path = raw(keep, "file_path")[0], raw(drop, "file_path")[0]

    cleanup_old_media_files()

    assert os.path.exists(keep_path)
    assert not os.path.exists(drop_path)
    assert raw(keep, "cleanup_date") == (None,)


def test_media_cleanup_keeps_a_file_shared_with_a_post_marked_for_reuse():
    shared = media_file()
    _published(days_ago=10, file_path=shared)
    other = _published(days_ago=10, file_path=shared, reuse=False)

    cleanup_old_media_files()

    assert os.path.exists(shared)
    assert raw(other, "cleanup_date") == (None,)  # tried again once no reusable post needs it


def test_unmarking_lets_cleanup_remove_the_file():
    post_id = _published(days_ago=10)
    path = raw(post_id, "file_path")[0]
    evergreen.set_post_reuse(USER, post_id, False)
    cleanup_old_media_files()
    assert not os.path.exists(path)


def test_a_reused_post_is_published_again_and_keeps_its_mark(monkeypatch):
    async def instant(seconds, *args, **kwargs):
        return None
    monkeypatch.setattr(asyncio, "sleep", instant)
    _turn_on(threshold=1)
    post_id = _published(days_ago=40)
    evergreen.refill_queue(USER, CHANNEL, now=NOW)
    when = NOW + timedelta(seconds=5)
    conn = Database.get_connection()
    conn.execute("UPDATE posts SET scheduled_time = ? WHERE id = ?", (serialize_dt(when), post_id))
    conn.commit()
    conn.close()
    bot = FakeBot()

    asyncio.run(publisher(bot)._post_to_channel(post_id, when))

    status, posted_at, mark = raw(post_id, "status", "posted_at", "evergreen")
    assert status == "posted" and mark == 1
    assert posted_at > serialize_dt(NOW - timedelta(minutes=1))
    assert bot.sends() == ["send_photo"]
