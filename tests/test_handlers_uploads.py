"""Handler tests for uploads, editing, channels and the misc commands.

Each test reproduces a review finding end to end through the real handlers
(button presses, typed text, uploaded media) with the fakes in handler_helpers.
"""

import asyncio
import json
import os
from datetime import timedelta

import pytest

from handler_helpers import (
    FakeChat, FakeContext, FakeMessage, FakeUpdate, FakeUser, RecordingScheduler,
    press, run, run_command, send_text,
)

from bot.database import Database
from bot.utils import get_current_kyiv_time
from config import BotStates, UPLOADS_DIR

CHANNEL = "-1001"


def _channel(user, channel_id=CHANNEL, name="Chan"):
    Database.add_user_channel(user.id, channel_id, name)


def _file(name="a.jpg", data=b"x"):
    os.makedirs(UPLOADS_DIR, exist_ok=True)
    path = os.path.join(UPLOADS_DIR, name)
    with open(path, "wb") as f:
        f.write(data)
    return path


def _mode(user):
    return Database.get_user_session(user.id)[0]


def _all_texts(ctx, *messages):
    """Every text the bot sent: replies to the given messages and direct bot calls."""
    texts = []
    for m in messages:
        texts.extend(t for kind, t, _ in m.sent if kind == 'text')
    texts.extend(kw.get('text') for _, kw in ctx.bot.calls if 'text' in kw)
    return texts


# --- 1. /cancel only leaves the current step --------------------------------------

def test_cancel_keeps_queue_and_jobs():
    from bot.handlers import cancel_handler
    user = FakeUser()
    _channel(user)
    path = _file()
    queued = Database.add_post(user.id, path, mode=1, channel_id=CHANNEL)
    scheduled = Database.add_post(user.id, _file("b.jpg"), mode=1, channel_id=CHANNEL,
                                  scheduled_time=get_current_kyiv_time() + timedelta(hours=3))
    Database.update_user_session(user.id, BotStates.MODE1_PHOTOS, {'selected_channel_id': CHANNEL})
    sched = RecordingScheduler()
    ctx = FakeContext(scheduler=sched)

    msg = run(run_command(cancel_handler, user, ctx))

    assert _mode(user) == BotStates.IDLE
    assert Database.get_post_by_id(queued)['status'] == 'pending'
    assert os.path.exists(path)
    assert Database.get_post_by_id(scheduled)['status'] == 'pending'
    # No job was touched and the queue was not cleared
    assert not any(c[0] in ('cancel', 'cancel_user_posts', 'cancel_post_job') for c in sched.calls)
    reply = msg.texts()[-1]
    assert "cleared" not in reply.lower()
    assert "not touched" in reply or "kept" in reply


def test_cancel_discards_unsaved_guided_uploads_only():
    from bot.handlers import cancel_handler
    user = FakeUser()
    _channel(user)
    saved_path = _file("saved.jpg")
    saved = Database.add_post(user.id, saved_path, mode=3, channel_id=CHANNEL)
    loose_path = _file("loose.jpg")
    Database.update_user_session(user.id, BotStates.MODE3_CAPTIONING, {
        'selected_channel_id': CHANNEL,
        'media_items': [{'file_path': saved_path, 'media_type': 'photo', 'post_id': saved},
                        {'file_path': loose_path, 'media_type': 'photo'}],
    })

    run(run_command(cancel_handler, user, FakeContext(scheduler=RecordingScheduler())))

    assert os.path.exists(saved_path)
    assert Database.get_post_by_id(saved)['status'] == 'pending'
    assert not os.path.exists(loose_path)


# --- 2. picking a channel for an upload mode never deletes the queue ------------------

@pytest.mark.parametrize("mode", [1, 2, 3])
def test_entering_mode_keeps_existing_queue(mode):
    user = FakeUser()
    _channel(user)
    path = _file()
    post_id = Database.add_post(user.id, path, mode=mode, channel_id=CHANNEL)

    query = run(press(user, f"mode{mode}_channel_{CHANNEL}", FakeContext()))

    assert Database.get_post_by_id(post_id)['status'] == 'pending'
    assert os.path.exists(path)
    assert "already has 1 queued post" in query.last_text()


# --- 3. edit states end after a successful edit ---------------------------------------

def _scheduled_mode2_post(user, description="orig"):
    _channel(user)
    return Database.add_post(user.id, _file(), description=description, mode=2, channel_id=CHANNEL,
                             scheduled_time=get_current_kyiv_time() + timedelta(days=1))


def test_caption_edit_from_menu_returns_to_menu():
    user = FakeUser()
    post_id = _scheduled_mode2_post(user)
    ctx = FakeContext(scheduler=RecordingScheduler())
    run(press(user, f"editposts_channel_{CHANNEL}", ctx))
    run(press(user, f"editposts_caption_{post_id}", ctx))

    run(send_text(user, "New caption", ctx))
    assert Database.get_post_by_id(post_id)['description'] == "New caption"
    mode, session = Database.get_user_session(user.id)
    assert mode == BotStates.EDIT_POSTS_MENU
    assert session.get('edit_post_ids') == [post_id]
    assert 'editing_post_id' not in session

    run(send_text(user, "oops this was meant for something else", ctx))
    assert Database.get_post_by_id(post_id)['description'] == "New caption"


def test_caption_edit_without_menu_returns_to_idle():
    user = FakeUser()
    post_id = _scheduled_mode2_post(user)
    ctx = FakeContext(scheduler=RecordingScheduler())
    run(press(user, f"editposts_caption_{post_id}", ctx))
    run(send_text(user, "New caption", ctx))
    assert _mode(user) == BotStates.IDLE
    run(send_text(user, "something else", ctx))
    assert Database.get_post_by_id(post_id)['description'] == "New caption"


def test_custom_schedule_edit_ends_state():
    user = FakeUser()
    post_id = _scheduled_mode2_post(user)
    sched = RecordingScheduler()
    ctx = FakeContext(scheduler=sched)
    run(press(user, f"editposts_channel_{CHANNEL}", ctx))
    run(press(user, f"editposts_schedcustom_{post_id}", ctx))
    when = (get_current_kyiv_time() + timedelta(days=2)).strftime("%Y-%m-%d %H:%M")
    run(send_text(user, when, ctx))
    assert Database.get_post_by_id(post_id)['scheduled_time'].strftime("%Y-%m-%d %H:%M") == when
    assert _mode(user) == BotStates.EDIT_POSTS_MENU


# --- 4. custom time must be in the future ------------------------------------------------

def test_custom_schedule_rejects_past_time():
    user = FakeUser()
    post_id = _scheduled_mode2_post(user)
    before = Database.get_post_by_id(post_id)['scheduled_time']
    sched = RecordingScheduler()
    ctx = FakeContext(scheduler=sched)
    run(press(user, f"editposts_schedcustom_{post_id}", ctx))
    past = (get_current_kyiv_time() - timedelta(hours=2)).strftime("%Y-%m-%d %H:%M")

    msg = run(send_text(user, past, ctx))

    assert Database.get_post_by_id(post_id)['scheduled_time'] == before
    assert not any(c[0] == 'schedule' for c in sched.calls)
    assert "future" in msg.texts()[-1]
    # Still waiting for a valid time
    assert _mode(user) == BotStates.EDIT_POST_SCHEDULE
