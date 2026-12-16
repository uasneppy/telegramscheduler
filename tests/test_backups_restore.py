"""Backups and restores of scheduled posts (/backup, /restore).

- A backup keeps everything a post needs: albums (every file, its media type),
  caption formatting (entities), recurring settings, queue order.
- Restoring the same backup twice with "Add" does not duplicate posts: each post
  carries a stable key, posts already present are skipped and counted.
- "Replace" deletes the replaced posts' media files that no other post uses.
- Buttons name backups by id, so any name works (no prefix can be mis-parsed)
  and callback data stays within Telegram's 64 bytes for any name length or script.
- Old backups (written before format 2) still restore.
- Creating and restoring a backup run off the event loop.
"""

from types import SimpleNamespace
import json
import os
import threading
from datetime import timedelta

import pytest
from handler_helpers import (
    FakeContext,
    FakeUser,
    RecordingScheduler,
    press,
    run,
    run_command,
    send_text,
)
from telegram import InputMediaPhoto, InputMediaVideo

from bot.database import Database, serialize_dt
from bot.utils import (
    get_current_kyiv_time,
    get_organized_media_path,
    get_user_disk_usage,
)

CH = "-1001"


@pytest.fixture
def user():
    u = FakeUser()
    Database.add_user_channel(u.id, CH, "Chan")
    return u


def _file(user_id, name, media_type='photo', data=b'x' * 100):
    folder, _ = get_organized_media_path(user_id, media_type)
    path = os.path.join(folder, name)
    with open(path, 'wb') as f:
        f.write(data)
    return path


def _when(days=1):
    return get_current_kyiv_time() + timedelta(days=days)


def _pending_rows(user_id):
    conn = Database.get_connection()
    rows = conn.execute(
        "SELECT id, file_path, media_type, media_bundle_json, caption_entities, description, status "
        "FROM posts WHERE user_id = ? AND status IN ('pending', 'failed') ORDER BY id",
        (user_id,)).fetchall()
    conn.close()
    return rows


def _backup_id(user_id, name):
    return next(b['id'] for b in Database.get_user_backups(user_id) if b['name'] == name)


def _buttons(markup):
    return [b for row in markup.inline_keyboard for b in row]


def _edit_markups(query):
    return [kw['reply_markup'] for kind, _text, kw in query.log if kind == 'edit' and kw.get('reply_markup')]


def _button(markup, text_part):
    return next(b for b in _buttons(markup) if text_part in b.text)


def _restore(user, name, how="add", ctx=None):
    """Press through /restore -> backup -> mode, as a user would; returns the last query."""
    ctx = ctx or FakeContext()
    msg = run(run_command(_restore_handler(), user, ctx))
    markup = msg.sent[-1][2]['reply_markup']
    label = f"📦 {name[:22]}..." if len(name) > 25 else f"📦 {name} ("
    pick = next(b for b in _buttons(markup) if b.text.startswith(label))
    query = run(press(user, pick.callback_data, ctx))
    mode_markup = _edit_markups(query)[-1]
    labels = {
        "add": "Add to Current Schedule",
        "add_missing": "Add + Include Missing Files",
        "replace": "Replace Current Schedule",
        "replace_missing": "Replace + Include Missing Files",
    }
    run_button = _button(mode_markup, labels[how])
    return run(press(user, run_button.callback_data, ctx))


def _restore_handler():
    from bot.handlers import restore_handler
    return restore_handler


# --- albums and formatting --------------------------------------------------------------------


