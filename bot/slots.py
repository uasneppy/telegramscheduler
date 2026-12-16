"""Posting slots: the one place that knows when posts may go out.

A SlotRules value describes a posting schedule: a daily window (start and end
as minutes after midnight, Kyiv wall clock; an end at or before the start means
the window runs past midnight into the next day), the interval between posts,
an optional random spread, the weekdays the channel posts on and blackout
dates when nothing is scheduled. The user's default schedule and each
channel's own schedule are both SlotRules.

Every scheduling path asks this module for times:
- next_slots: the daily grid (start, start + interval, ... before the end, then
  the next day's start), first slot at or after `earliest` and strictly after
  `after`. "Schedule all", "Next slot", batches, reschedule all and the
  overdue reschedule use it.
- stepped_slots: a sequence from a typed start time, `interval` apart, moving to
  the next window opening whenever it leaves the window (custom date).
- spread_slots: posts spread evenly over each day's window (bulk edit with an
  automatic interval).

Weekdays and blackout dates apply to the calendar date of each slot: nothing
is scheduled on a blackout date or on a weekday the schedule skips, even inside
a window that opened the evening before.

Arithmetic runs on naive Kyiv wall-clock times; results are localized at the
end so each slot gets its own DST offset (replace()/timedelta on a
pytz-aware datetime keeps a stale offset across DST changes).
"""

import random
import re
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta
from typing import Iterable, Iterator, List, Optional, Sequence, Tuple

from .utils import get_kyiv_timezone

DAY_MINUTES = 24 * 60
ALL_WEEKDAYS = frozenset(range(7))
WEEKDAY_NAMES = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
MAX_JITTER_MINUTES = 120
MAX_BLACKOUT_DAYS = 366       # one blackout range covers at most a year
MAX_BLACKOUTS = 20
# The grid gives up after this many days without finding a slot (it never should:
# validation keeps at least one weekday and blackouts are finite)
_SEARCH_DAYS = 3 * 366


