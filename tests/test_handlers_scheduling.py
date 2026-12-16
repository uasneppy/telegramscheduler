"""Scheduling, batches, bulk edit and calendar handlers: slot math, job re-arming,
DST, calendar day boundaries and Markdown safety."""

import sys
from datetime import datetime

import pytest
import pytz

from handler_helpers import (
    FakeContext, FakeMessage, FakeUpdate, FakeUser, RecordingScheduler,
    press, run, run_command, send_text,
)
from bot.database import Database
from config import BotStates

KYIV = pytz.timezone('Europe/Kiev')
CH = "-1001"


def kyiv(*args):
    return KYIV.localize(datetime(*args))


@pytest.fixture
def set_now(monkeypatch):
    """Freeze get_current_kyiv_time in every bot module that holds a reference."""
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
    Database.update_scheduling_config(u.id, 10, 20, 2)
    return u


def queue(user, n, channel=CH):
    return [Database.add_post(user.id, f"/q{i}.jpg", mode=1, channel_id=channel) for i in range(n)]


def stored(post_id):
    return Database.get_post_by_id(post_id)['scheduled_time']


def wall(post_id):
    t = stored(post_id)
    if isinstance(t, str):
        t = datetime.fromisoformat(t)
    return t.astimezone(KYIV).strftime('%m-%d %H:%M')


def raw_time(post_id):
    conn = Database.get_connection()
    value = conn.execute('SELECT scheduled_time FROM posts WHERE id = ?', (post_id,)).fetchone()[0]
    conn.close()
    return value


def all_times(user):
    conn = Database.get_connection()
    rows = conn.execute("SELECT scheduled_time FROM posts WHERE user_id = ? AND status = 'pending' "
                        "AND scheduled_time IS NOT NULL", (user.id,)).fetchall()
    conn.close()
    return [r[0] for r in rows]


def bulk_edit(user, text, post_ids, ctx):
    from bot.handlers.scheduling import handle_bulk_edit_input
    message = FakeMessage(user=user, text=text)
    run(handle_bulk_edit_input(FakeUpdate(user, message=message), user, text,
                               {'posts': post_ids, 'scope': 'All Posts'}, ctx))
    return message


# --- 1. next available slot ------------------------------------------------------

def test_next_slot_today_starts_after_now(user, set_now):
    set_now(2027, 1, 10, 15, 7)
    ids = queue(user, 3)
    ctx = FakeContext(scheduler=RecordingScheduler())
    run(press(user, "schedule_next_slot", ctx))
    assert [wall(i) for i in ids] == ['01-10 16:00', '01-10 18:00', '01-11 10:00']
    assert sorted(ctx.scheduler.jobs) == sorted(ids)


def test_next_slot_continues_after_latest_without_collision(user, set_now):
    set_now(2027, 1, 10, 15, 7)
    Database.add_post(user.id, "/old.jpg", mode=1, channel_id=CH, scheduled_time=kyiv(2027, 1, 11, 14, 0))
    ids = queue(user, 3)
    run(press(user, "schedule_next_slot", FakeContext(scheduler=RecordingScheduler())))
    assert [wall(i) for i in ids] == ['01-11 16:00', '01-11 18:00', '01-12 10:00']
    assert len(set(all_times(user))) == 4


def test_next_slot_rolls_to_next_window_after_late_post(user, set_now):
    set_now(2027, 1, 10, 9, 0)
    Database.add_post(user.id, "/old.jpg", mode=1, channel_id=CH, scheduled_time=kyiv(2027, 1, 10, 19, 30))
    ids = queue(user, 2)
    run(press(user, "schedule_next_slot", FakeContext(scheduler=RecordingScheduler())))
    assert [wall(i) for i in ids] == ['01-11 10:00', '01-11 12:00']


def test_next_slot_across_dst_keeps_wall_clock(user, set_now):
    # Kyiv springs forward on 2027-03-28
    set_now(2027, 3, 27, 9, 0)
    Database.add_post(user.id, "/old.jpg", mode=1, channel_id=CH, scheduled_time=kyiv(2027, 3, 27, 18, 0))
    ids = queue(user, 2)
    run(press(user, "schedule_next_slot", FakeContext(scheduler=RecordingScheduler())))
    assert raw_time(ids[0]) == '2027-03-28T10:00:00+03:00'
    assert raw_time(ids[1]) == '2027-03-28T12:00:00+03:00'


# --- 2/3. bulk edit re-arms jobs and skips past slots ------------------------------

def scheduled_posts(user, *times):
    return [Database.add_post(user.id, f"/s{i}.jpg", mode=1, channel_id=CH, scheduled_time=t)
            for i, t in enumerate(times)]


