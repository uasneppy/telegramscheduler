"""Follow-up fixes: loose ends the area fixers reported in files they did not own.

Each test reproduces one item end to end through the real handlers, the
database layer or the publisher, with the fakes from handler_helpers.
"""

import asyncio
import json
import os
import re
import shutil
from datetime import datetime, timedelta

import httpx
import pytest
from telegram.error import RetryAfter, TimedOut, NetworkError

import config
from config import UPLOADS_DIR, BotStates
from bot.database import Database, serialize_dt
from bot.utils import get_current_kyiv_time, get_kyiv_timezone
from handler_helpers import (FakeContext, FakeMessage, FakeUpdate, FakeUser, RecordingScheduler,
                             press, run, send_text)
from test_handlers_scheduler import ChannelBot, _error, _publisher, _row, sleeps  # noqa: F401
from test_handlers_uploads import FakeTgFile, _media_ctx, _photo, _send_media

KYIV = get_kyiv_timezone()
CH = "-1001"
CH2 = "-1002"


def _file(name, data=b"x" * 10):
    os.makedirs(UPLOADS_DIR, exist_ok=True)
    path = os.path.join(UPLOADS_DIR, name)
    with open(path, "wb") as f:
        f.write(data)
    return path


def _mode(user):
    return Database.get_user_session(user.id)[0]


def _edit_buttons(query):
    """callback_data of the buttons on the query's last message edit."""
    kwargs = [kw for kind, _text, kw in query.log if kind == 'edit'][-1]
    return [b.callback_data for r in kwargs['reply_markup'].inline_keyboard for b in r]


def _later(hours=3):
    return get_current_kyiv_time() + timedelta(hours=hours)


@pytest.fixture(autouse=True)
def empty_uploads_dir():
    shutil.rmtree(UPLOADS_DIR, ignore_errors=True)
    yield


# --- 1. a bulk edit re-arms the moved posts' jobs ---------------------------------------------

def test_bulk_edit_typed_through_the_text_entry_point_rearms_jobs():
    user = FakeUser()
    Database.add_user_channel(user.id, CH, "Chan")
    ids = [Database.add_post(user.id, _file(f"b{i}.jpg"), mode=1, channel_id=CH,
                             scheduled_time=_later(i + 1)) for i in range(2)]
    Database.update_user_session(user.id, BotStates.WAITING_BULK_EDIT_INPUT,
                                 {'posts': ids, 'scope': 'All Posts'})
    sched = RecordingScheduler()

    msg = run(send_text(user, "10 20", FakeContext(scheduler=sched)))

    assert "Bulk Edit Complete" in msg.texts()[-1]
    armed = {c[1]: c[2] for c in sched.calls if c[0] == 'schedule'}
    assert set(armed) == set(ids)
    for post_id, when in armed.items():
        assert Database.get_post_by_id(post_id)['scheduled_time'] == when


# --- 2. a typed recurring start time arms the job at once --------------------------------------

def test_recurring_custom_start_time_arms_the_job():
    user = FakeUser()
    Database.add_user_channel(user.id, CH, "Chan")
    post_id = Database.add_post(user.id, _file("r.jpg"), mode=3, channel_id=CH)
    Database.update_user_session(user.id, "waiting_recurring_start_time", {'recurring_config': {
        'interval_hours': 24, 'post_id': post_id, 'end_type': 'never', 'recurring_count': None,
        'recurring_end_date': None, 'mode': 'individual_with_id'}})
    start = (get_current_kyiv_time() + timedelta(minutes=3)).replace(second=0, microsecond=0)
    sched = RecordingScheduler()

    msg = run(send_text(user, start.strftime('%Y-%m-%d %H:%M'), FakeContext(scheduler=sched)))

    assert "Recurring Post Scheduled" in msg.texts()[-1]
    assert sched.jobs.get(post_id) == start
    assert Database.get_post_by_id(post_id)['is_recurring']


