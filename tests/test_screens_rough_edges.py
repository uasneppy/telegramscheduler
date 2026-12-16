"""Rough edges in the scheduling screens.

* Reschedule all uses the user's own window and interval (not a fixed
  10:00-20:00 every 2 h), never moves recurring posts, and does its database
  work off the event loop.
* Shuffle never swaps a recurring post's time.
* After downtime the overdue screen offers to put posts overdue for more than
  24 hours back in the queue.
* The month calendar keeps the day numbers and marks busy days ("12•").
"""

import os
import sys
import threading
from datetime import datetime, timedelta

import pytest
import pytz

from handler_helpers import (
    FakeContext, FakeUser, RecordingScheduler, press, run, run_command, send_text,
)
from screens_html import assert_valid_messages, check_telegram_html
from bot.database import Database
from bot.states import BotStates
from bot.utils import generate_mini_calendar
from config import UPLOADS_DIR

KYIV = pytz.timezone('Europe/Kiev')
CH = "-1001"
CH2 = "-1002"


def kyiv(*args):
    return KYIV.localize(datetime(*args))


@pytest.fixture
def set_now(monkeypatch):
    def _set(*args):
        now = kyiv(*args)
        for name, mod in list(sys.modules.items()):
            if (name == 'bot' or name.startswith('bot.')) and callable(getattr(mod, 'get_current_kyiv_time', None)):
                monkeypatch.setattr(mod, 'get_current_kyiv_time', lambda: now)
        return now
    return _set


@pytest.fixture
def user():
    u = FakeUser()
    Database.add_user_channel(u.id, CH, "Chan")
    return u


def media(name):
    os.makedirs(UPLOADS_DIR, exist_ok=True)
    path = os.path.join(UPLOADS_DIR, name)
    with open(path, 'wb') as f:
        f.write(b'x')
    return path


_counter = [0]


def post(user, when=None, channel=CH, recurring=False):
    _counter[0] += 1
    pid = Database.add_post(user.id, media(f"re{_counter[0]}.jpg"), mode=1, channel_id=channel,
                            scheduled_time=when)
    if recurring:
        conn = Database.get_connection()
        conn.execute("UPDATE posts SET is_recurring = 1, recurring_interval_hours = 24 WHERE id = ?", (pid,))
        conn.commit()
        conn.close()
    return pid


def time_of(pid):
    return Database.get_post_by_id(pid)['scheduled_time']


# --- Reschedule all ------------------------------------------------------------------------------

def test_reschedule_screen_shows_the_users_own_settings(user):
    Database.update_scheduling_config(user.id, 9, 17, 4)
    post(user, kyiv(2027, 1, 5, 10))

    query = run(press(user, "main_reschedule", FakeContext()))

    text = query.last_text()
    assert "9:00 - 17:00, every 4 hours" in text
    assert "10 AM - 8 PM" not in text
    assert "recurring posts keep their times" in text
    check_telegram_html(text)


def test_reschedule_all_uses_user_window_and_keeps_recurring(user, set_now):
    set_now(2026, 12, 16, 12, 30)
    Database.update_scheduling_config(user.id, 9, 17, 4)
    Database.add_user_channel(user.id, CH2, "Other")
    a = [post(user, kyiv(2027, 1, 5 + i, 19)) for i in range(3)]
    b = post(user, kyiv(2027, 1, 9, 19), channel=CH2)
    rec = post(user, kyiv(2027, 1, 5, 8), recurring=True)
    ctx = FakeContext(scheduler=RecordingScheduler())

    query = run(press(user, "reschedule_all", ctx))

    assert [time_of(p) for p in a] == [kyiv(2026, 12, 16, 13), kyiv(2026, 12, 17, 9), kyiv(2026, 12, 17, 13)]
    assert time_of(b) == kyiv(2026, 12, 16, 13)     # channels post side by side
    assert time_of(rec) == kyiv(2027, 1, 5, 8)
    assert rec not in ctx.scheduler.jobs
    assert set(ctx.scheduler.jobs) == set(a) | {b}
    text = query.last_text()
    assert "Posts Rescheduled:</b> 4" in text
    assert "9:00 - 17:00" in text and "Every 4 hours" in text
    assert_valid_messages(query=query)