@dataclass(frozen=True)
class SlotRules:
    """A posting schedule. Times are minutes after midnight, Kyiv wall clock."""

    start: int = 10 * 60
    end: int = 20 * 60
    interval: int = 120
    jitter: int = 0
    weekdays: frozenset = field(default=ALL_WEEKDAYS)
    blackouts: Tuple[Tuple[date, date], ...] = ()

    @classmethod
    def from_hours(cls, start_hour: int, end_hour: int, interval_hours: int, **extra) -> "SlotRules":
        return cls(start=start_hour * 60, end=end_hour * 60, interval=interval_hours * 60, **extra)

    def with_window(self, start: int, end: int, interval: int) -> "SlotRules":
        return replace(self, start=start, end=end, interval=interval)

    def with_(self, **changes) -> "SlotRules":
        return replace(self, **changes)

    # --- the window ------------------------------------------------------------------

    @property
    def length(self) -> int:
        """Window length in minutes: 1..1440 (an end equal to the start is a full day)."""
        return (self.end - self.start) % DAY_MINUTES or DAY_MINUTES

    @property
    def crosses_midnight(self) -> bool:
        return self.start + self.length > DAY_MINUTES

    def day_allowed(self, day: date) -> bool:
        """Whether posts may go out on this calendar date."""
        if day.weekday() not in self.weekdays:
            return False
        return not any(first <= day <= last for first, last in self.blackouts)

    def _window_of_day(self, day: date) -> Tuple[datetime, datetime]:
        opens = datetime.combine(day, time()) + timedelta(minutes=self.start)
        return opens, opens + timedelta(minutes=self.length)

    def time_in_window(self, wall: datetime) -> bool:
        """Whether a time of day falls inside the daily window (dates not checked)."""
        minute = wall.hour * 60 + wall.minute
        return (minute - self.start) % DAY_MINUTES < self.length

    def contains(self, when: datetime) -> bool:
        """Whether a post may go out at this moment: inside the window on an allowed date."""
        wall = to_wall_clock(when)
        return self.time_in_window(wall) and self.day_allowed(wall.date())

    def explain_outside(self, when: datetime) -> Optional[str]:
        """Plain reason a time breaks these rules, or None when it is allowed."""
        wall = to_wall_clock(when)
        if not self.time_in_window(wall):
            return f"{wall.strftime('%H:%M')} is outside the posting window {self.describe_window()}"
        if wall.weekday() not in self.weekdays:
            return f"{WEEKDAY_NAMES[wall.weekday()]} is not a posting day ({self.describe_days()})"
        if not self.day_allowed(wall.date()):
            return f"{wall.strftime('%Y-%m-%d')} is a blackout date"
        return None

    def covers_window(self, start: int, end: int) -> bool:
        """Whether the window start..end lies inside this schedule's window."""
        length = (end - start) % DAY_MINUTES or DAY_MINUTES
        offset = (start - self.start) % DAY_MINUTES
        return offset + length <= self.length

    def next_opening(self, wall: datetime) -> Optional[datetime]:
        """The earliest moment at or after `wall` (naive) at which a post may go out."""
        day = wall.date() - timedelta(days=1)
        for _ in range(_SEARCH_DAYS):
            opens, closes = self._window_of_day(day)
            day += timedelta(days=1)
            if closes <= wall:
                continue
            candidate = max(opens, wall)
            while candidate < closes:
                if self.day_allowed(candidate.date()):
                    return candidate
                # The rest of this date is off: try the next midnight inside the window
                candidate = datetime.combine(candidate.date() + timedelta(days=1), time())
        return None

    # --- validation and text ----------------------------------------------------------

    def problem(self) -> Optional[str]:
        """Why these rules can't be used, or None."""
        if not (0 <= self.start < DAY_MINUTES) or not (0 <= self.end <= DAY_MINUTES):
            return "Times must be between 00:00 and 24:00"
        if self.start == self.end % DAY_MINUTES and self.end != DAY_MINUTES:
            return "The window can't start and end at the same time"
        if not (1 <= self.interval <= DAY_MINUTES):
            return "The interval must be between 1 minute and 24 hours"
        if self.interval > self.length:
            return (f"The interval ({format_interval(self.interval)}) is longer than "
                    f"the daily window ({format_interval(self.length)})")
        if not (0 <= self.jitter <= MAX_JITTER_MINUTES):
            return f"The random spread must be between 0 and {MAX_JITTER_MINUTES} minutes"
        if self.jitter and self.jitter >= self.interval:
            return (f"The random spread ({self.jitter} min) must be shorter than the "
                    f"interval ({format_interval(self.interval)})")
        if not self.weekdays:
            return "Pick at least one posting day"
        return None

    def describe_window(self) -> str:
        text = f"{format_clock(self.start)} - {format_clock(self.end)}"
        return text + " (next day)" if self.crosses_midnight else text

    def describe_interval(self) -> str:
        return "every " + format_interval(self.interval, long=True)

    def describe_days(self) -> str:
        return format_weekdays(self.weekdays)

    def describe_blackouts(self) -> str:
        return format_blackouts(self.blackouts)

    def describe(self) -> str:
        """One line: window, interval, spread, days (blackouts are listed separately)."""
        parts = [self.describe_window(), self.describe_interval()]
        if self.jitter:
            parts.append(f"up to {self.jitter} min later at random")
        if self.weekdays != ALL_WEEKDAYS:
            parts.append(self.describe_days())
        return ", ".join(parts)


# --- time helpers -----------------------------------------------------------------------

def to_wall_clock(dt: datetime) -> datetime:
    """dt as a naive Kyiv wall-clock datetime (naive input is taken as Kyiv)."""
    if dt.tzinfo is not None:
        return dt.astimezone(get_kyiv_timezone()).replace(tzinfo=None)
    return dt


def _localize(walls: Iterable[datetime]) -> List[datetime]:
    tz = get_kyiv_timezone()
    return [tz.localize(t) for t in walls]


def _tomorrow() -> datetime:
    from . import utils  # looked up at call time, so tests can freeze the clock
    now = to_wall_clock(utils.get_current_kyiv_time())
    return datetime.combine(now.date() + timedelta(days=1), time())


