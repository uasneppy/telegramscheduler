"""Bug 7 (handler part): a recurring end date before the first post is refused.

The end date is typed before the start time is chosen, so a start after the
end used to create a recurring post that could never run. Each path now
refuses with a message, schedules nothing and lets the user pick again.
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


def kyiv(*args):
    return KYIV.localize(datetime(*args))


@pytest.fixture(autouse=True)
def frozen_now(monkeypatch):
    now = kyiv(2026, 12, 16, 12, 0)
    for name, mod in list(sys.modules.items()):
        if (name == 'bot' or name.startswith('bot.')) and callable(getattr(mod, 'get_current_kyiv_time', None)):
            monkeypatch.setattr(mod, 'get_current_kyiv_time', lambda: now)
    return now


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


def single_post_with_end_date(user, ctx, end_text):
    pid = Database.add_post(user.id, media("rec.mp4"), media_type='video', description="hi",
                            mode=3, channel_id=CH)
    run(press(user, f"recurring_date_24_{pid}", ctx))
    run(send_text(user, end_text, ctx))
    assert Database.get_user_session(user.id)[0] == BotStates.RECURRING_START_TIME
    return pid


def assert_untouched(pid, ctx):
    post = Database.get_post_by_id(pid)
    assert not post['is_recurring']
    assert post['scheduled_time'] is None
    assert pid not in ctx.scheduler.jobs


def test_typed_start_after_end_date_is_refused(user):
    ctx = FakeContext(scheduler=RecordingScheduler())
    pid = single_post_with_end_date(user, ctx, "2027-01-01 12:00")
    run(press(user, "recurring_start_custom", ctx))

    msg = run(send_text(user, "2027-02-01 10:00", ctx))

    text = msg.texts()[-1]
    assert "end date (2027-01-01 12:00) is before the first post (2027-02-01 10:00)" in text
    assert Database.get_user_session(user.id)[0] == BotStates.WAITING_RECURRING_START_TIME
    assert_untouched(pid, ctx)

    # An earlier start then works
    msg = run(send_text(user, "2026-12-20 10:00", ctx))
    assert "Recurring Post Scheduled" in msg.texts()[-1]
    assert Database.get_post_by_id(pid)['scheduled_time'] == kyiv(2026, 12, 20, 10, 0)


def test_typed_start_equal_to_end_date_is_refused(user):
    ctx = FakeContext(scheduler=RecordingScheduler())
    pid = single_post_with_end_date(user, ctx, "2027-01-01 12:00")
    run(press(user, "recurring_start_custom", ctx))

    msg = run(send_text(user, "2027-01-01 12:00", ctx))

    assert "is at the same time as the first post" in msg.texts()[-1]
    assert_untouched(pid, ctx)


def test_start_button_after_end_date_is_refused(user):
    ctx = FakeContext(scheduler=RecordingScheduler())
    pid = single_post_with_end_date(user, ctx, "2026-12-17 09:00")

    query = run(press(user, "recurring_start_tomorrow10", ctx))

    assert "end date (2026-12-17 09:00) is before the first post (2026-12-17 10:00)" in query.last_text()
    assert Database.get_user_session(user.id)[0] == BotStates.RECURRING_START_TIME
    assert_untouched(pid, ctx)
    # The start choices are offered again
    edit = [entry for entry in query.log if entry[0] == 'edit'][-1]
    buttons = [b.callback_data for row in edit[2]['reply_markup'].inline_keyboard for b in row]
    assert "recurring_start_now" in buttons and "recurring_start_custom" in buttons

    query = run(press(user, "recurring_start_now", ctx))
    assert "Recurring Post Scheduled" in query.last_text()
    assert pid in ctx.scheduler.jobs


def test_bulk_recurring_end_date_already_passed_is_refused(user):
    ctx = FakeContext(scheduler=RecordingScheduler())
    ids = [Database.add_post(user.id, media(f"q{i}.jpg"), mode=1, channel_id=CH) for i in range(2)]
    # The end date was in the future when typed, but the user came back too late
    Database.update_user_session(user.id, BotStates.RECURRING_BULK_CHANNEL, {
        'interval_hours': 24, 'recurring_count': None,
        'recurring_end_date': kyiv(2026, 12, 16, 11, 0).isoformat(),
    })

    query = run(press(user, f"recurring_channel_{CH}_24_date", ctx))

    assert "end date (2026-12-16 11:00) is before the first post" in query.last_text()
    for pid in ids:
        assert_untouched(pid, ctx)


def test_editing_end_date_before_next_run_is_refused(user):
    ctx = FakeContext(scheduler=RecordingScheduler())
    pid = Database.add_post(user.id, media("rec2.mp4"), media_type='video', mode=3, channel_id=CH,
                            scheduled_time=kyiv(2027, 1, 10, 10, 0))
    conn = Database.get_connection()
    conn.execute("UPDATE posts SET is_recurring = 1, recurring_interval_hours = 24, "
                 "recurring_end_date = ? WHERE id = ?", (kyiv(2027, 3, 1, 0, 0).isoformat(), pid))
    conn.commit()
    conn.close()
    Database.update_user_session(user.id, BotStates.RECURRING_EDIT_END_DATE,
                                 {'editing_recurring_id': pid, 'editing_type': 'end_date'})

    msg = run(send_text(user, "2027-01-05 10:00", ctx))

    assert "end date (2027-01-05 10:00) is before the next post (2027-01-10 10:00)" in msg.texts()[-1]
    assert Database.get_user_session(user.id)[0] == BotStates.RECURRING_EDIT_END_DATE
    assert Database.get_post_by_id(pid)['recurring_end_date'] == kyiv(2027, 3, 1, 0, 0)

    msg = run(send_text(user, "2027-02-01 10:00", ctx))
    assert "End Date Updated" in msg.texts()[-1]
    assert Database.get_post_by_id(pid)['recurring_end_date'] == kyiv(2027, 2, 1, 10, 0)
