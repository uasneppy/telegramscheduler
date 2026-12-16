"""Per-channel posting schedules: storage, the Posting schedule screens, and every
place posts get times (schedule all, next slot, batches, custom date, bulk edit,
reschedule all, overdue, recurring start) following the channel's own rules."""

import os
import sqlite3
import sys
from datetime import date, datetime

import pytest
import pytz

from handler_helpers import (
    FakeCallbackQuery, FakeContext, FakeMessage, FakeUpdate, FakeUser, RecordingScheduler,
    press, run, send_text,
)
from bot.database import Database
from bot.slots import SlotRules
from bot.states import BotStates

KYIV = pytz.timezone('Europe/Kiev')
NIGHT = "-1001"          # gets its own schedule in most tests
DAY = "-1002"            # follows the user's default (10-20, every 2 hours)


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
    Database.add_user_channel(u.id, NIGHT, "Night <b>&amp; owls")
    Database.add_user_channel(u.id, DAY, "Day")
    Database.update_scheduling_config(u.id, 10, 20, 2)
    return u


def night_rules(user, **extra):
    Database.set_channel_schedule(user.id, NIGHT, window=(22 * 60, 2 * 60, 60), **extra)


def queue(user, n, channel):
    return [Database.add_post(user.id, f"/{channel}{i}.jpg", mode=1, channel_id=channel) for i in range(n)]


def wall(post_id):
    t = Database.get_post_by_id(post_id)['scheduled_time']
    if isinstance(t, str):
        t = datetime.fromisoformat(t)
    return t.astimezone(KYIV).strftime('%m-%d %H:%M')


def mode(user):
    return Database.get_user_session(user.id)[0]


def buttons(markup):
    return [b.callback_data for row in markup.inline_keyboard for b in row]


def last_markup(query):
    for kind, payload, kwargs in reversed(query.log):
        if kind == 'edit':
            return kwargs['reply_markup']
        if kind == 'markup':
            return payload


# --- storage and migration -----------------------------------------------------------------------

def test_old_database_upgrades_and_keeps_hour_settings():
    from config import DATABASE_PATH
    from bot.database import init_database
    for suffix in ('', '-wal', '-shm'):
        if os.path.exists(DATABASE_PATH + suffix):
            os.remove(DATABASE_PATH + suffix)
    conn = sqlite3.connect(DATABASE_PATH)
    conn.execute('''CREATE TABLE scheduling_config (user_id INTEGER PRIMARY KEY, start_hour INTEGER DEFAULT 10,
                    end_hour INTEGER DEFAULT 20, interval_hours INTEGER DEFAULT 2,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)''')
    conn.execute('INSERT INTO scheduling_config (user_id, start_hour, end_hour, interval_hours) VALUES (7, 9, 17, 4)')
    conn.commit()
    conn.close()
    init_database()
    init_database()     # a second start changes nothing
    assert Database.get_slot_rules(7) == SlotRules.from_hours(9, 17, 4)
    assert Database.get_scheduling_config(7) == (9, 17, 4)
    assert Database.get_slot_rules(8) == SlotRules()
    assert Database.get_channel_slot_rules(7, ["-100"]) == {"-100": (SlotRules.from_hours(9, 17, 4), False)}


def test_saving_hours_keeps_reminder_settings(user):
    # INSERT OR REPLACE used to wipe the reminder columns of the row
    Database.update_reminder_settings(user.id, enabled=False, threshold=3)
    Database.update_scheduling_config(user.id, 9, 18, 3)
    enabled, threshold, _ = Database.get_reminder_settings(user.id)
    assert (enabled, threshold) == (False, 3)


def test_minute_default_and_spread_are_stored(user):
    Database.set_default_slot_rules(user.id, 9 * 60 + 30, 21 * 60 + 15, 90, jitter=10)
    rules = Database.get_slot_rules(user.id)
    assert (rules.start, rules.end, rules.interval, rules.jitter) == (570, 1275, 90, 10)
    # Hour columns stay readable by older code: whole hours nearest the window
    Database.update_scheduling_config(user.id, 10, 20, 2)
    rules = Database.get_slot_rules(user.id)
    assert (rules.start, rules.end, rules.interval, rules.jitter) == (600, 1200, 120, 10)