def test_reschedule_all_keeps_order_of_current_times(user, set_now):
    set_now(2026, 12, 16, 12, 30)
    Database.update_scheduling_config(user.id, 10, 20, 2)
    late = post(user, kyiv(2027, 1, 9, 10))
    early = post(user, kyiv(2027, 1, 3, 10))
    queued = post(user, None)

    run(press(user, "reschedule_all", FakeContext(scheduler=RecordingScheduler())))

    assert time_of(early) < time_of(late) < time_of(queued)


def test_reschedule_all_with_only_recurring_posts_moves_nothing(user, set_now):
    set_now(2026, 12, 16, 12, 30)
    rec = post(user, kyiv(2027, 1, 5, 8), recurring=True)

    query = run(press(user, "reschedule_all", FakeContext(scheduler=RecordingScheduler())))

    assert "No Posts to Reschedule" in query.last_text()
    assert time_of(rec) == kyiv(2027, 1, 5, 8)


def test_reschedule_custom_hours_keeps_recurring(user, set_now):
    set_now(2026, 12, 16, 12, 30)
    regular = post(user, kyiv(2027, 1, 5, 19))
    rec = post(user, kyiv(2027, 1, 5, 8), recurring=True)
    ctx = FakeContext(scheduler=RecordingScheduler())
    run(press(user, "reschedule_custom", ctx))
    assert Database.get_user_session(user.id)[0] == BotStates.AWAITING_RESCHEDULE_SETTINGS

    msg = run(send_text(user, "9 18 3", ctx))

    assert time_of(regular) == kyiv(2026, 12, 16, 15)
    assert time_of(rec) == kyiv(2027, 1, 5, 8)
    assert rec not in ctx.scheduler.jobs
    assert_valid_messages(message=msg)


def test_reschedule_all_database_work_runs_off_the_event_loop(user, set_now, monkeypatch):
    set_now(2026, 12, 16, 12, 30)
    ids = [post(user, kyiv(2027, 1, 5 + i, 19)) for i in range(3)]
    seen = []
    real = Database.get_connection

    def recording():
        seen.append((sys._getframe(1).f_code.co_name, threading.current_thread() is threading.main_thread()))
        return real()

    monkeypatch.setattr(Database, 'get_connection', staticmethod(recording))

    run(press(user, "reschedule_all", FakeContext()))      # no scheduler: stores times itself

    assert all(time_of(p) is not None and time_of(p) > kyiv(2026, 12, 16, 12, 30) for p in ids)
    callers = {name: on_main for name, on_main in seen}
    assert callers['plan_reschedule_all'] is False
    assert callers['set_scheduled_times'] is False
    assert callers['get_scheduling_config'] is False


# --- Shuffle -------------------------------------------------------------------------------------

def test_shuffle_never_moves_recurring_posts(user, set_now):
    set_now(2026, 12, 16, 12, 0)
    regular = [post(user, kyiv(2027, 1, 5 + i, 10)) for i in range(3)]
    rec = post(user, kyiv(2027, 1, 4, 10), recurring=True)
    before = {p: time_of(p) for p in regular}

    for _ in range(15):
        ctx = FakeContext(scheduler=RecordingScheduler())
        run(press(user, "shuffle_scheduled", ctx))
        assert time_of(rec) == kyiv(2027, 1, 4, 10)
        assert rec not in ctx.scheduler.jobs
        assert sorted(time_of(p) for p in regular) == sorted(before.values())


def test_shuffle_with_one_regular_and_one_recurring_has_nothing_to_do(user, set_now):
    set_now(2026, 12, 16, 12, 0)
    regular = post(user, kyiv(2027, 1, 5, 10))
    rec = post(user, kyiv(2027, 1, 4, 10), recurring=True)

    query = run(press(user, "shuffle_scheduled", FakeContext(scheduler=RecordingScheduler())))

    assert "Nothing to shuffle" in query.alert()
    assert time_of(regular) == kyiv(2027, 1, 5, 10)
    assert time_of(rec) == kyiv(2027, 1, 4, 10)


# --- Skip posts overdue for more than 24 hours ---------------------------------------------------
# Database.get_overdue_posts reads the real clock, so these use real past times.

def _ago(**kwargs):
    return (datetime.now(KYIV) - timedelta(**kwargs)).replace(microsecond=0)