# --- 3. the retry-by-channel Back button goes back to the retry menu ---------------------------

def test_retry_back_returns_to_the_retry_menu():
    user = FakeUser()
    Database.add_user_channel(user.id, CH, "One")
    Database.add_user_channel(user.id, CH2, "Two")
    for ch in (CH, CH2):
        pid = Database.add_post(user.id, _file(f"f{ch}.jpg"), mode=1, channel_id=ch)
        Database.mark_post_as_failed(pid, "boom")

    menu = run(press(user, "retry_by_channel"))
    assert "retry_back" in _edit_buttons(menu)
    query = run(press(user, "retry_back"))

    assert "Failed Posts Recovery" in query.last_text()
    assert "retry_by_channel" in _edit_buttons(query)


# --- 4. "No posts found for this mode" alert reaches the user ----------------------------------

@pytest.mark.parametrize("data", ["bulkedit_mode_mode2", "bulkedit_mode_all_mode2"])
def test_empty_mode_alert_is_shown(data):
    user = FakeUser()
    Database.add_user_channel(user.id, CH, "Chan")
    Database.add_post(user.id, _file("m.jpg"), mode=1, channel_id=CH, scheduled_time=_later())

    query = run(press(user, data))

    assert query.alert() == "❌ No posts found for this mode!"
    assert query.log[0][2]['show_alert'] is True


# --- 5. leaving a step by button discards its unsaved uploads ----------------------------------

@pytest.mark.parametrize("data", ["back_to_main", "cancel"])
def test_leaving_by_button_discards_unsaved_uploads(data):
    user = FakeUser()
    Database.add_user_channel(user.id, CH, "Chan")
    unsaved = _file("unsaved.jpg")
    saved = _file("saved.jpg")
    saved_id = Database.add_post(user.id, saved, mode=1, channel_id=CH)
    Database.update_user_session(user.id, BotStates.MODE3_UPLOADING, {'media_items': [
        {'file_path': unsaved, 'media_type': 'photo'},
        {'file_path': saved, 'media_type': 'photo', 'post_id': saved_id}]})

    run(press(user, data))

    assert _mode(user) == BotStates.IDLE
    assert not os.path.exists(unsaved)
    assert os.path.exists(saved)


# --- 6. captions over 1024 characters are refused when typed; batch quota --------------------

LONG = "a" * 1025


def test_recurring_description_over_1024_is_refused():
    user = FakeUser()
    Database.add_user_channel(user.id, CH, "Chan")
    Database.update_user_session(user.id, BotStates.RECURRING_DESCRIPTION, {
        'current_media_path': _file("r.jpg"), 'current_media_type': 'photo', 'channel_id': CH})

    msg = run(send_text(user, LONG))

    assert "Caption too long" in msg.texts()[-1]
    assert _mode(user) == BotStates.RECURRING_DESCRIPTION
    assert Database.get_unscheduled_posts(user.id) == []


def test_recurring_caption_edit_over_1024_is_refused():
    user = FakeUser()
    Database.add_user_channel(user.id, CH, "Chan")
    post_id = Database.add_post(user.id, _file("r.jpg"), description="old", mode=3, channel_id=CH,
                                scheduled_time=_later(), is_recurring=True, recurring_interval_hours=24)
    Database.update_user_session(user.id, 'RECURRING_EDIT_CAPTION', {'editing_recurring_id': post_id})

    msg = run(send_text(user, LONG))

    assert "Caption too long" in msg.texts()[-1]
    assert Database.get_post_by_id(post_id)['description'] == "old"
    assert _mode(user) == 'RECURRING_EDIT_CAPTION'


