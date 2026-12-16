"""The shared slot function (bot/slots.py): grid, overnight and minute windows, random
spread, weekdays and blackout dates, stepping (custom date) and even spreading (bulk edit).

The first tests compare the shared function with the slot rules the bot used before
(copied here as an oracle) for every whole-hour setting, so existing settings keep
their exact times.
"""

import random
from datetime import date, datetime, timedelta

import pytest
import pytz

from bot.slots import (
    SlotRules, format_blackouts, format_interval, format_weekdays, merge_blackouts, next_slots,
    parse_blackouts, parse_clock, parse_interval, parse_window_input, spread_slots, stepped_slots,
)

KYIV = pytz.timezone('Europe/Kiev')


def kyiv(*args):
    return KYIV.localize(datetime(*args))


def walls(times):
    return [t.astimezone(KYIV).strftime('%m-%d %H:%M') for t in times]


# --- the old rules, as an oracle -----------------------------------------------------------

def old_grid(start_hour, end_hour, interval_hours, first_day):
    day = first_day.replace(hour=0, minute=0, second=0, microsecond=0)
    while True:
        hour = start_hour
        while hour < end_hour:
            yield day.replace(hour=hour)
            hour += max(1, interval_hours)
        day += timedelta(days=1)


def old_next_slot_times(start_hour, end_hour, interval_hours, n, threshold, not_before=None):
    start = threshold.replace(microsecond=0) + timedelta(seconds=1)
    if not_before is not None:
        start = max(start, not_before)
    out = []
    for slot in old_grid(start_hour, end_hour, interval_hours, start):
        if slot >= start:
            out.append(KYIV.localize(slot))
            if len(out) == n:
                return out


def old_custom_date(start, interval_hours, n, start_hour, end_hour):
    current, out = start, []
    while len(out) < n:
        if not (start_hour <= current.hour < end_hour):
            next_day = current if current.hour < start_hour else current + timedelta(days=1)
            current = next_day.replace(hour=start_hour, minute=0, second=0, microsecond=0)
            continue
        out.append(KYIV.localize(current))
        current += timedelta(hours=interval_hours)
    return out


SETTINGS = [(s, e, i) for s in (0, 6, 9, 10, 13) for e in (14, 17, 20, 23, 24) for i in (1, 2, 3, 4, 7)
            if s < e and i <= e - s]


@pytest.mark.parametrize("start_hour,end_hour,interval_hours", SETTINGS)
def test_grid_matches_the_old_rules_for_whole_hour_settings(start_hour, end_hour, interval_hours):
    rules = SlotRules.from_hours(start_hour, end_hour, interval_hours)
    for threshold in (datetime(2027, 1, 10, 15, 7), datetime(2027, 1, 10, 0, 0), datetime(2027, 3, 27, 23, 59),
                      datetime(2027, 10, 30, 12, 0, 0, 500)):
        expected = old_next_slot_times(start_hour, end_hour, interval_hours, 25, threshold)
        assert next_slots(rules, 25, after=KYIV.localize(threshold)) == expected
    tomorrow = datetime(2027, 1, 11)
    assert (next_slots(rules, 9, earliest=tomorrow, after=kyiv(2027, 1, 10, 15))
            == old_next_slot_times(start_hour, end_hour, interval_hours, 9, datetime(2027, 1, 10, 15), tomorrow))


@pytest.mark.parametrize("start_hour,end_hour", [(10, 20), (9, 17), (0, 24), (13, 14)])
@pytest.mark.parametrize("interval_hours", [1, 2, 5, 24, 30])
def test_stepping_matches_the_old_custom_date_rule(start_hour, end_hour, interval_hours):
    rules = SlotRules.from_hours(start_hour, end_hour, 1)
    for start in (datetime(2027, 1, 12, 16, 0), datetime(2027, 1, 12, start_hour, 30), datetime(2027, 3, 27, 10, 0)):
        assert (stepped_slots(rules, KYIV.localize(start), interval_hours * 60, 12)
                == old_custom_date(start, interval_hours, 12, start_hour, end_hour))