def test_channel_rules_override_the_default_part_by_part(user):
    Database.set_default_jitter(user.id, 15)
    Database.set_channel_schedule(user.id, NIGHT, weekdays={5, 6})
    rules, own = Database.get_channel_slot_rules(user.id, [NIGHT])[NIGHT]
    assert own and rules.start == 600 and rules.jitter == 15 and rules.weekdays == {5, 6}
    night_rules(user)
    Database.set_channel_schedule(user.id, NIGHT, jitter=0,
                                  blackouts=[(date(2027, 1, 12), date(2027, 1, 14))])
    rules = Database.get_slot_rules(user.id, NIGHT)
    assert (rules.start, rules.end, rules.interval, rules.jitter) == (1320, 120, 60, 0)
    assert rules.blackouts == ((date(2027, 1, 12), date(2027, 1, 14)),)
    assert Database.get_slot_rules(user.id, DAY) == SlotRules.from_hours(10, 20, 2).with_(jitter=15)
    Database.clear_channel_schedule(user.id, NIGHT)
    assert Database.get_channel_slot_rules(user.id, [NIGHT])[NIGHT][1] is False


def test_username_channel_moving_to_its_id_keeps_its_schedule(user):
    from bot.handlers.channels import _move_channel_rows
    Database.add_user_channel(user.id, "@owls", "Owls")
    Database.set_channel_schedule(user.id, "@owls", window=(22 * 60, 2 * 60, 60))
    _move_channel_rows(user.id, "@owls", "-1009")
    assert Database.get_slot_rules(user.id, "-1009").start == 22 * 60
    assert Database.get_channel_schedule(user.id, "@owls")['start'] is None


def test_clearing_all_data_removes_channel_schedules(user):
    night_rules(user)
    Database.clear_all_user_data(user.id)
    assert Database.get_channel_schedule(user.id, NIGHT)['start'] is None


# --- the Posting schedule screens --------------------------------------------------------------

def test_channels_menu_has_a_posting_schedule_button(user):
    query = run(press(user, "main_channels"))
    assert "chs_list" in buttons(last_markup(query))


def test_channel_list_marks_channels_with_own_rules(user):
    night_rules(user)
    query = run(press(user, "chs_list"))
    text = query.last_text()
    assert "Night &lt;b&gt;&amp;amp; owls 🗓" not in text      # names are on buttons
    labels = [b.text for row in last_markup(query).inline_keyboard for b in row]
    assert "📺 Night <b>&amp; owls 🗓" in labels and "📺 Day" in labels
    assert "10:00 - 20:00, every 2 hours" in text


def test_channel_screen_shows_effective_rules(user, set_now):
    set_now(2027, 1, 10, 15, 0)
    query = run(press(user, f"chs_ch_{NIGHT}"))
    text = query.last_text()
    assert "follows your default schedule" in text and "Night &lt;b&gt;&amp;amp; owls" in text
    assert "Next free slots:</b> Sun 10 Jan 16:00, Sun 10 Jan 18:00, Mon 11 Jan 10:00" in text
    assert f"chs_reset_{NIGHT}" not in buttons(last_markup(query))
    night_rules(user)
    text = run(press(user, f"chs_ch_{NIGHT}")).last_text()
    assert "22:00 - 2:00 (next day) (Kyiv)" in text and "has its own rules" in text
    assert "Sun 10 Jan 22:00, Sun 10 Jan 23:00, Mon 11 Jan 00:00" in text