def _buttons(query):
    edit = [entry for entry in query.log if entry[0] == 'edit'][-1]
    return {b.callback_data: b.text for row in edit[2]['reply_markup'].inline_keyboard for b in row}


def test_overdue_screen_offers_to_skip_old_posts(user):
    old = post(user, _ago(days=3))
    post(user, _ago(hours=2))

    query = run(press(user, "main_overdue", FakeContext()))

    buttons = _buttons(query)
    assert buttons["overdue_skip_older_24"] == "⏭ Skip posts older than 24 h (1)"
    assert "back in the queue" in query.last_text()
    assert_valid_messages(query=query)
    assert time_of(old) is not None


def test_overdue_command_offers_the_same_button(user):
    from bot.handlers.scheduling import overdue_handler
    post(user, _ago(days=2))

    msg = run(run_command(overdue_handler, user, FakeContext()))

    markup = msg.sent[-1][2]['reply_markup']
    assert "overdue_skip_older_24" in [b.callback_data for row in markup.inline_keyboard for b in row]


def test_no_skip_button_when_nothing_is_older_than_24h(user):
    post(user, _ago(hours=5))
    post(user, _ago(days=4), recurring=True)

    query = run(press(user, "main_overdue", FakeContext()))

    assert "overdue_skip_older_24" not in _buttons(query)


def test_skip_old_overdue_posts_puts_them_back_in_the_queue(user):
    old = [post(user, _ago(days=3)), post(user, _ago(hours=30))]
    recent = post(user, _ago(hours=2))
    rec = post(user, _ago(days=3), recurring=True)
    recent_time, rec_time = time_of(recent), time_of(rec)
    ctx = FakeContext(scheduler=RecordingScheduler())
    for p in old:
        ctx.scheduler.jobs[p] = time_of(p)

    query = run(press(user, "overdue_skip_older_24", ctx))

    for p in old:
        row = Database.get_post_by_id(p)
        assert row['scheduled_time'] is None and row['status'] == 'pending'
        assert os.path.exists(row['file_path'])
        assert p not in ctx.scheduler.jobs
    assert time_of(recent) == recent_time
    assert time_of(rec) == rec_time
    assert {p['id'] for p in Database.get_pending_posts(user.id, unscheduled_only=True)} == set(old)
    assert "2 posts" in query.last_text() and "queue" in query.last_text()
    assert_valid_messages(query=query)


def test_skip_old_overdue_posts_leaves_other_users_alone(user):
    other = FakeUser(user_id=user.id + 1)
    Database.add_user_channel(other.id, CH2, "Theirs")
    theirs = post(other, _ago(days=3), channel=CH2)

    query = run(press(user, "overdue_skip_older_24", FakeContext(scheduler=RecordingScheduler())))

    assert time_of(theirs) is not None
    assert "No posts" in query.last_text()


# --- Month calendar ------------------------------------------------------------------------------

def test_month_calendar_keeps_day_numbers_and_marks_busy_days():
    posts = {"2027-01-12": [{}] * 3, "2027-01-05": [{}] * 12}

    text = generate_mini_calendar(2027, 1, posts)

    check_telegram_html(text)
    grid = text.split("<pre>")[1].split("</pre>")[0].strip("\n").split("\n")
    header, weeks = grid[0], grid[1:]
    cells = [w[i:i + 4].strip() for w in weeks for i in range(0, len(w), 4)]
    days = [c for c in cells if c]
    assert days[:5] == ["1", "2", "3", "4", "5•"]
    assert "12•" in days and "13" in days and "31" in days
    assert len(days) == 31
    # Every column lines up under its weekday
    assert header.split() == ["Mo", "Tu", "We", "Th", "Fr", "Sa", "Su"]
    assert all(len(w) <= len(header) + 1 for w in weeks)
    second_week = [weeks[1][i:i + 4].strip() for i in range(0, len(weeks[1]), 4)]
    assert second_week[:2] == ["4", "5•"]                      # Monday 4, Tuesday 5
    assert "•" in text.split("</pre>")[1]           # the legend explains the mark


def test_month_calendar_screen(user):
    post(user, kyiv(2027, 1, 12, 10))

    query = run(press(user, "cal_nav_2027_1", FakeContext()))

    assert "12•" in query.last_text()
    assert _buttons(query)["cal_day_2027-01-12"] == "12 (1)"
    assert_valid_messages(query=query)