def test_default_start_is_tomorrow(monkeypatch):
    import bot.utils
    monkeypatch.setattr(bot.utils, 'get_current_kyiv_time', lambda: kyiv(2027, 1, 10, 15, 7))
    assert walls(next_slots(SlotRules.from_hours(10, 20, 2), 2)) == ['01-11 10:00', '01-11 12:00']


def test_dst_keeps_wall_clock_and_offsets():
    times = next_slots(SlotRules.from_hours(10, 20, 4), 6, earliest=datetime(2027, 3, 27))
    assert [t.isoformat() for t in times[:3]] == [
        '2027-03-27T10:00:00+02:00', '2027-03-27T14:00:00+02:00', '2027-03-27T18:00:00+02:00']
    assert times[3].isoformat() == '2027-03-28T10:00:00+03:00'


# --- minutes and windows across midnight --------------------------------------------------------

def test_minute_window_and_interval():
    rules = SlotRules(start=9 * 60 + 30, end=21 * 60 + 15, interval=90)
    times = next_slots(rules, 10, earliest=datetime(2027, 1, 11))
    assert walls(times) == ['01-11 09:30', '01-11 11:00', '01-11 12:30', '01-11 14:00', '01-11 15:30',
                            '01-11 17:00', '01-11 18:30', '01-11 20:00', '01-12 09:30', '01-12 11:00']


def test_overnight_window_runs_past_midnight():
    rules = SlotRules(start=22 * 60, end=2 * 60, interval=60)
    assert rules.crosses_midnight and rules.length == 240
    times = next_slots(rules, 6, after=kyiv(2027, 1, 10, 15, 0))
    assert walls(times) == ['01-10 22:00', '01-10 23:00', '01-11 00:00', '01-11 01:00', '01-11 22:00', '01-11 23:00']


def test_overnight_window_continues_from_after_midnight():
    rules = SlotRules(start=22 * 60, end=2 * 60, interval=30)
    # 00:40 belongs to the window that opened the evening before
    times = next_slots(rules, 3, after=kyiv(2027, 1, 11, 0, 40))
    assert walls(times) == ['01-11 01:00', '01-11 01:30', '01-11 22:00']


def test_overnight_window_with_tomorrow_start_includes_the_small_hours():
    rules = SlotRules(start=23 * 60, end=1 * 60, interval=60)
    times = next_slots(rules, 3, earliest=datetime(2027, 1, 11), after=kyiv(2027, 1, 10, 12))
    assert walls(times) == ['01-11 00:00', '01-11 23:00', '01-12 00:00']


def test_full_day_window():
    rules = SlotRules(start=0, end=24 * 60, interval=6 * 60)
    assert rules.length == 1440 and not rules.crosses_midnight
    assert walls(next_slots(rules, 5, earliest=datetime(2027, 1, 11))) == [
        '01-11 00:00', '01-11 06:00', '01-11 12:00', '01-11 18:00', '01-12 00:00']


def test_contains_and_covers():
    night = SlotRules(start=22 * 60, end=2 * 60, interval=60)
    assert night.contains(datetime(2027, 1, 11, 23, 30)) and night.contains(datetime(2027, 1, 11, 1, 59))
    assert not night.contains(datetime(2027, 1, 11, 2, 0)) and not night.contains(datetime(2027, 1, 11, 21, 59))
    assert night.covers_window(23 * 60, 1 * 60)
    assert not night.covers_window(21 * 60, 1 * 60)
    assert not night.covers_window(23 * 60, 3 * 60)
    day = SlotRules.from_hours(10, 20, 2)
    assert day.covers_window(600, 1200) and day.covers_window(660, 1140)
    assert not day.covers_window(540, 1200) and not day.covers_window(600, 1260)