def test_bulk_edit_rearms_scheduler_jobs(user, set_now):
    set_now(2027, 1, 10, 9, 0)
    ids = scheduled_posts(user, kyiv(2027, 1, 20, 10, 0), kyiv(2027, 1, 20, 12, 0))
    ctx = FakeContext(scheduler=RecordingScheduler())
    bulk_edit(user, "10 20 2 2027-01-12", ids, ctx)
    assert [wall(i) for i in ids] == ['01-12 10:00', '01-12 12:00']
    assert ctx.scheduler.jobs == {ids[0]: kyiv(2027, 1, 12, 10, 0), ids[1]: kyiv(2027, 1, 12, 12, 0)}


def test_bulk_edit_today_skips_past_slots(user, set_now):
    set_now(2027, 1, 10, 15, 0)
    ids = scheduled_posts(user, *[kyiv(2027, 1, 20, h, 0) for h in (10, 12, 14, 16)])
    bulk_edit(user, "10 20 2 2027-01-10", ids, FakeContext(scheduler=RecordingScheduler()))
    assert [wall(i) for i in ids] == ['01-10 16:00', '01-10 18:00', '01-11 10:00', '01-11 12:00']


def test_bulk_edit_today_auto_interval_skips_past(user, set_now):
    now = set_now(2027, 1, 10, 15, 0)
    ids = scheduled_posts(user, *[kyiv(2027, 1, 20, h, 0) for h in (10, 12, 14, 16)])
    bulk_edit(user, "10 20 2027-01-10", ids, FakeContext(scheduler=RecordingScheduler()))
    for i in ids:
        t = datetime.fromisoformat(raw_time(i))
        assert t > now
        assert 10 <= t.astimezone(KYIV).hour < 20


# --- 4. DST in custom dates ------------------------------------------------------

def test_custom_date_across_dst_keeps_wall_clock(user, set_now):
    set_now(2027, 3, 20, 9, 0)
    ids = queue(user, 3)
    Database.update_user_session(user.id, BotStates.WAITING_DATE_INPUT)
    run(send_text(user, "2027-03-27 10:00 24", FakeContext(scheduler=RecordingScheduler())))
    assert [raw_time(i) for i in ids] == [
        '2027-03-27T10:00:00+02:00', '2027-03-28T10:00:00+03:00', '2027-03-29T10:00:00+03:00']


# --- 5. calendar day boundaries ----------------------------------------------------

def test_calendar_day_shows_night_posts(user, set_now):
    set_now(2027, 1, 5, 9, 0)
    scheduled_posts(user, kyiv(2027, 1, 10, 1, 30), kyiv(2027, 1, 10, 12, 0))
    query = run(press(user, "cal_day_2027-01-10", FakeContext()))
    text = query.last_text()
    assert '01:30' in text and '12:00' in text


def test_calendar_month_counts_post_on_first_night(user, set_now):
    set_now(2027, 1, 5, 9, 0)
    scheduled_posts(user, kyiv(2027, 2, 1, 0, 30))
    feb = run(press(user, "cal_nav_2027_2", FakeContext())).last_text()
    jan = run(press(user, "cal_nav_2027_1", FakeContext())).last_text()
    assert 'Total posts this month:</b> 1' in feb
    assert 'Total posts this month:</b> 0' in jan


# --- 6. one window rule ------------------------------------------------------------

def test_custom_date_later_posts_stay_in_window(user, set_now):
    set_now(2027, 1, 10, 9, 0)
    ids = queue(user, 5)
    Database.update_user_session(user.id, BotStates.WAITING_DATE_INPUT)
    run(send_text(user, "2027-01-12 16:00 2", FakeContext(scheduler=RecordingScheduler())))
    assert [wall(i) for i in ids] == ['01-12 16:00', '01-12 18:00', '01-13 10:00', '01-13 12:00', '01-13 14:00']


def test_bulk_edit_interval_excludes_end_hour(user, set_now):
    set_now(2027, 1, 10, 9, 0)
    ids = scheduled_posts(user, *[kyiv(2027, 1, 20, 10, i) for i in range(6)])
    bulk_edit(user, "10 20 2 2027-01-12", ids, FakeContext(scheduler=RecordingScheduler()))
    assert [wall(i) for i in ids] == ['01-12 10:00', '01-12 12:00', '01-12 14:00', '01-12 16:00',
                                       '01-12 18:00', '01-13 10:00']


# --- 7. schedule all / batches don't stack ---------------------------------------------

def test_schedule_all_twice_does_not_stack(user, set_now):
    set_now(2027, 1, 10, 9, 0)
    first = queue(user, 2)
    run(press(user, "schedule_current", FakeContext(scheduler=RecordingScheduler())))
    assert [wall(i) for i in first] == ['01-11 10:00', '01-11 12:00']
    second = queue(user, 2)
    run(press(user, "schedule_current", FakeContext(scheduler=RecordingScheduler())))
    assert [wall(i) for i in second] == ['01-11 14:00', '01-11 16:00']


def make_batch(user, name, n, channel=CH):
    batch_id = Database.create_batch(user.id, name, channel)
    ids = [Database.add_post_to_batch(user.id, f"/{name}{i}.jpg", batch_id) for i in range(n)]
    return batch_id, ids