def test_restore_keeps_albums_and_caption_formatting(user):
    photo = _file(user.id, "al1.jpg")
    video = _file(user.id, "al2.mp4", media_type='video')
    bundle = json.dumps([{"file_path": photo, "media_type": "photo"},
                         {"file_path": video, "media_type": "video"}])
    entities = json.dumps([{"type": "bold", "offset": 0, "length": 5}])
    album = Database.add_post(user.id, photo, media_type='album', mode=2, channel_id=CH,
                              scheduled_time=_when(), description="Album caption",
                              media_bundle_json=bundle, caption_entities=entities)
    single = Database.add_post(user.id, _file(user.id, "s.jpg"), mode=2, channel_id=CH,
                               scheduled_time=_when(2), description="Bold text",
                               caption_entities=json.dumps([{"type": "italic", "offset": 0, "length": 4}]))
    assert Database.create_backup(user.id, "b1")

    ok, restored, message = Database.restore_backup(user.id, "b1", replace_existing=True)
    assert ok and restored == 2, message

    rows = _pending_rows(user.id)
    assert album not in [r[0] for r in rows] and single not in [r[0] for r in rows]
    by_desc = {r[5]: r for r in rows}
    new_album = by_desc["Album caption"]
    assert new_album[2] == 'album'
    assert json.loads(new_album[3]) == json.loads(bundle)
    assert json.loads(new_album[4]) == json.loads(entities)
    assert json.loads(by_desc["Bold text"][4])[0]['type'] == 'italic'

    # And it is published as an album, every file with its own type, caption formatted
    from bot.scheduler import PostScheduler

    class Bot:
        def __init__(self):
            self.calls = []

        def __getattr__(self, name):
            async def call(*args, **kwargs):
                self.calls.append((name, kwargs))
                if name == 'get_chat_member':  # the owner is still a channel admin
                    return SimpleNamespace(status='administrator', can_post_messages=True)
            return call

    bot = Bot()
    scheduler = PostScheduler.__new__(PostScheduler)
    scheduler.bot = bot
    run(scheduler._post_to_channel(new_album[0]))
    groups = [kw for name, kw in bot.calls if name == 'send_media_group']
    assert len(groups) == 1, bot.calls
    media = groups[0]['media']
    assert [type(m) for m in media] == [InputMediaPhoto, InputMediaVideo]
    assert media[0].caption == "Album caption"
    assert media[0].caption_entities[0].type == 'bold'


def test_backup_keeps_recurring_settings_queue_order_and_unscheduled_posts(user):
    end = _when(30)
    rec = Database.add_post(user.id, _file(user.id, "r.jpg"), mode=1, channel_id=CH, scheduled_time=_when(),
                            is_recurring=True, recurring_interval_hours=24, recurring_end_date=end,
                            recurring_count=10)
    queued = Database.add_post(user.id, _file(user.id, "q.jpg"), mode=1, channel_id=CH)
    conn = Database.get_connection()
    conn.execute("UPDATE posts SET sort_key = 7, recurring_posted_count = 3 WHERE id = ?", (rec,))
    conn.execute("UPDATE posts SET sort_key = 5 WHERE id = ?", (queued,))
    conn.commit()
    conn.close()
    assert Database.create_backup(user.id, "rec")
    ok, restored, _ = Database.restore_backup(user.id, "rec", replace_existing=True)
    assert ok and restored == 2

    conn = Database.get_connection()
    rows = conn.execute(
        "SELECT is_recurring, recurring_interval_hours, recurring_end_date, recurring_count, "
        "recurring_posted_count, sort_key, scheduled_time FROM posts WHERE status = 'pending' ORDER BY sort_key"
    ).fetchall()
    conn.close()
    assert rows[0][5] == 5 and rows[0][6] is None          # the queued post stays unscheduled
    assert rows[1][:5] == (1, 24, serialize_dt(end), 10, 3)
    assert rows[1][5] == 7


# --- restoring twice --------------------------------------------------------------------------


def test_add_restore_skips_posts_already_present(user):
    pid = Database.add_post(user.id, _file(user.id, "d.jpg"), mode=1, channel_id=CH, scheduled_time=_when())
    assert Database.create_backup(user.id, "b")

    # The original post is still there: nothing to add
    query = _restore(user, "b", "add")
    assert [r[0] for r in _pending_rows(user.id)] == [pid]
    assert "1 already in your schedule" in query.last_text()

    # Once it is gone, Add brings it back - once
    conn = Database.get_connection()
    conn.execute("UPDATE posts SET status = 'posted' WHERE id = ?", (pid,))
    conn.commit()
    conn.close()
    query = _restore(user, "b", "add")
    assert len(_pending_rows(user.id)) == 1
    assert "Restored 1 post" in query.last_text()

    query = _restore(user, "b", "add")
    assert len(_pending_rows(user.id)) == 1
    assert "Restored 0 posts" in query.last_text()
    assert "1 already in your schedule" in query.last_text()


def test_restored_posts_keep_their_key_in_a_new_backup(user):
    Database.add_post(user.id, _file(user.id, "k.jpg"), mode=1, channel_id=CH, scheduled_time=_when())
    assert Database.create_backup(user.id, "first")
    Database.restore_backup(user.id, "first", replace_existing=True)   # new row, same post
    assert Database.create_backup(user.id, "second")
    # "first" and "second" describe the same post, so adding either adds nothing
    for name in ("first", "second"):
        ok, restored, message = Database.restore_backup(user.id, name)
        assert ok and restored == 0, message
    assert len(_pending_rows(user.id)) == 1