def test_batch_description_over_1024_is_refused():
    user = FakeUser()
    Database.add_user_channel(user.id, CH, "Chan")
    batch_id = Database.create_batch(user.id, "B", CH)
    Database.update_user_session(user.id, BotStates.BATCH_MODE2_DESCRIPTION, {
        'batch_id': batch_id, 'current_media_path': _file("b.jpg"), 'current_media_type': 'photo',
        'media_items': []})

    msg = run(send_text(user, LONG))

    assert "Caption too long" in msg.texts()[-1]
    assert _mode(user) == BotStates.BATCH_MODE2_DESCRIPTION
    assert Database.get_batch_posts(batch_id) == []


def test_batch_upload_quota_rejection_is_not_retried_in_memory(monkeypatch):
    monkeypatch.setattr(config, 'MAX_USER_STORAGE_MB', 1)
    user = FakeUser()
    Database.add_user_channel(user.id, CH, "Chan")
    batch_id = Database.create_batch(user.id, "B", CH)
    Database.update_user_session(user.id, BotStates.BATCH_MODE1_PHOTOS,
                                 {'batch_id': batch_id, 'media_items': []})
    big = FakeTgFile(file_size=5 * 1024 * 1024)
    ctx = _media_ctx({"p1": big})

    msg = run(_send_media(user, ctx, **_photo("p1")))

    assert big.bytearray_downloads == 0
    assert Database.get_batch_posts(batch_id) == []
    assert "quota" in msg.texts()[-1].lower()


# --- 7. a channel name with Markdown characters in the bulk-edit heading -----------------------

def test_bulk_edit_heading_with_markdown_channel_name():
    user = FakeUser()
    Database.add_user_channel(user.id, CH, "Cats*and_dogs")
    Database.add_post(user.id, _file("c.jpg"), mode=1, channel_id=CH, scheduled_time=_later())

    query = run(press(user, f"bulkedit_channel_{CH}"))

    text = query.last_text()
    assert "Bulk Edit" in text
    assert "Cats\\*and\\_dogs" in text
    assert _mode(user) == BotStates.WAITING_BULK_EDIT_INPUT


# --- 8. deleting a post keeps media files another post still uses ------------------------------

def _shared_pair(user, scheduled_a=None, scheduled_b=None, **b_cols):
    Database.add_user_channel(user.id, CH, "One")
    Database.add_user_channel(user.id, CH2, "Two")
    shared = _file("shared.jpg")
    a = Database.add_post(user.id, shared, mode=1, channel_id=CH, scheduled_time=scheduled_a)
    b = Database.add_post(user.id, shared, mode=1, channel_id=CH2, scheduled_time=scheduled_b, **b_cols)
    return shared, a, b


def test_clearing_a_queue_keeps_a_file_another_post_uses():
    user = FakeUser()
    shared, a, b = _shared_pair(user)
    own = _file("own.jpg")
    Database.add_post(user.id, own, mode=1, channel_id=CH)

    assert Database.clear_queued_posts(user.id, channel_id=CH) == 2

    assert os.path.exists(shared)
    assert not os.path.exists(own)
    assert Database.get_post_by_id(b)['status'] == 'pending'


def test_clearing_scheduled_posts_keeps_a_shared_album_file():
    user = FakeUser()
    Database.add_user_channel(user.id, CH, "One")
    Database.add_user_channel(user.id, CH2, "Two")
    shared = _file("item.jpg")
    bundle = json.dumps([{'file_path': shared, 'media_type': 'photo'}])
    Database.add_post(user.id, shared, media_type='album', mode=2, channel_id=CH,
                      scheduled_time=_later(), media_bundle_json=bundle)
    Database.add_post(user.id, shared, media_type='album', mode=2, channel_id=CH2,
                      media_bundle_json=bundle)

    assert Database.clear_scheduled_posts(user.id) == 1
    assert os.path.exists(shared)


def test_deleting_one_scheduled_post_keeps_a_shared_file():
    user = FakeUser()
    shared, a, b = _shared_pair(user, scheduled_a=_later(), scheduled_b=_later(4))

    assert Database.delete_scheduled_post(user.id, a) is True

    assert Database.get_post_by_id(a) is None
    assert os.path.exists(shared)
    # The last user of the file takes it with it
    assert Database.delete_scheduled_post(user.id, b) is True
    assert not os.path.exists(shared)