def test_stepping_in_an_overnight_window():
    rules = SlotRules(start=22 * 60, end=2 * 60, interval=60)
    times = stepped_slots(rules, kyiv(2027, 1, 10, 23, 15), 90, 4)
    assert walls(times) == ['01-10 23:15', '01-11 00:45', '01-11 22:00', '01-11 23:30']


# --- random spread -------------------------------------------------------------------------

def test_spread_is_repeatable_with_a_seed_and_stays_in_bounds():
    rules = SlotRules.from_hours(10, 20, 2).with_(jitter=30)
    first = next_slots(rules, 40, earliest=datetime(2027, 1, 11), rng=random.Random(7))
    again = next_slots(rules, 40, earliest=datetime(2027, 1, 11), rng=random.Random(7))
    base = next_slots(rules.with_(jitter=0), 40, earliest=datetime(2027, 1, 11))
    assert first == again
    assert first != base                                 # some posts moved
    for moved, slot in zip(first, base):
        assert slot <= moved <= slot + timedelta(minutes=30)
    assert first == sorted(first) and len(set(first)) == 40


def test_spread_never_passes_the_next_slot_or_the_window_end():
    class Max(random.Random):
        def randint(self, a, b):
            return b
    rules = SlotRules(start=10 * 60, end=11 * 60, interval=20, jitter=19)
    times = next_slots(rules, 6, earliest=datetime(2027, 1, 11), rng=Max())
    assert walls(times) == ['01-11 10:19', '01-11 10:39', '01-11 10:59', '01-12 10:19', '01-12 10:39', '01-12 10:59']
    # The last slot of a window may not move past the window's end
    tight = SlotRules(start=10 * 60, end=10 * 60 + 50, interval=40, jitter=30)
    assert walls(next_slots(tight, 2, earliest=datetime(2027, 1, 11), rng=Max())) == ['01-11 10:30', '01-11 10:49']


def test_spread_stays_after_the_after_time():
    rules = SlotRules.from_hours(10, 20, 2).with_(jitter=15)
    for seed in range(20):
        times = next_slots(rules, 3, after=kyiv(2027, 1, 10, 12, 0), rng=random.Random(seed))
        assert times[0] > kyiv(2027, 1, 10, 12, 0)


def test_spread_does_not_move_onto_a_blackout_date():
    class Max(random.Random):
        def randint(self, a, b):
            return b
    rules = SlotRules(start=23 * 60 + 50, end=1 * 60, interval=40, jitter=30,
                      blackouts=((date(2027, 1, 12), date(2027, 1, 12)),))
    times = next_slots(rules, 1, earliest=datetime(2027, 1, 11, 23, 0), rng=Max())
    assert walls(times) == ['01-11 23:59']


# --- weekdays and blackout dates --------------------------------------------------------------

def test_weekdays_skip_days():
    # 2027-01-11 is a Monday
    rules = SlotRules.from_hours(10, 14, 2).with_(weekdays=frozenset({0, 2, 4}))
    times = next_slots(rules, 6, earliest=datetime(2027, 1, 11))
    assert walls(times) == ['01-11 10:00', '01-11 12:00', '01-13 10:00', '01-13 12:00', '01-15 10:00', '01-15 12:00']


def test_blackouts_skip_dates_and_ranges():
    rules = SlotRules.from_hours(10, 12, 1).with_(
        blackouts=((date(2027, 1, 12), date(2027, 1, 12)), (date(2027, 1, 14), date(2027, 1, 16))))
    times = next_slots(rules, 6, earliest=datetime(2027, 1, 11))
    assert walls(times) == ['01-11 10:00', '01-11 11:00', '01-13 10:00', '01-13 11:00', '01-17 10:00', '01-17 11:00']


def test_rules_apply_to_the_slots_own_date_in_an_overnight_window():
    # Friday 22:00-02:00 window; Saturday is off, so the after-midnight slots are dropped
    rules = SlotRules(start=22 * 60, end=2 * 60, interval=60, weekdays=frozenset({0, 1, 2, 3, 4}))
    times = next_slots(rules, 4, after=kyiv(2027, 1, 15, 12, 0))     # Friday
    assert walls(times) == ['01-15 22:00', '01-15 23:00', '01-18 00:00', '01-18 01:00']