def test_typed_window_for_a_channel(user, set_now):
    set_now(2027, 1, 10, 15, 0)
    query = run(press(user, f"chs_win_{NIGHT}"))
    assert mode(user) == BotStates.WAITING_CHANNEL_SCHEDULE
    assert "22:00 2:00" in query.last_text()
    message = run(send_text(user, "22:00 2:00 45m"))
    assert "Window saved" in message.texts()[-1]
    assert mode(user) == BotStates.IDLE
    rules = Database.get_slot_rules(user.id, NIGHT)
    assert (rules.start, rules.end, rules.interval) == (1320, 120, 45)
    assert Database.get_slot_rules(user.id, DAY) == SlotRules.from_hours(10, 20, 2)


def test_bad_window_is_explained_and_can_be_retyped(user):
    run(press(user, f"chs_win_{NIGHT}"))
    message = run(send_text(user, "10 11 2"))
    assert "longer than the daily window" in message.texts()[-1]
    assert mode(user) == BotStates.WAITING_CHANNEL_SCHEDULE
    message = run(send_text(user, "<b> & 2 3"))      # echoed safely in the HTML reply
    assert message.texts() and mode(user) == BotStates.WAITING_CHANNEL_SCHEDULE
    run(send_text(user, "-"))
    assert mode(user) == BotStates.IDLE
    assert Database.get_channel_schedule(user.id, NIGHT)['start'] is None


def test_new_window_switches_off_a_spread_that_no_longer_fits(user):
    night_rules(user, jitter=30)
    run(press(user, f"chs_win_{NIGHT}"))
    message = run(send_text(user, "22 2 30m"))
    assert "random spread was switched off" in message.texts()[-1]
    assert Database.get_slot_rules(user.id, NIGHT).jitter == 0


def test_spread_buttons(user):
    query = run(press(user, f"chs_spr_{NIGHT}"))
    assert f"chs_j_15_{NIGHT}" in buttons(last_markup(query))
    run(press(user, f"chs_j_15_{NIGHT}"))
    assert Database.get_slot_rules(user.id, NIGHT).jitter == 15
    Database.set_channel_schedule(user.id, NIGHT, window=(600, 660, 20))
    query = run(press(user, f"chs_j_30_{NIGHT}"))
    assert "shorter than the interval" in query.alert()
    assert Database.get_slot_rules(user.id, NIGHT).jitter == 15
    run(press(user, f"chs_j_d_{NIGHT}"))
    assert Database.get_channel_schedule(user.id, NIGHT)['jitter'] is None


def test_weekday_toggles(user):
    query = run(press(user, f"chs_days_{NIGHT}"))
    labels = [b.text for row in last_markup(query).inline_keyboard for b in row]
    assert "✅ Mon" in labels
    query = run(press(user, f"chs_wd_6_{NIGHT}"))
    assert Database.get_slot_rules(user.id, NIGHT).weekdays == frozenset(range(6))
    labels = [b.text for row in last_markup(query).inline_keyboard for b in row]
    assert "▫️ Sun" in labels
    run(press(user, f"chs_wd_w_{NIGHT}"))
    assert Database.get_slot_rules(user.id, NIGHT).weekdays == frozenset(range(5))
    run(press(user, f"chs_wd_a_{NIGHT}"))
    assert Database.get_channel_schedule(user.id, NIGHT)['weekdays'] is None
    Database.set_channel_schedule(user.id, NIGHT, weekdays={2})
    query = run(press(user, f"chs_wd_2_{NIGHT}"))
    assert "at least one" in query.alert()
    assert Database.get_slot_rules(user.id, NIGHT).weekdays == {2}


def test_blackout_dates_typed_merged_and_cleared(user, set_now):
    set_now(2027, 1, 10, 15, 0)
    run(press(user, f"chs_bo_{NIGHT}"))
    assert mode(user) == BotStates.WAITING_CHANNEL_BLACKOUTS
    run(send_text(user, "2027-01-12, 2027-01-20 to 2027-01-22"))
    assert mode(user) == BotStates.IDLE
    run(press(user, f"chs_bo_{NIGHT}"))
    message = run(send_text(user, "2027-01-13"))
    assert "Blackout dates saved" in message.texts()[-1]
    assert Database.get_slot_rules(user.id, NIGHT).blackouts == (
        (date(2027, 1, 12), date(2027, 1, 13)), (date(2027, 1, 20), date(2027, 1, 22)))
    run(press(user, f"chs_bo_{NIGHT}"))
    message = run(send_text(user, "2027-01-05"))
    assert "in the past" in message.texts()[-1]
    assert mode(user) == BotStates.WAITING_CHANNEL_BLACKOUTS
    query = run(press(user, f"chs_boclr_{NIGHT}"))
    assert Database.get_slot_rules(user.id, NIGHT).blackouts == ()
    assert mode(user) == BotStates.IDLE and "Posting schedule" in query.last_text()