def test_deleting_a_batch_keeps_a_shared_file():
    user = FakeUser()
    Database.add_user_channel(user.id, CH, "One")
    shared = _file("shared.jpg")
    batch_id = Database.create_batch(user.id, "B", CH)
    Database.add_post_to_batch(user.id, shared, batch_id, mode=1)
    other = Database.add_post(user.id, shared, mode=1, channel_id=CH)

    assert Database.delete_batch(batch_id, user.id) is True

    assert os.path.exists(shared)
    assert Database.get_post_by_id(other)['status'] == 'pending'


def test_preview_delete_keeps_a_shared_file():
    user = FakeUser()
    shared, a, b = _shared_pair(user, scheduled_a=_later())

    query = run(press(user, f"delete_post_{a}"))

    assert "Post Deleted" in query.last_text()
    assert os.path.exists(shared)


def test_deleting_a_recurring_post_leaves_its_file_for_the_purge():
    """The bot's deletes are soft: the row stays until the daily purge, which removes the file."""
    user = FakeUser()
    Database.add_user_channel(user.id, CH, "One")
    path = _file("rec.jpg")
    post_id = Database.add_post(user.id, path, mode=3, channel_id=CH, scheduled_time=_later(),
                                is_recurring=True, recurring_interval_hours=24)

    run(press(user, f"recur_confirmdel_{post_id}", FakeContext(scheduler=RecordingScheduler())))

    assert Database.get_post_by_id(post_id)['status'] == 'deleted'
    assert os.path.exists(path)
    Database.purge_deleted_posts()
    assert not os.path.exists(path)


def test_deleting_from_edit_posts_keeps_a_shared_file():
    user = FakeUser()
    shared, a, b = _shared_pair(user, scheduled_a=_later())

    run(press(user, f"editposts_confirmdelete_{a}", FakeContext(scheduler=RecordingScheduler())))

    assert Database.get_post_by_id(a)['status'] == 'deleted'
    Database.purge_deleted_posts()
    assert os.path.exists(shared)


def test_cleanup_of_old_published_media_keeps_a_file_a_pending_post_uses():
    from bot.utils import cleanup_old_media_files
    user = FakeUser()
    shared, a, b = _shared_pair(user, scheduled_b=_later())
    own = _file("own.jpg")
    c = Database.add_post(user.id, own, mode=1, channel_id=CH)
    old = serialize_dt(get_current_kyiv_time() - timedelta(days=10))
    conn = Database.get_connection()
    conn.execute("UPDATE posts SET status = 'posted', posted_at = ? WHERE id IN (?, ?)", (old, a, c))
    conn.commit()
    conn.close()

    cleanup_old_media_files()

    assert os.path.exists(shared)
    assert not os.path.exists(own)


@pytest.mark.parametrize("other_copy_ends", ["published", "deleted and purged"])
def test_a_kept_shared_file_is_cleaned_once_no_other_post_needs_it(other_copy_ends):
    from bot.utils import cleanup_old_media_files
    user = FakeUser()
    shared, a, b = _shared_pair(user, scheduled_b=_later())
    old = serialize_dt(get_current_kyiv_time() - timedelta(days=10))
    conn = Database.get_connection()
    conn.execute("UPDATE posts SET status = 'posted', posted_at = ? WHERE id = ?", (old, a))
    conn.commit()
    conn.close()

    cleanup_old_media_files()
    assert os.path.exists(shared)  # the pending copy still needs it

    conn = Database.get_connection()
    if other_copy_ends == "published":
        conn.execute("UPDATE posts SET status = 'posted', posted_at = ? WHERE id = ?",
                     (serialize_dt(get_current_kyiv_time()), b))
    else:
        conn.execute("UPDATE posts SET status = 'deleted' WHERE id = ?", (b,))
    conn.commit()
    conn.close()
    Database.purge_deleted_posts()

    cleanup_old_media_files()

    assert not os.path.exists(shared)