def test_stepping_skips_blackouts():
    rules = SlotRules.from_hours(10, 20, 2).with_(blackouts=((date(2027, 1, 13), date(2027, 1, 13)),))
    times = stepped_slots(rules, kyiv(2027, 1, 12, 16, 0), 4 * 60, 4)
    assert walls(times) == ['01-12 16:00', '01-14 10:00', '01-14 14:00', '01-14 18:00']


def test_explain_outside():
    rules = SlotRules.from_hours(10, 20, 2).with_(weekdays=frozenset({0, 1, 2, 3, 4}),
                                                  blackouts=((date(2027, 1, 13), date(2027, 1, 13)),))
    assert rules.explain_outside(kyiv(2027, 1, 12, 12)) is None
    assert "outside the posting window" in rules.explain_outside(kyiv(2027, 1, 12, 21))
    assert "Sat is not a posting day" in rules.explain_outside(kyiv(2027, 1, 16, 12))
    assert "blackout" in rules.explain_outside(kyiv(2027, 1, 13, 12))


def test_spread_slots_keeps_the_old_auto_distribution():
    rules = SlotRules.from_hours(9, 18, 1)
    times = spread_slots(rules, 7, first_day=datetime(2027, 1, 11))
    assert len(times) == 7 and all(9 <= t.hour < 18 for t in times)
    today = spread_slots(SlotRules.from_hours(10, 20, 1), 4, first_day=datetime(2027, 1, 10),
                         after=kyiv(2027, 1, 10, 15, 0))
    assert walls(today) == ['01-10 16:00', '01-10 17:00', '01-10 18:00', '01-10 19:00']


def test_spread_slots_in_an_overnight_window_with_a_blackout():
    rules = SlotRules(start=22 * 60, end=2 * 60, interval=60, blackouts=((date(2027, 1, 12), date(2027, 1, 12)),))
    times = spread_slots(rules, 6, first_day=datetime(2027, 1, 11))
    # The small hours of the 12th are dropped; the last window spreads its two posts over 4 hours
    assert walls(times) == ['01-11 22:00', '01-11 23:00', '01-13 00:00', '01-13 01:00', '01-13 22:00', '01-14 00:00']


# --- validation, parsing and text ---------------------------------------------------------------

@pytest.mark.parametrize("rules,problem", [
    (SlotRules(start=600, end=600, interval=60), "same time"),
    (SlotRules(start=600, end=660, interval=90), "longer than the daily window"),
    (SlotRules(start=600, end=1200, interval=0), "interval must be"),
    (SlotRules(start=600, end=1200, interval=60, jitter=60), "shorter than the interval"),
    (SlotRules(start=600, end=1200, interval=120, jitter=500), "random spread must be"),
    (SlotRules(start=600, end=1200, interval=60, weekdays=frozenset()), "at least one"),
])
def test_problems(rules, problem):
    assert problem in rules.problem()


def test_valid_rules_have_no_problem():
    assert SlotRules().problem() is None
    assert SlotRules(start=22 * 60, end=2 * 60, interval=45, jitter=10).problem() is None
    assert SlotRules(start=0, end=1440, interval=1440).problem() is None


@pytest.mark.parametrize("text,expected", [
    ("10 20 2", (600, 1200, 120)),
    ("9:30 21:15 1h30", (570, 1275, 90)),
    ("22:00 2:00 45m", (1320, 120, 45)),
    ("22 2 1", (1320, 120, 60)),
    ("0 24 1", (0, 1440, 60)),
    ("8.15 9.45 1:30", (495, 585, 90)),
])
def test_parse_window_input(text, expected):
    ok, rules, message = parse_window_input(text)
    assert ok, message
    assert (rules.start, rules.end, rules.interval) == expected