# --- Replace and media files ------------------------------------------------------------------


def test_replace_deletes_unused_files_and_keeps_shared_ones(user):
    kept_by_backup = _file(user.id, "in_backup.jpg")
    Database.add_post(user.id, kept_by_backup, mode=1, channel_id=CH, scheduled_time=_when())
    assert Database.create_backup(user.id, "keep")

    only_here = _file(user.id, "only_here.jpg", data=b'y' * 5000)
    shared = _file(user.id, "shared.jpg")
    album_item = _file(user.id, "album_item.jpg")
    Database.add_post(user.id, only_here, mode=1, channel_id=CH, scheduled_time=_when(2))
    Database.add_post(user.id, shared, mode=1, channel_id=CH, scheduled_time=_when(3))
    Database.add_post(user.id, album_item, media_type='album', mode=1, channel_id=CH, scheduled_time=_when(4),
                      media_bundle_json=json.dumps([{"file_path": album_item, "media_type": "photo"},
                                                    {"file_path": only_here, "media_type": "photo"}]))
    failed = Database.add_post(user.id, shared, mode=1, channel_id=CH)   # another post using the shared file
    Database.mark_post_as_failed(failed, "x")
    before = get_user_disk_usage(user.id)

    ctx = FakeContext(scheduler=RecordingScheduler())
    query = _restore(user, "keep", "replace", ctx)

    assert "Restored 1 post" in query.last_text()
    assert os.path.exists(kept_by_backup)     # the restored post uses it
    assert os.path.exists(shared)             # the failed post still uses it
    assert not os.path.exists(only_here)
    assert not os.path.exists(album_item)
    assert get_user_disk_usage(user.id) < before
    statuses = [r[6] for r in _pending_rows(user.id)]
    assert sorted(statuses) == ['failed', 'pending']


def test_replace_cancels_old_jobs_and_arms_restored_ones(user):
    old = Database.add_post(user.id, _file(user.id, "o.jpg"), mode=1, channel_id=CH, scheduled_time=_when())
    assert Database.create_backup(user.id, "b")
    Database.add_post(user.id, _file(user.id, "n.jpg"), mode=1, channel_id=CH, scheduled_time=_when(2))
    scheduler = RecordingScheduler()
    _restore(user, "b", "replace", FakeContext(scheduler=scheduler))

    new_ids = [r[0] for r in _pending_rows(user.id)]
    assert len(new_ids) == 1 and new_ids[0] != old
    assert ('cancel', old) in scheduler.calls
    assert new_ids[0] in scheduler.jobs


def test_a_failed_restore_changes_nothing(user, monkeypatch):
    path = _file(user.id, "f.jpg")
    pid = Database.add_post(user.id, path, mode=1, channel_id=CH, scheduled_time=_when())
    conn = Database.get_connection()
    conn.execute("INSERT INTO post_backups (user_id, backup_name, backup_data) VALUES (?, 'broken', 'not json')",
                 (user.id,))
    conn.commit()
    conn.close()
    ok, restored, _message = Database.restore_backup(user.id, "broken", replace_existing=True)
    assert not ok and restored == 0
    assert [r[0] for r in _pending_rows(user.id)] == [pid]
    assert os.path.exists(path)


# --- names and buttons ------------------------------------------------------------------------


def test_backup_named_like_a_prefix_restores_itself(user):
    a = Database.add_post(user.id, _file(user.id, "a.jpg"), mode=1, channel_id=CH, scheduled_time=_when(),
                          description="from x")
    assert Database.create_backup(user.id, "x")
    Database.mark_post_as_posted(a)
    b = Database.add_post(user.id, _file(user.id, "b.jpg"), mode=1, channel_id=CH, scheduled_time=_when(2),
                          description="from missing_x")
    assert Database.create_backup(user.id, "missing_x")
    Database.mark_post_as_posted(b)

    query = _restore(user, "missing_x", "add")
    assert "missing_x" in query.last_text()
    assert [r[5] for r in _pending_rows(user.id)] == ["from missing_x"]