# --- 9. albums follow the singles' retry policy -------------------------------------------------

def _album_post(scheduled=None, **cols):
    Database.add_user_channel(1, CH, "Alpha")
    items = [_file(f"al{i}.jpg") for i in range(2)]
    bundle = json.dumps([{'file_path': p, 'media_type': 'photo'} for p in items])
    return Database.add_post(1, items[0], media_type='album', mode=2, channel_id=CH,
                             scheduled_time=scheduled or get_current_kyiv_time(),
                             media_bundle_json=bundle, **cols)


ALBUM_NEVER_SENT = {
    "flood control": lambda: RetryAfter(7),
    "connect error": lambda: _error(NetworkError, httpx.ConnectError("refused"), "httpx.ConnectError: refused"),
    "connect timeout": lambda: _error(TimedOut, httpx.ConnectTimeout("timed out")),
}


@pytest.mark.filterwarnings("ignore:.*retry_after")
@pytest.mark.parametrize("failure", ALBUM_NEVER_SENT)
def test_album_that_never_left_is_retried_and_published(sleeps, failure):
    post_id = _album_post()
    bot = ChannelBot([ALBUM_NEVER_SENT[failure]()])

    asyncio.run(_publisher(bot)._post_to_channel(post_id))

    assert bot.attempts == 2
    assert _row(post_id)["status"] == "posted"
    if failure == "flood control":
        assert 8 in sleeps


def test_album_read_timeout_is_not_resent(sleeps):
    post_id = _album_post()
    bot = ChannelBot([_error(TimedOut, httpx.ReadTimeout("timed out"))])

    asyncio.run(_publisher(bot)._post_to_channel(post_id))

    assert bot.attempts == 1
    row = _row(post_id)
    assert row["status"] == "failed"
    assert "may already be in the channel" in row["failure_reason"]
    [notice] = bot.messages
    assert f"retry_post_{post_id}" in [b.callback_data for r in notice[2]["reply_markup"].inline_keyboard
                                       for b in r]


def test_recurring_album_is_rescheduled_after_sending(sleeps):
    first = get_current_kyiv_time()
    post_id = _album_post(first, is_recurring=True, recurring_interval_hours=24)
    publisher = _publisher(ChannelBot())

    asyncio.run(publisher._post_to_channel(post_id))

    row = _row(post_id)
    assert row["status"] == "pending"
    assert row["scheduled_time"] > first
    assert f"post_{post_id}" in publisher.scheduler.jobs


# --- 10. a post stuck in 'sending' is never silently sent again ---------------------------------

def _stuck_post(minutes_ago):
    Database.add_user_channel(1, CH, "Alpha")
    post_id = Database.add_post(1, _file("s.jpg"), mode=1, channel_id=CH,
                                scheduled_time=get_current_kyiv_time() - timedelta(minutes=minutes_ago))
    Database.claim_post_for_sending(post_id)
    conn = Database.get_connection()
    conn.execute("UPDATE posts SET last_retry_at = ? WHERE id = ?",
                 (serialize_dt(get_current_kyiv_time() - timedelta(minutes=minutes_ago)), post_id))
    conn.commit()
    conn.close()
    return post_id


def test_monitor_fails_a_post_stuck_in_sending_and_tells_the_user(sleeps):
    stuck = _stuck_post(45)
    fresh = _stuck_post(5)
    bot = ChannelBot()

    asyncio.run(_publisher(bot)._monitor_scheduled_posts())

    row = _row(stuck)
    assert row["status"] == "failed"
    assert "may already be in the channel" in row["failure_reason"]
    assert "press Retry" in row["failure_reason"]
    assert _row(fresh)["status"] == "sending"
    assert bot.attempts == 0
    [notice] = [m for m in bot.messages if f"#{stuck}" in m[1]]
    assert notice[0] == 1
    assert f"retry_post_{stuck}" in [b.callback_data for r in notice[2]["reply_markup"].inline_keyboard
                                     for b in r]