# --- slot generators --------------------------------------------------------------------

def _grid(rules: SlotRules, first_day: date) -> Iterator[datetime]:
    """Naive grid slots in order: each day's window from its start, interval apart."""
    step = timedelta(minutes=max(1, rules.interval))
    day = first_day
    for _ in range(_SEARCH_DAYS):
        opens, closes = rules._window_of_day(day)
        slot = opens
        while slot < closes:
            if rules.day_allowed(slot.date()):
                yield slot
            slot += step
        day += timedelta(days=1)


def _spread_offset(rules: SlotRules, slot: datetime, rng: random.Random) -> int:
    """A random number of minutes to move a slot later, never past the next slot,
    the window's end or onto a date the rules skip."""
    if rules.jitter <= 0:
        return 0
    limit = min(rules.jitter, rules.interval - 1)
    opens = slot - timedelta(minutes=(slot.hour * 60 + slot.minute - rules.start) % DAY_MINUTES)
    closes = opens + timedelta(minutes=rules.length)
    limit = min(limit, int((closes - slot).total_seconds() // 60) - 1)
    midnight = datetime.combine(slot.date() + timedelta(days=1), time())
    if not rules.day_allowed(midnight.date()):
        limit = min(limit, int((midnight - slot).total_seconds() // 60) - 1)
    if limit <= 0:
        return 0
    return rng.randint(0, limit)


def next_slots(rules: SlotRules, count: int, *, earliest: Optional[datetime] = None,
               after: Optional[datetime] = None, rng: Optional[random.Random] = None) -> List[datetime]:
    """The next `count` grid slots: at or after `earliest`, strictly after `after`.

    With neither given the schedule starts tomorrow. With a random spread each
    slot moves 0..spread minutes later (rng decides; pass a seeded Random for
    repeatable times), staying before the next slot and inside the window.
    Returns Kyiv-aware datetimes, possibly fewer than count if no slot exists.
    """
    if count <= 0:
        return []
    if earliest is None and after is None:
        earliest = _tomorrow()
    lower = to_wall_clock(earliest) if earliest is not None else None
    above = to_wall_clock(after) if after is not None else None
    first = min(t for t in (lower, above) if t is not None)
    rng = rng or random.Random()
    slots = []
    # Start a day early: a window that crosses midnight may still be open
    for slot in _grid(rules, first.date() - timedelta(days=1)):
        if lower is not None and slot < lower:
            continue
        if above is not None and slot <= above:
            continue
        slots.append(slot + timedelta(minutes=_spread_offset(rules, slot, rng)))
        if len(slots) >= count:
            break
    return _localize(slots)


def stepped_slots(rules: SlotRules, start: datetime, interval: int, count: int) -> List[datetime]:
    """`count` times from `start`, `interval` minutes apart in wall-clock time.

    A time outside the rules moves to the next moment the rules allow (normally
    the next window opening) and the sequence continues from there.
    """
    step = timedelta(minutes=max(1, interval))
    current = to_wall_clock(start)
    times = []
    while len(times) < count:
        allowed = current if rules.contains(current) else rules.next_opening(current)
        if allowed is None:
            break
        times.append(allowed)
        current = allowed + step
    return _localize(times)


def spread_slots(rules: SlotRules, count: int, first_day: Optional[datetime] = None,
                 after: Optional[datetime] = None) -> List[datetime]:
    """Posts spread evenly over each day's window, at most one per hour of window.

    Days start at first_day (tomorrow when None). Within a window that has
    already begun at `after`, posts start at the next whole hour after it; the
    last post of a window is still before its end.
    """
    if count <= 0:
        return []
    day = to_wall_clock(first_day).date() if first_day is not None else _tomorrow().date()
    cutoff = to_wall_clock(after) if after is not None else None
    times: List[datetime] = []
    for _ in range(_SEARCH_DAYS):
        if len(times) >= count:
            break
        opens, closes = rules._window_of_day(day)
        day += timedelta(days=1)
        begin = opens
        if cutoff is not None and cutoff >= opens:
            begin = max(opens, cutoff.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1))
        minutes = int((closes - begin).total_seconds() // 60)
        if minutes < 60:
            continue
        posts_today = min(count - len(times), minutes // 60)
        spacing = minutes / posts_today
        for i in range(posts_today):
            slot = begin + timedelta(minutes=int(i * spacing))
            if rules.day_allowed(slot.date()):
                times.append(slot)
    return _localize(times[:count])


# --- formatting -------------------------------------------------------------------------

def format_clock(minutes: int) -> str:
    """Minutes after midnight as H:MM ("9:30", "24:00")."""
    return f"{minutes // 60}:{minutes % 60:02d}"


def format_interval(minutes: int, long: bool = False) -> str:
    """An interval: "2h", "30m", "1h30m"; long=True: "2 hours", "hour", "1 h 30 min"."""
    hours, mins = divmod(minutes, 60)
    if not long:
        if hours and mins:
            return f"{hours}h{mins:02d}m"
        return f"{hours}h" if hours else f"{mins}m"
    if hours and mins:
        return f"{hours} h {mins} min"
    if hours:
        return "hour" if hours == 1 else f"{hours} hours"
    return "minute" if mins == 1 else f"{mins} minutes"


def format_weekdays(weekdays: Iterable[int]) -> str:
    """"every day", "Mon-Fri", "Sat, Sun", "Mon, Wed-Fri"."""
    days = sorted(set(weekdays))
    if len(days) == 7:
        return "every day"
    if not days:
        return "no days"
    runs, run = [], [days[0]]
    for day in days[1:]:
        if day == run[-1] + 1:
            run.append(day)
        else:
            runs.append(run)
            run = [day]
    runs.append(run)
    parts = []
    for run in runs:
        if len(run) >= 3:
            parts.append(f"{WEEKDAY_NAMES[run[0]]}-{WEEKDAY_NAMES[run[-1]]}")
        else:
            parts.extend(WEEKDAY_NAMES[d] for d in run)
    return ", ".join(parts)


def format_blackouts(blackouts: Sequence[Tuple[date, date]]) -> str:
    """"none", or "2027-01-01, 2027-01-05 to 2027-01-07"."""
    if not blackouts:
        return "none"
    return ", ".join(first.isoformat() if first == last else f"{first.isoformat()} to {last.isoformat()}"
                     for first, last in blackouts)


# --- parsing user input -----------------------------------------------------------------

_CLOCK = re.compile(r'^(\d{1,2})(?:[:.](\d{2}))?$')
_INTERVAL = re.compile(r'^(?:(\d+)\s*h)?\s*(?:(\d+)\s*m(?:in)?)?$')

WINDOW_USAGE = ("Send the window start, end and interval, for example:\n"
                "10 20 2 - 10:00 to 20:00, every 2 hours\n"
                "9:30 21:15 1h30 - every 1 h 30 min\n"
                "22:00 2:00 45m - overnight, every 45 minutes")


def parse_clock(token: str, allow_24: bool = False) -> Optional[int]:
    """"9", "09", "9:30", "21.15" -> minutes after midnight; "24" only with allow_24."""
    match = _CLOCK.match(token.strip())
    if not match:
        return None
    hours, mins = int(match.group(1)), int(match.group(2) or 0)
    if mins > 59:
        return None
    total = hours * 60 + mins
    if total < DAY_MINUTES or (allow_24 and total == DAY_MINUTES):
        return total
    return None


def parse_interval(token: str) -> Optional[int]:
    """"2" (hours), "2h", "90m", "1h30", "1h30m", "1:30" -> minutes."""
    token = token.strip().lower()
    if token.isdigit():
        return int(token) * 60
    if re.fullmatch(r'\d+:\d{2}', token):
        hours, mins = token.split(':')
        return int(hours) * 60 + int(mins) if int(mins) < 60 else None
    match = re.fullmatch(r'(\d+)h(\d+)m?', token)
    if match:
        mins = int(match.group(2))
        return int(match.group(1)) * 60 + mins if mins < 60 else None
    match = _INTERVAL.fullmatch(token)
    if match and (match.group(1) or match.group(2)):
        return int(match.group(1) or 0) * 60 + int(match.group(2) or 0)
    return None


def parse_window(start_token: str, end_token: str) -> Tuple[Optional[int], Optional[int], str]:
    """(start, end, error) for two typed times."""
    start = parse_clock(start_token)
    if start is None:
        return None, None, f"{start_token} isn't a time. Use hours like 10 or 9:30"
    end = parse_clock(end_token, allow_24=True)
    if end is None:
        return None, None, f"{end_token} isn't a time. Use hours like 20 or 21:15"
    if end == start:
        return None, None, "The window can't start and end at the same time"
    return start, end, ""


def parse_window_input(text: str, base: Optional[SlotRules] = None) -> Tuple[bool, Optional[SlotRules], str]:
    """Parse "start end interval" typed by the user into rules.

    Times are hours ("10") or hours and minutes ("9:30"); an end before the
    start runs past midnight. The interval is hours ("2") or "90m", "1h30".
    Other fields (spread, days, blackouts) come from `base`. Returns
    (ok, rules, error message); messages are plain text (escape them for HTML).
    """
    parts = text.strip().split()
    if len(parts) != 3:
        return False, None, WINDOW_USAGE
    start, end, error = parse_window(parts[0], parts[1])
    if error:
        return False, None, error
    interval = parse_interval(parts[2])
    if interval is None or interval <= 0:
        return False, None, f"{parts[2]} isn't an interval. Use hours like 2, or 90m, or 1h30"
    rules = (base or SlotRules()).with_window(start, end, interval)
    if rules.jitter >= rules.interval:
        rules = rules.with_(jitter=0)
    problem = rules.problem()
    if problem:
        return False, None, problem
    return True, rules, "Valid"


def parse_blackouts(text: str, today: date, max_days_ahead: int) -> Tuple[bool, list, str]:
    """Parse blackout dates: "2027-01-01", "2027-01-05 2027-01-07" or "2027-01-05..2027-01-07",
    several separated by commas. Returns (ok, [(first, last), ...], error)."""
    ranges = []
    for chunk in [c.strip() for c in text.replace(';', ',').replace('\n', ',').split(',') if c.strip()]:
        tokens = [t for t in re.split(r'\s+to\s+|\s+-\s+|\.\.|\s+', chunk) if t]
        if len(tokens) not in (1, 2):
            return False, [], f"Can't read \"{chunk}\". Use YYYY-MM-DD or YYYY-MM-DD YYYY-MM-DD"
        days = []
        for token in tokens:
            try:
                days.append(datetime.strptime(token, '%Y-%m-%d').date())
            except ValueError:
                return False, [], f"{token} is not a date. Use YYYY-MM-DD"
        first, last = days[0], days[-1]
        if last < first:
            return False, [], f"{last.isoformat()} is before {first.isoformat()}"
        if last < today:
            return False, [], f"{last.isoformat()} is in the past"
        if (first - today).days > max_days_ahead:
            return False, [], f"{first.isoformat()} is too far ahead (within {max_days_ahead // 365} years)"
        if (last - first).days >= MAX_BLACKOUT_DAYS:
            return False, [], f"A blackout can be at most {MAX_BLACKOUT_DAYS} days long"
        ranges.append((first, last))
    if not ranges:
        return False, [], "Send at least one date"
    return True, ranges, ""


def merge_blackouts(ranges: Iterable[Tuple[date, date]], today: Optional[date] = None) -> List[Tuple[date, date]]:
    """Sorted ranges with overlapping or touching ones joined; ranges over before today dropped."""
    merged: List[List[date]] = []
    for first, last in sorted(ranges):
        if today is not None and last < today:
            continue
        if merged and first <= merged[-1][1] + timedelta(days=1):
            merged[-1][1] = max(merged[-1][1], last)
        else:
            merged.append([first, last])
    return [(first, last) for first, last in merged]