@pytest.mark.parametrize("name", [
    "a" * 50,
    "Резервна копія грудень 2026 рік, частина друга!",   # 2 bytes per char
    "🎄" * 50,                                          # 4 bytes per char
    "missing_add_replace_*_[x]_`y`",
])
def test_every_backup_button_fits_in_64_bytes(user, name):
    Database.add_post(user.id, _file(user.id, "n.jpg"), mode=1, channel_id=CH, scheduled_time=_when())
    assert Database.create_backup(user.id, name)
    backup_id = _backup_id(user.id, name)
    ctx = FakeContext()

    markups = [run(run_command(_restore_handler(), user, ctx)).sent[-1][2]['reply_markup']]
    for data in ["backup_list", f"backup_open_{backup_id}", f"restore_pick_{backup_id}",
                 f"backup_rm_{backup_id}"]:
        query = run(press(user, data, ctx))
        assert "Something went wrong" not in (query.last_text() or "")
        found = _edit_markups(query)
        assert found, data
        markups.extend(found)
    for markup in markups:
        for button in _buttons(markup):
            if button.callback_data:
                assert len(button.callback_data.encode('utf-8')) <= 64, button.callback_data

    # The details screen names the backup (escaped for Markdown)
    query = run(press(user, f"backup_open_{backup_id}", ctx))
    assert "Backup Details" in query.last_text()


def test_backup_delete_by_id(user):
    Database.add_post(user.id, _file(user.id, "del.jpg"), mode=1, channel_id=CH, scheduled_time=_when())
    assert Database.create_backup(user.id, "missing_one")
    assert Database.create_backup(user.id, "one")
    query = run(press(user, f"backup_rmok_{_backup_id(user.id, 'missing_one')}", FakeContext()))
    assert "Backup Deleted" in query.last_text()
    assert [b['name'] for b in Database.get_user_backups(user.id)] == ["one"]


def test_old_name_based_buttons_do_nothing(user):
    Database.add_post(user.id, _file(user.id, "old.jpg"), mode=1, channel_id=CH, scheduled_time=_when())
    assert Database.create_backup(user.id, "x")
    for data in ["restore_add_x", "restore_replace_missing_x", "backup_confirm_delete_x", "restore_select_x",
                 "backup_view_x"]:
        query = run(press(user, data, FakeContext()))
        assert "out of date" in query.last_text(), data
    assert len(_pending_rows(user.id)) == 1
    assert [b['name'] for b in Database.get_user_backups(user.id)] == ["x"]


def test_backup_of_another_user_is_not_found(user):
    Database.add_post(user.id, _file(user.id, "o.jpg"), mode=1, channel_id=CH, scheduled_time=_when())
    assert Database.create_backup(user.id, "mine")
    other = FakeUser(user_id=99)
    query = run(press(other, f"restore_run_add_{_backup_id(user.id, 'mine')}", FakeContext()))
    assert "not found" in query.last_text().lower()


def test_backup_created_message_counts_the_backed_up_posts(user):
    Database.add_post(user.id, _file(user.id, "c1.jpg"), mode=1, channel_id=CH, scheduled_time=_when())
    Database.add_post(user.id, _file(user.id, "c2.jpg"), mode=1, channel_id=CH)  # queued, also backed up
    Database.update_user_session(user.id, "waiting_backup_name")
    msg = run(send_text(user, "two_posts", FakeContext()))
    assert "<b>Posts Backed Up:</b> 2" in msg.texts()[-1]
    assert "two_posts" in msg.texts()[-1]


# --- missing files and old backups ------------------------------------------------------------


def test_album_with_a_missing_file_is_skipped_or_restored_as_failed(user):
    first = _file(user.id, "m1.jpg")
    second = _file(user.id, "m2.jpg")
    Database.add_post(user.id, first, media_type='album', mode=1, channel_id=CH, scheduled_time=_when(),
                      media_bundle_json=json.dumps([{"file_path": first, "media_type": "photo"},
                                                    {"file_path": second, "media_type": "photo"}]))
    assert Database.create_backup(user.id, "m")
    conn = Database.get_connection()
    conn.execute("UPDATE posts SET status = 'posted'")
    conn.commit()
    conn.close()
    os.remove(second)

    ok, restored, message = Database.restore_backup(user.id, "m")
    assert ok and restored == 0 and "missing" in message
    ok, restored, message = Database.restore_backup(user.id, "m", restore_missing_files=True)
    assert ok and restored == 1
    assert [r[6] for r in _pending_rows(user.id)] == ['failed']


def _legacy_backup(user_id, name, entries):
    conn = Database.get_connection()
    conn.execute("INSERT INTO post_backups (user_id, backup_name, backup_data) VALUES (?, ?, ?)",
                 (user_id, name, json.dumps(entries, default=str)))
    conn.commit()
    conn.close()