def test_startup_fails_posts_left_in_sending_and_tells_the_user(sleeps):
    stuck = _stuck_post(1)
    bot = ChannelBot()
    publisher = _publisher(bot)

    publisher._schedule_existing_posts()

    assert _row(stuck)["status"] == "failed"
    assert f"post_{stuck}" not in publisher.scheduler.jobs
    notify = [j for j in publisher.scheduler.jobs.values() if not j.id.startswith("post_")]
    assert len(notify) == 1
    asyncio.run(notify[0].func(*notify[0].args, **notify[0].kwargs))
    assert any(f"#{stuck}" in m[1] for m in bot.messages)
    assert bot.attempts == 0


# --- 11. the latest scheduled time compares instants, not strings -------------------------------

def test_latest_scheduled_time_inside_the_autumn_dst_hour():
    user = FakeUser()
    Database.add_user_channel(user.id, CH, "One")
    # 2027-10-31: Kyiv falls back 04:00 EEST -> 03:00 EET, so 03:15+02:00 is after 03:30+03:00
    earlier = datetime.fromisoformat("2027-10-31T03:30:00+03:00")
    later = datetime.fromisoformat("2027-10-31T03:15:00+02:00")
    assert later > earlier
    for when in (earlier, later):
        pid = Database.add_post(user.id, _file(f"d{when.minute}.jpg"), mode=1, channel_id=CH)
        conn = Database.get_connection()
        conn.execute("UPDATE posts SET scheduled_time = ? WHERE id = ?", (when.isoformat(), pid))
        conn.commit()
        conn.close()

    latest = Database.get_latest_scheduled_time(user.id, CH)

    assert latest == later
    assert latest.utcoffset() == timedelta(hours=2)


# --- 12. a forwarded channel post is recognised by its forward_origin --------------------------

def test_forwarded_channel_post_uses_forward_origin(monkeypatch):
    import bot.handlers.uploads as uploads
    from telegram import Chat, MessageOriginChannel
    from bot.handlers import media_handler
    seen = []

    async def fake_forwarded(update, user, chat, session_data):
        seen.append(chat)
    monkeypatch.setattr(uploads, 'handle_forwarded_channel', fake_forwarded)
    user = FakeUser()
    Database.update_user_session(user.id, BotStates.WAITING_CHANNEL_ID, {})
    chat = Chat(id=-1005, type='channel', title="Fwd")
    message = FakeMessage(user=user, text="hello")
    message.forward_origin = MessageOriginChannel(date=datetime.now(), chat=chat, message_id=7)

    run(media_handler(FakeUpdate(user, message=message), FakeContext()))

    assert seen == [chat]


def test_forward_from_chat_fallback_is_gone():
    """python-telegram-bot 22.8 (the pinned version) has no Message.forward_from_chat."""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    with open(os.path.join(root, 'requirements.txt'), encoding='utf-8') as f:
        assert 'python-telegram-bot==22.8' in f.read()
    with open(os.path.join(root, 'bot', 'handlers', 'uploads.py'), encoding='utf-8') as f:
        assert 'forward_from_chat' not in f.read()


# --- 13. the unreachable recur_* setup chain is gone --------------------------------------------

def test_no_unreachable_recur_setup_chain():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    src = ""
    for name in os.listdir(os.path.join(root, 'bot', 'handlers')):
        if name.endswith('.py'):
            with open(os.path.join(root, 'bot', 'handlers', name), encoding='utf-8') as f:
                src += f.read()
    for gone in ("setup_individual_recurring_post_with_channel", "recur_channel_", "recur_count_",
                 "recur_date_", "recur_never_", "recur_custom", '"recur_"',
                 # no button builds select_channel_ either; its handler only knew remove_channel_
                 '"select_channel_"'):
        assert gone not in src, gone