def test_too_many_blackout_periods(user, set_now):
    set_now(2027, 1, 10, 15, 0)
    Database.set_channel_schedule(user.id, NIGHT, blackouts=[(date(2027, 2, d), date(2027, 2, d))
                                                             for d in range(1, 41, 2) if d <= 28] +
                                  [(date(2027, 3, d), date(2027, 3, d)) for d in range(1, 13, 2)])
    run(press(user, f"chs_bo_{NIGHT}"))
    message = run(send_text(user, "2027-04-01"))
    assert "more than 20" in message.texts()[-1]


def test_use_my_default_resets_the_channel(user):
    night_rules(user, weekdays={1})
    query = run(press(user, f"chs_reset_{NIGHT}"))
    assert "follows your default schedule" in query.last_text()
    assert Database.get_channel_slot_rules(user.id, [NIGHT])[NIGHT] == (SlotRules.from_hours(10, 20, 2), False)


def test_someone_elses_channel_is_refused(user):
    other = FakeUser(user_id=99)
    query = run(press(other, f"chs_ch_{NIGHT}"))
    assert "don't have access" in query.alert()
    Database.set_channel_schedule(user.id, NIGHT, weekdays={1})
    run(press(other, f"chs_reset_{NIGHT}"))
    assert Database.get_slot_rules(user.id, NIGHT).weekdays == {1}


def test_username_channel_ids_with_underscores(user):
    Database.add_user_channel(user.id, "@night_owls_x", "Owls")
    run(press(user, "chs_wd_0_@night_owls_x"))
    run(press(user, "chs_j_10_@night_owls_x"))
    rules = Database.get_slot_rules(user.id, "@night_owls_x")
    assert rules.weekdays == frozenset(range(1, 7)) and rules.jitter == 10


# --- scheduling follows the channel's rules ----------------------------------------------------

def test_schedule_options_show_channel_rules(user):
    night_rules(user)
    queue(user, 1, NIGHT)
    from bot.handlers.scheduling import build_schedule_options
    text, _markup = build_schedule_options(user)
    assert "Channels with their own schedule" in text and "Night &lt;b&gt;&amp;amp; owls" in text
    assert "22:00 - 2:00 (next day)" in text


def test_schedule_all_uses_each_channels_rules(user, set_now):
    set_now(2027, 1, 10, 9, 0)
    night_rules(user)
    night = queue(user, 3, NIGHT)
    day = queue(user, 2, DAY)
    ctx = FakeContext(scheduler=RecordingScheduler())
    run(press(user, "schedule_current", ctx))
    # From tomorrow: the small hours of the window that opened tonight, then tomorrow night
    assert [wall(i) for i in night] == ['01-11 00:00', '01-11 01:00', '01-11 22:00']
    assert [wall(i) for i in day] == ['01-11 10:00', '01-11 12:00']
    assert sorted(ctx.scheduler.jobs) == sorted(night + day)


def test_next_slot_uses_the_channels_rules_and_days(user, set_now):
    set_now(2027, 1, 15, 15, 0)     # a Friday
    night_rules(user, weekdays={0, 1, 2, 3, 4})
    night = queue(user, 4, NIGHT)
    day = queue(user, 1, DAY)
    run(press(user, "schedule_next_slot", FakeContext(scheduler=RecordingScheduler())))
    # Saturday and Sunday are off: Friday evening, then Monday's small hours
    assert [wall(i) for i in night] == ['01-15 22:00', '01-15 23:00', '01-18 00:00', '01-18 01:00']
    assert [wall(i) for i in day] == ['01-15 16:00']