def test_single_batch_starts_after_channel_posts(user, set_now):
    set_now(2027, 1, 10, 9, 0)
    scheduled_posts(user, kyiv(2027, 1, 11, 14, 0))
    batch_id, ids = make_batch(user, "b", 2)
    run(press(user, f"batch_schedule_{batch_id}", FakeContext(scheduler=RecordingScheduler())))
    assert [wall(i) for i in ids] == ['01-11 16:00', '01-11 18:00']


def test_single_batch_cannot_be_scheduled_twice(user, set_now):
    set_now(2027, 1, 10, 9, 0)
    batch_id, ids = make_batch(user, "b", 2)
    run(press(user, f"batch_schedule_{batch_id}", FakeContext(scheduler=RecordingScheduler())))
    before = [raw_time(i) for i in ids]
    ctx = FakeContext(scheduler=RecordingScheduler())
    query = run(press(user, f"batch_schedule_{batch_id}", ctx))
    assert [raw_time(i) for i in ids] == before
    assert ctx.scheduler.jobs == {}
    assert 'already scheduled' in query.last_text()


def test_schedule_all_batches_after_existing_and_keeps_queue(user, set_now):
    set_now(2027, 1, 10, 9, 0)
    scheduled_posts(user, kyiv(2027, 1, 11, 12, 0))
    queued = queue(user, 1)
    _b1, ids1 = make_batch(user, "a", 1)
    _b2, ids2 = make_batch(user, "b", 1)
    run(press(user, "batch_schedule_all", FakeContext(scheduler=RecordingScheduler())))
    assert sorted(wall(i) for i in ids1 + ids2) == ['01-11 14:00', '01-11 16:00']
    # A regular queued upload is not part of any batch and must survive
    assert Database.get_post_by_id(queued[0]) is not None


# --- 8. typed schedule settings ------------------------------------------------------

def test_typed_schedule_settings_reset_state_and_count_queue_only(user, set_now):
    set_now(2027, 1, 10, 9, 0)
    scheduled_posts(user, kyiv(2027, 1, 20, 10, 0), kyiv(2027, 1, 20, 12, 0))
    queue(user, 3)
    Database.update_user_session(user.id, BotStates.WAITING_SCHEDULE_INPUT)
    message = run(send_text(user, "10 20 2", FakeContext()))
    reply = message.texts()[-1]
    assert 'Preview for 3 posts' in reply
    mode, _ = Database.get_user_session(user.id)
    assert mode == BotStates.IDLE


# --- 9. Markdown-safe channel names ----------------------------------------------------

@pytest.fixture
def odd_user():
    u = FakeUser(user_id=77)
    Database.add_user_channel(u.id, "@my_channel", "@my_channel")
    Database.update_scheduling_config(u.id, 10, 20, 2)
    return u


def test_schedule_panel_and_results_escape_channel_names(odd_user, set_now):
    set_now(2027, 1, 10, 9, 0)
    queue(odd_user, 2, channel="@my_channel")
    run(run_command(__import__('bot.handlers', fromlist=['x']).schedule_handler, odd_user, FakeContext()))
    run(press(odd_user, "schedule_current", FakeContext(scheduler=RecordingScheduler())))
    queue(odd_user, 1, channel="@my_channel")
    query = run(press(odd_user, "schedule_next_slot", FakeContext(scheduler=RecordingScheduler())))
    assert 'Successfully scheduled' in query.last_text()


def test_calendar_and_bulk_edit_escape_channel_names(odd_user, set_now):
    set_now(2027, 1, 10, 9, 0)
    Database.add_post(odd_user.id, "/a.jpg", mode=1, channel_id="@my_channel",
                      scheduled_time=kyiv(2027, 1, 12, 10, 0))
    assert 'my' in run(press(odd_user, "cal_day_2027-01-12", FakeContext())).last_text()
    assert 'Week' in run(press(odd_user, "cal_week", FakeContext())).last_text()
    from bot.handlers import bulkedit_handler, clearscheduled_handler
    run(run_command(bulkedit_handler, odd_user, FakeContext()))
    assert 'Bulk Edit' in run(press(odd_user, "bulkedit_channel_@my_channel", FakeContext())).last_text()
    run(run_command(clearscheduled_handler, odd_user, FakeContext()))


def test_batch_messages_escape_channel_names(odd_user, set_now):
    set_now(2027, 1, 10, 9, 0)
    batch_id, _ids = make_batch(odd_user, "b", 1, channel="@my_channel")
    assert 'Batch Details' in run(press(odd_user, f"batch_select_{batch_id}", FakeContext())).last_text()


# --- 10. bulk edit parser ----------------------------------------------------------------

def test_bulk_edit_parser_rejects_ignored_channel_option(set_now):
    set_now(2027, 1, 10, 9, 0)
    from bot.utils import parse_bulk_edit_input
    result = parse_bulk_edit_input("10 20 2 @chan")
    assert result[0] is False
