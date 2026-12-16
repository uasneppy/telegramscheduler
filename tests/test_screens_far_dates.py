"""Bug 15: dates or intervals far in the future, and dates that do not exist.

A custom date in year 9999 or an enormous interval used to overflow inside the
schedule maths and end in "Something went wrong"; February 29 of a non-leap
year came back as a raw Python error. Each now gets a plain reply and the chat
keeps waiting for a new answer.
"""

import os
import sys
from datetime import datetime

import pytest
import pytz

from handler_helpers import FakeContext, FakeUser, RecordingScheduler, press, run, send_text
from bot.database import Database
from bot.states import BotStates
from config import UPLOADS_DIR

KYIV = pytz.timezone('Europe/Kiev')
CH = "-1001"


@pytest.fixture(autouse=True)
def frozen_now(monkeypatch):
    """Today is 2026-12-16 12:00 Kyiv for these tests, so they do not age."""
    now = KYIV.localize(datetime(2026, 12, 16, 12, 0))
    for name, mod in list(sys.modules.items()):
        if (name == 'bot' or name.startswith('bot.')) and callable(getattr(mod, 'get_current_kyiv_time', None)):
            monkeypatch.setattr(mod, 'get_current_kyiv_time', lambda: now)
    return now


@pytest.fixture
def user():
    u = FakeUser()
    Database.add_user_channel(u.id, CH, "Chan")
    Database.update_scheduling_config(u.id, 10, 20, 2)
    return u


def media(name):
    os.makedirs(UPLOADS_DIR, exist_ok=True)
    path = os.path.join(UPLOADS_DIR, name)
    with open(path, 'wb') as f:
        f.write(b'x')
    return path


def queue(user, n):
    return [Database.add_post(user.id, media(f"far{i}.jpg"), mode=1, channel_id=CH) for i in range(n)]


def scheduled(ids):
    return [Database.get_post_by_id(i)['scheduled_time'] for i in ids]


def reply(msg):
    return msg.texts()[-1]


def assert_plain_error(text):
    assert text.startswith("❌")
    for raw in ("Error parsing", "out of range", "Something went wrong", "signed integer",
                "too large", "Traceback"):
        assert raw not in text


# --- custom date (/schedule -> Custom date) ------------------------------------------------

@pytest.mark.parametrize("text", [
    "9999-12-31 10:00 2",
    "3000-01-01 10:00 2",
    "99999999999999999999-01-01 10:00 2",
    "2027-01-11 10:00 999999999",
    "2027-01-11 10:00 99999999999999999999999",
    "2027-01-11 10:00 169",
])
def test_custom_date_too_far_ahead(user, text):
    ids = queue(user, 3)
    Database.update_user_session(user.id, BotStates.WAITING_DATE_INPUT)
    ctx = FakeContext(scheduler=RecordingScheduler())

    msg = run(send_text(user, text, ctx))

    assert "too far ahead" in reply(msg)
    assert_plain_error(reply(msg))
    assert Database.get_user_session(user.id)[0] == BotStates.WAITING_DATE_INPUT
    assert scheduled(ids) == [None, None, None]
    assert ctx.scheduler.calls == []


def test_custom_date_whose_last_post_is_too_far_ahead(user):
    """Weekly posts from a valid start that would run on for years."""
    ids = queue(user, 120)
    Database.update_user_session(user.id, BotStates.WAITING_DATE_INPUT)
    ctx = FakeContext(scheduler=RecordingScheduler())

    msg = run(send_text(user, "2027-01-11 10:00 168", ctx))

    assert "too far ahead" in reply(msg)
    assert Database.get_user_session(user.id)[0] == BotStates.WAITING_DATE_INPUT
    assert all(t is None for t in scheduled(ids))


@pytest.mark.parametrize("text, shown", [
    ("2027-02-29 10:00 2", "2027-02-29"),
    ("2027-04-31 10:00 2", "2027-04-31"),
    ("2027-13-01 10:00 2", "2027-13-01"),
    ("10000-01-01 10:00 2", None),
])
def test_custom_date_that_does_not_exist(user, text, shown):
    ids = queue(user, 1)
    Database.update_user_session(user.id, BotStates.WAITING_DATE_INPUT)

    msg = run(send_text(user, text, FakeContext(scheduler=RecordingScheduler())))

    assert_plain_error(reply(msg))
    if shown:
        assert f"{shown} is not a real date" in reply(msg)
    assert Database.get_user_session(user.id)[0] == BotStates.WAITING_DATE_INPUT
    assert scheduled(ids) == [None]


def test_custom_date_in_range_still_schedules(user):
    ids = queue(user, 2)
    Database.update_user_session(user.id, BotStates.WAITING_DATE_INPUT)

    msg = run(send_text(user, "2027-01-11 10:00 168", FakeContext(scheduler=RecordingScheduler())))

    assert "Successfully scheduled 2 posts" in reply(msg)
    assert Database.get_user_session(user.id)[0] == BotStates.IDLE
    assert all(t is not None for t in scheduled(ids))


# --- bulk edit (/bulkedit) -------------------------------------------------------------------

@pytest.mark.parametrize("text, expect", [
    ("10 20 2 9999-12-31", "too far ahead"),
    ("10 20 9999-12-31", "too far ahead"),
    ("10 20 2 2027-02-29", "2027-02-29 is not a real date"),
])
def test_bulk_edit_far_or_missing_date(user, text, expect):
    ids = [Database.add_post(user.id, media(f"be{i}.jpg"), mode=1, channel_id=CH,
                             scheduled_time=KYIV.localize(datetime(2027, 1, 5, 12))) for i in range(2)]
    before = scheduled(ids)
    Database.update_user_session(user.id, BotStates.WAITING_BULK_EDIT_INPUT,
                                 {'posts': ids, 'scope': 'All Posts'})
    ctx = FakeContext(scheduler=RecordingScheduler())

    msg = run(send_text(user, text, ctx))

    assert expect in reply(msg)
    assert_plain_error(reply(msg))
    assert Database.get_user_session(user.id)[0] == BotStates.WAITING_BULK_EDIT_INPUT
    assert scheduled(ids) == before


# --- recurring custom start time ---------------------------------------------------------------

def _recurring_waiting_for_start(user, ctx):
    pid = Database.add_post(user.id, media("rec.mp4"), media_type='video', description="hi",
                            mode=3, channel_id=CH)
    run(press(user, f"recurring_count_24_{pid}", ctx))
    run(send_text(user, "5", ctx))
    run(press(user, "recurring_start_custom", ctx))
    assert Database.get_user_session(user.id)[0] == BotStates.WAITING_RECURRING_START_TIME
    return pid


@pytest.mark.parametrize("text, expect", [
    ("9999-12-31 10:00", "too far ahead"),
    ("9999-12-31", "too far ahead"),
    ("2027-02-29 10:00", "2027-02-29 is not a real date"),
])
def test_recurring_start_time_far_or_missing(user, text, expect):
    ctx = FakeContext(scheduler=RecordingScheduler())
    pid = _recurring_waiting_for_start(user, ctx)

    msg = run(send_text(user, text, ctx))

    assert expect in reply(msg)
    assert_plain_error(reply(msg))
    assert Database.get_user_session(user.id)[0] == BotStates.WAITING_RECURRING_START_TIME
    assert Database.get_post_by_id(pid)['scheduled_time'] is None
    assert pid not in ctx.scheduler.jobs