def test_blackout_dates_are_skipped(user, set_now):
    set_now(2027, 1, 10, 9, 0)
    Database.set_channel_schedule(user.id, DAY, blackouts=[(date(2027, 1, 11), date(2027, 1, 12))])
    ids = queue(user, 6, DAY)
    run(press(user, "schedule_current", FakeContext(scheduler=RecordingScheduler())))
    assert [wall(i) for i in ids] == ['01-13 10:00', '01-13 12:00', '01-13 14:00', '01-13 16:00',
                                      '01-13 18:00', '01-14 10:00']


def test_random_spread_is_the_same_in_preview_and_schedule(user, set_now):
    set_now(2027, 1, 10, 9, 0)
    Database.set_default_jitter(user.id, 30)
    ids = queue(user, 5, DAY)
    from bot.handlers.scheduling import schedule_all_times
    preview = schedule_all_times(user.id, Database.get_unscheduled_posts(user.id))
    run(press(user, "schedule_current", FakeContext(scheduler=RecordingScheduler())))
    stored = [datetime.fromisoformat(str(Database.get_post_by_id(i)['scheduled_time'])) for i in ids]
    assert sorted(stored) == sorted(preview)
    slots = [kyiv(2027, 1, 11, h) for h in (10, 12, 14, 16, 18)]
    for when, slot in zip(sorted(stored), slots):
        assert slot <= when <= slot.replace(minute=30)


def test_batch_follows_its_channels_rules(user, set_now):
    set_now(2027, 1, 10, 9, 0)
    night_rules(user)
    batch_id = Database.create_batch(user.id, "late", NIGHT)
    ids = [Database.add_post_to_batch(user.id, f"/b{i}.jpg", batch_id) for i in range(2)]
    run(press(user, f"batch_schedule_{batch_id}", FakeContext(scheduler=RecordingScheduler())))
    assert [wall(i) for i in ids] == ['01-11 00:00', '01-11 01:00']


def test_custom_date_follows_the_channel_window(user, set_now):
    set_now(2027, 1, 10, 9, 0)
    night_rules(user)
    ids = queue(user, 3, NIGHT)
    Database.update_user_session(user.id, BotStates.WAITING_DATE_INPUT)
    run(send_text(user, "2027-01-12 23:00 1", FakeContext(scheduler=RecordingScheduler())))
    assert [wall(i) for i in ids] == ['01-12 23:00', '01-13 00:00', '01-13 01:00']


def test_custom_date_outside_the_channel_window_is_refused(user, set_now):
    set_now(2027, 1, 10, 9, 0)
    night_rules(user)
    ids = queue(user, 1, NIGHT)
    Database.update_user_session(user.id, BotStates.WAITING_DATE_INPUT)
    message = run(send_text(user, "2027-01-12 12:00 1", FakeContext(scheduler=RecordingScheduler())))
    assert Database.get_post_by_id(ids[0])['scheduled_time'] is None
    assert "22:00 - 2:00" in message.texts()[-1]


def test_bulk_edit_of_one_channel_accepts_an_overnight_window(user, set_now):
    set_now(2027, 1, 10, 9, 0)
    night_rules(user)
    ids = [Database.add_post(user.id, f"/s{i}.jpg", mode=1, channel_id=NIGHT, scheduled_time=kyiv(2027, 1, 20, 23))
           for i in range(3)]
    from bot.handlers.scheduling import handle_bulk_edit_input
    message = FakeMessage(user=user, text="22:30 1:30 30m 2027-01-12")
    run(handle_bulk_edit_input(FakeUpdate(user, message=message), user, message.text,
                               {'posts': ids, 'scope': 'Night'}, FakeContext(scheduler=RecordingScheduler())))
    assert sorted(wall(i) for i in ids) == ['01-12 22:30', '01-12 23:00', '01-12 23:30']


