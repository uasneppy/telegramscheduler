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