@pytest.mark.parametrize("text,fragment", [
    ("10 20", "Send the window start"),
    ("25 20 2", "isn't a time"),
    ("10 24:30 2", "isn't a time"),
    ("10 10 2", "same time"),
    ("10 11 2", "longer than the daily window"),
    ("10 20 x", "isn't an interval"),
    ("9:61 20 2", "isn't a time"),
])
def test_parse_window_input_errors(text, fragment):
    ok, rules, message = parse_window_input(text)
    assert not ok and rules is None and fragment in message


def test_parse_window_input_keeps_base_fields_and_drops_a_too_big_spread():
    base = SlotRules(weekdays=frozenset({5, 6}), jitter=40)
    ok, rules, _ = parse_window_input("10 20 2", base=base)
    assert ok and rules.weekdays == frozenset({5, 6}) and rules.jitter == 40
    ok, rules, _ = parse_window_input("10 20 30m", base=base)
    assert ok and rules.jitter == 0


def test_parse_helpers():
    assert parse_clock("9") == 540 and parse_clock("09:05") == 545 and parse_clock("24") is None
    assert parse_clock("24", allow_24=True) == 1440 and parse_clock("7:60") is None
    assert [parse_interval(t) for t in ("2", "2h", "90m", "1h30", "1h30m", "1:30", "45min", "1h60", "x")] == [
        120, 120, 90, 90, 90, 90, 45, None, None]


def test_parse_blackouts():
    today = date(2027, 1, 10)
    ok, ranges, _ = parse_blackouts("2027-01-12, 2027-01-14 2027-01-16; 2027-02-01..2027-02-03", today, 730)
    assert ok and ranges == [(date(2027, 1, 12), date(2027, 1, 12)), (date(2027, 1, 14), date(2027, 1, 16)),
                             (date(2027, 2, 1), date(2027, 2, 3))]
    ok, ranges, _ = parse_blackouts("2027-01-12 to 2027-01-13", today, 730)
    assert ok and ranges == [(date(2027, 1, 12), date(2027, 1, 13))]
    for bad, fragment in [("2027-01-16 2027-01-14", "is before"), ("2027-01-05", "in the past"),
                          ("2027-02-30", "not a date"), ("2031-01-01", "too far ahead"),
                          ("2027-01-12 2028-02-12", "at most"), ("", "at least one")]:
        ok, _ranges, message = parse_blackouts(bad, today, 730)
        assert not ok and fragment in message, bad


def test_merge_blackouts():
    merged = merge_blackouts([(date(2027, 1, 14), date(2027, 1, 16)), (date(2027, 1, 12), date(2027, 1, 13)),
                              (date(2027, 1, 1), date(2027, 1, 2)), (date(2027, 1, 20), date(2027, 1, 20))],
                             today=date(2027, 1, 10))
    assert merged == [(date(2027, 1, 12), date(2027, 1, 16)), (date(2027, 1, 20), date(2027, 1, 20))]


def test_text():
    assert format_weekdays(range(7)) == "every day"
    assert format_weekdays({0, 1, 2, 3, 4}) == "Mon-Fri"
    assert format_weekdays({5, 6}) == "Sat, Sun"
    assert format_weekdays({0, 2, 3, 4}) == "Mon, Wed-Fri"
    assert format_interval(90) == "1h30m" and format_interval(120) == "2h" and format_interval(45) == "45m"
    assert format_interval(60, long=True) == "hour" and format_interval(90, long=True) == "1 h 30 min"
    assert format_blackouts(((date(2027, 1, 1), date(2027, 1, 1)), (date(2027, 1, 5), date(2027, 1, 7)))) == \
        "2027-01-01, 2027-01-05 to 2027-01-07"
    rules = SlotRules(start=22 * 60, end=2 * 60, interval=90, jitter=10, weekdays=frozenset({5, 6}))
    assert rules.describe() == "22:00 - 2:00 (next day), every 1 h 30 min, up to 10 min later at random, Sat, Sun"
    assert SlotRules.from_hours(9, 17, 4).describe() == "9:00 - 17:00, every 4 hours"
