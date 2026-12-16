"""The user's default schedule: the tap picker with overnight windows and minute
intervals, the random spread buttons, typed minute windows, and a single post's
new time checked against its channel's rules."""

import sys
from datetime import datetime

import pytest
import pytz

from handler_helpers import FakeContext, FakeUser, RecordingScheduler, press, run, send_text
from bot.database import Database
from bot.slots import SlotRules
from bot.states import BotStates

KYIV = pytz.timezone('Europe/Kiev')
CH = "-1001"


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
    Database.update_scheduling_config(u.id, 10, 20, 2)
    return u


def labels(query):
    for kind, _payload, kwargs in reversed(query.log):
        if kind == 'edit':
            return {b.text: b.callback_data for row in kwargs['reply_markup'].inline_keyboard for b in row}


def test_picker_offers_overnight_end_hours_and_minute_intervals(user):
    query = run(press(user, "cfg_s_22"))
    buttons = labels(query)
    assert buttons["02 +1"] == "cfg_e_2" and buttons["24"] == "cfg_e_24"
    query = run(press(user, "cfg_e_2"))
    assert "22:00 - 2:00 (next day)" in query.last_text()
    buttons = labels(query)
    assert buttons["every 30m"] == "cfg_m_30" and buttons["every 4h"] == "cfg_i_4"
    assert "every 6h" not in buttons
    query = run(press(user, "cfg_m_30"))
    rules = Database.get_slot_rules(user.id)
    assert (rules.start, rules.end, rules.interval) == (1320, 120, 30)
    assert "Schedule saved" in query.last_text()
    assert Database.get_user_session(user.id)[0] == BotStates.IDLE


def test_picker_with_whole_hours_still_writes_the_hour_columns(user):
    run(press(user, "cfg_s_9"))
    run(press(user, "cfg_e_17"))
    run(press(user, "cfg_i_4"))
    assert Database.get_scheduling_config(user.id) == (9, 17, 4)
    assert Database.get_slot_rules(user.id) == SlotRules.from_hours(9, 17, 4)


def test_picker_interval_needs_the_hours_first(user):
    query = run(press(user, "cfg_m_30"))
    assert "pick the hours first" in query.alert()


def test_spread_buttons(user, set_now):
    set_now(2027, 1, 10, 9, 0)
    Database.add_post(user.id, "/q.jpg", mode=1, channel_id=CH)
    query = run(press(user, "cfg_saved"))
    assert labels(query)["🎲 Random spread: off"] == "cfg_spread"
    query = run(press(user, "cfg_spread"))
    assert labels(query)["15 min"] == "cfg_j_15"
    query = run(press(user, "cfg_j_15"))
    assert Database.get_slot_rules(user.id).jitter == 15
    assert "up to 15 min later" in query.last_text()
    # The spread must stay shorter than the interval
    Database.set_default_slot_rules(user.id, 600, 1200, 10)
    query = run(press(user, "cfg_j_30"))
    assert "shorter than the interval" in query.alert()
    query = run(press(user, "cfg_j_7"))
    assert "pick a value" in query.alert()


def test_picker_drops_a_spread_that_no_longer_fits(user):
    Database.set_default_jitter(user.id, 30)
    run(press(user, "cfg_s_10"))
    run(press(user, "cfg_e_20"))
    run(press(user, "cfg_m_30"))
    assert Database.get_slot_rules(user.id).jitter == 0


def test_typed_minute_window_schedules_on_minutes(user, set_now):
    set_now(2027, 1, 10, 9, 0)
    ids = [Database.add_post(user.id, f"/q{i}.jpg", mode=1, channel_id=CH) for i in range(3)]
    Database.update_user_session(user.id, BotStates.WAITING_SCHEDULE_INPUT)
    message = run(send_text(user, "9:30 21:15 1h30"))
    assert "9:30 - 21:15" in message.texts()[-1] and "Every 1 h 30 min" in message.texts()[-1]
    run(press(user, "schedule_current", FakeContext(scheduler=RecordingScheduler())))
    times = [Database.get_post_by_id(i)['scheduled_time'] for i in ids]
    walls = [datetime.fromisoformat(str(t)).astimezone(KYIV).strftime('%H:%M') for t in times]
    assert walls == ['09:30', '11:00', '12:30']


def test_typed_window_error_is_plain_text(user):
    Database.update_user_session(user.id, BotStates.WAITING_SCHEDULE_INPUT)
    message = run(send_text(user, "10 10 2"))
    assert "same time" in message.texts()[-1]
    assert Database.get_user_session(user.id)[0] == BotStates.WAITING_SCHEDULE_INPUT


def test_single_post_time_is_checked_against_its_channels_rules(user, set_now):
    set_now(2027, 1, 10, 9, 0)
    Database.set_channel_schedule(user.id, CH, window=(22 * 60, 2 * 60, 60), weekdays={0, 1, 2, 3, 4})
    post_id = Database.add_post(user.id, "/p.jpg", mode=1, channel_id=CH, scheduled_time=kyiv(2027, 1, 12, 23))
    Database.update_user_session(user.id, BotStates.WAITING_DATE_INPUT, {'editing_post_id': post_id})
    ctx = FakeContext(scheduler=RecordingScheduler())
    message = run(send_text(user, "2027-01-13 12:00", ctx))
    assert "22:00 - 2:00" in message.texts()[-1]
    message = run(send_text(user, "2027-01-16 23:00", ctx))     # a Saturday
    assert "Sat is not a posting day" in message.texts()[-1]
    run(send_text(user, "2027-01-14 00:30", ctx))               # the small hours of Wednesday's window
    when = datetime.fromisoformat(str(Database.get_post_by_id(post_id)['scheduled_time']))
    assert when == kyiv(2027, 1, 14, 0, 30)