def test_backup_written_by_the_old_version_still_restores_once(user):
    path = _file(user.id, "legacy.jpg")
    when = _when()
    _legacy_backup(user.id, "old", [{
        'id': 12345, 'file_path': path, 'media_type': 'photo', 'description': 'legacy',
        'scheduled_time': str(when), 'mode': 1, 'channel_id': CH, 'is_recurring': False,
        'recurring_interval_hours': None, 'recurring_end_date': None, 'recurring_count': None,
        'recurring_posted_count': 0, 'batch_id': None,
    }])
    assert Database.get_user_backups(user.id)[0]['post_count'] == 1
    ok, restored, message = Database.restore_backup(user.id, "old")
    assert ok and restored == 1, message
    ok, restored, message = Database.restore_backup(user.id, "old")
    assert ok and restored == 0 and "already" in message
    row = _pending_rows(user.id)[0]
    assert row[1] == path and row[5] == 'legacy'


def test_old_album_backup_takes_its_files_from_the_original_post(user):
    first = _file(user.id, "o1.jpg")
    second = _file(user.id, "o2.mp4", media_type='video')
    bundle = json.dumps([{"file_path": first, "media_type": "photo"},
                         {"file_path": second, "media_type": "video"}])
    pid = Database.add_post(user.id, first, media_type='album', mode=1, channel_id=CH, scheduled_time=_when(),
                            media_bundle_json=bundle)
    Database.mark_post_as_posted(pid)
    _legacy_backup(user.id, "old", [{
        'id': pid, 'file_path': first, 'media_type': 'album', 'description': None,
        'scheduled_time': str(_when()), 'mode': 1, 'channel_id': CH, 'is_recurring': False,
        'batch_id': None,
    }, {
        'id': pid + 1000, 'file_path': second, 'media_type': 'album', 'description': None,
        'scheduled_time': str(_when(2)), 'mode': 1, 'channel_id': CH, 'is_recurring': False,
        'batch_id': None,
    }])
    ok, restored, message = Database.restore_backup(user.id, "old")
    assert ok and restored == 2, message
    rows = {r[1]: r for r in _pending_rows(user.id)}
    assert rows[first][2] == 'album' and json.loads(rows[first][3]) == json.loads(bundle)
    # No original left to take the album from: its one known file, sent by its own type
    assert rows[second][2] == 'video' and rows[second][3] is None
    assert "first file only" in message


def test_restore_drops_a_batch_that_no_longer_exists(user):
    batch_id = Database.create_batch(user.id, "B", CH)
    Database.add_post(user.id, _file(user.id, "bt.jpg"), mode=1, channel_id=CH, scheduled_time=_when())
    conn = Database.get_connection()
    conn.execute("UPDATE posts SET batch_id = ?", (batch_id,))
    conn.commit()
    conn.close()
    assert Database.create_backup(user.id, "b")
    conn = Database.get_connection()
    conn.execute("DELETE FROM posts")
    conn.execute("DELETE FROM post_batches")
    conn.commit()
    conn.close()
    ok, restored, message = Database.restore_backup(user.id, "b")
    assert ok and restored == 1, message


def test_restore_skips_posts_for_a_channel_the_user_lost(user):
    Database.add_post(user.id, _file(user.id, "ch.jpg"), mode=1, channel_id=CH, scheduled_time=_when())
    assert Database.create_backup(user.id, "b")
    conn = Database.get_connection()
    conn.execute("DELETE FROM posts")
    conn.execute("DELETE FROM user_channels")
    conn.commit()
    conn.close()
    ok, restored, message = Database.restore_backup(user.id, "b")
    assert ok and restored == 0 and "channel" in message


# --- off the event loop -----------------------------------------------------------------------


def test_backup_and_restore_run_in_a_worker_thread(user, monkeypatch):
    Database.add_post(user.id, _file(user.id, "t.jpg"), mode=1, channel_id=CH, scheduled_time=_when())
    threads = {}
    real_save, real_restore = Database.save_backup, Database.restore_backup_detailed

    def save(*args, **kwargs):
        threads['save'] = threading.current_thread()
        return real_save(*args, **kwargs)

    def restore(*args, **kwargs):
        threads['restore'] = threading.current_thread()
        return real_restore(*args, **kwargs)

    monkeypatch.setattr(Database, 'save_backup', staticmethod(save))
    monkeypatch.setattr(Database, 'restore_backup_detailed', staticmethod(restore))

    Database.update_user_session(user.id, "waiting_backup_name")
    run(send_text(user, "t", FakeContext()))
    _restore(user, "t", "add")
    assert set(threads) == {'save', 'restore'}
    assert all(t is not threading.main_thread() for t in threads.values())
