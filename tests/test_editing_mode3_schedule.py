"""Guided captioning's Schedule button schedules exactly what its count shows.

"Schedule All Posts" schedules every unscheduled post of the user, in every channel.
The guided-captioning screen counted only the current channel's posts, so with other
posts queued it said "Schedule 1 Posts" and then scheduled more. The button now opens
the same schedule screen as the other upload modes, whose count and per-channel list
are what "Schedule All Posts" schedules, and the end of captioning says when other
queued posts will be included.
"""

import os
import re

import pytest

from editing_html_check import install
from handler_helpers import FakeBot, FakeChat, FakeContext, FakeMessage, FakeUser, RecordingScheduler, press, run

from bot.database import Database
from bot.states import BotStates
from config import UPLOADS_DIR

GUIDED = "-1001"
OTHER = "-1002"


@pytest.fixture(autouse=True)
def html_checked(monkeypatch):
    install(monkeypatch)


class BotMessage(FakeMessage):
    def __init__(self, user, bot):
        super().__init__(chat=FakeChat(user.id))
        self._bot = bot

    def get_bot(self):
        return self._bot


def _file(name):
    os.makedirs(UPLOADS_DIR, exist_ok=True)
    path = os.path.join(UPLOADS_DIR, name)
    with open(path, "wb") as f:
        f.write(b"x")
    return path


@pytest.fixture
def user():
    u = FakeUser()
    Database.add_user_channel(u.id, GUIDED, "Guided")
    Database.add_user_channel(u.id, OTHER, "Other")
    return u


def _finish_guided_upload(user, ctx, other_queued):
    """One guided post for GUIDED; other_queued posts already queued for OTHER. Returns the end message."""
    for i in range(other_queued):
        Database.add_post(user.id, _file(f"o{i}.jpg"), mode=1, channel_id=OTHER)
    Database.update_user_session(user.id, BotStates.MODE3_CAPTIONING, {
        'selected_channel_id': GUIDED, 'current_caption_index': 0,
        'media_items': [{'file_path': _file("g.jpg"), 'media_type': 'photo'}],
    })
    from bot.handlers.editing import mode3_skip_callback
    _, session = Database.get_user_session(user.id)
    run(press(user, mode3_skip_callback(0, session['media_items'][0]), ctx, message=BotMessage(user, ctx.bot)))
    return ctx.bot.sent()[-1]['text']


def _count_shown(text):
    return int(re.search(r"Schedule (\d+) Posts", text).group(1))


def test_schedule_button_count_matches_what_is_scheduled(user):
    ctx = FakeContext(scheduler=RecordingScheduler(), bot=FakeBot())
    _finish_guided_upload(user, ctx, other_queued=2)

    screen = run(press(user, "mode3_schedule", ctx)).last_text()
    run(press(user, "schedule_current", ctx))

    scheduled = [p for p in Database.get_pending_posts(user.id, unscheduled_only=False) if p['scheduled_time']]
    assert Database.get_unscheduled_posts(user.id) == []
    assert _count_shown(screen) == len(scheduled) == 3
    assert "Other" in screen and "Guided" in screen


def test_end_of_captioning_mentions_other_queued_posts(user):
    ctx = FakeContext(scheduler=RecordingScheduler(), bot=FakeBot())
    text = _finish_guided_upload(user, ctx, other_queued=2)
    assert "2 other" in text


def test_end_of_captioning_without_other_posts_says_nothing_extra(user):
    ctx = FakeContext(scheduler=RecordingScheduler(), bot=FakeBot())
    text = _finish_guided_upload(user, ctx, other_queued=0)
    assert "other" not in text.lower()

    screen = run(press(user, "mode3_schedule", ctx)).last_text()
    assert _count_shown(screen) == 1