def test_reschedule_all_uses_each_channels_rules(user, set_now):
    set_now(2027, 1, 10, 15, 0)
    night_rules(user)
    night = [Database.add_post(user.id, f"/n{i}.jpg", mode=1, channel_id=NIGHT, scheduled_time=kyiv(2027, 2, 1, 23))
             for i in range(2)]
    day = queue(user, 2, DAY)
    ctx = FakeContext(scheduler=RecordingScheduler())
    run(press(user, "reschedule_all", ctx))
    assert [wall(i) for i in night] == ['01-10 22:00', '01-10 23:00']
    assert [wall(i) for i in day] == ['01-10 16:00', '01-10 18:00']
    assert sorted(ctx.scheduler.jobs) == sorted(night + day)


def test_overdue_reschedule_goes_first_in_its_channel(user, set_now):
    set_now(2027, 1, 10, 15, 0)
    night_rules(user)
    upcoming = Database.add_post(user.id, "/up.jpg", mode=1, channel_id=NIGHT, scheduled_time=kyiv(2027, 1, 10, 22))
    # get_overdue_posts reads the real clock, so the overdue post is in the real past
    overdue = Database.add_post(user.id, "/late.jpg", mode=1, channel_id=NIGHT, scheduled_time=kyiv(2026, 1, 1, 1))
    other = Database.add_post(user.id, "/day.jpg", mode=1, channel_id=DAY, scheduled_time=kyiv(2027, 1, 11, 12))
    ctx = FakeContext(scheduler=RecordingScheduler())
    run(press(user, "overdue_reschedule_all", ctx))
    assert wall(overdue) == '01-10 22:00' and wall(upcoming) == '01-10 23:00'
    assert wall(other) == '01-11 12:00'       # another channel is left alone
    assert set(ctx.scheduler.jobs) == {overdue, upcoming}


# --- recurring start suggestion ---------------------------------------------------------------------

def _recurring_session(user, post_id):
    from bot.states import RecurringSetup
    config = {'post_id': post_id, 'mode': RecurringSetup.INDIVIDUAL_WITH_ID, 'interval_hours': 24,
              'end_type': 'never'}
    Database.update_user_session(user.id, BotStates.RECURRING_START_TIME, {'recurring_config': config})
    return config


def test_recurring_start_offers_the_channels_next_free_slot(user, set_now):
    set_now(2027, 1, 10, 15, 0)
    night_rules(user)
    Database.add_post(user.id, "/taken.jpg", mode=1, channel_id=NIGHT, scheduled_time=kyiv(2027, 1, 10, 22))
    post_id = Database.add_post(user.id, "/r.jpg", mode=1, channel_id=NIGHT)
    config = _recurring_session(user, post_id)
    from bot.handlers.recurring import show_recurring_start_time_options
    query = FakeCallbackQuery("x", user)
    run(show_recurring_start_time_options(query, user, config))
    labels = [b.text for row in last_markup(query).inline_keyboard for b in row]
    assert "⏭ Next free slot (Sun 10 Jan 23:00)" in labels
    ctx = FakeContext(scheduler=RecordingScheduler())
    run(press(user, "recurring_start_slot", ctx))
    post = Database.get_post_by_id(post_id)
    assert post['is_recurring'] and wall(post_id) == '01-10 23:00'
    assert ctx.scheduler.jobs[post_id] == kyiv(2027, 1, 10, 23)


def test_recurring_start_without_free_slot_says_so(user, set_now, monkeypatch):
    set_now(2027, 1, 10, 15, 0)
    post_id = Database.add_post(user.id, "/r.jpg", mode=1, channel_id=DAY)
    _recurring_session(user, post_id)
    import bot.handlers.recurring as recurring
    monkeypatch.setattr(recurring, 'next_free_slot', lambda *a, **k: None)
    query = run(press(user, "recurring_start_slot", FakeContext(scheduler=RecordingScheduler())))
    assert "No free posting slot" in query.alert()
    assert not Database.get_post_by_id(post_id)['is_recurring']
