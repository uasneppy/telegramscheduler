// Date arithmetic for the calendar views, on Kyiv day keys ("2026-11-02") and Kyiv
// wall-clock times ("2026-11-02T10:00"). Pure functions: no page, no state, no clock
// of its own, so the browser's time zone never enters. Days are counted in UTC, where
// every day has 24 hours.

const MONTHS = ['January', 'February', 'March', 'April', 'May', 'June', 'July', 'August', 'September',
  'October', 'November', 'December'];
const DAY_KEY = /^(\d{4})-(\d{2})-(\d{2})$/;
export const VIEWS = ['list', 'week', 'month'];

function pad(number, width = 2) {
  return String(number).padStart(width, '0');
}

function toDate(key) {
  const [year, month, day] = key.split('-').map(Number);
  return new Date(Date.UTC(year, month - 1, day));
}

function toKey(date) {
  return `${pad(date.getUTCFullYear(), 4)}-${pad(date.getUTCMonth() + 1)}-${pad(date.getUTCDate())}`;
}

// Whether `key` is a real calendar day written as YYYY-MM-DD.
export function isDayKey(key) {
  if (typeof key !== 'string' || !DAY_KEY.test(key)) return false;
  return toKey(toDate(key)) === key;
}

export function addDays(key, days) {
  const date = toDate(key);
  date.setUTCDate(date.getUTCDate() + days);
  return toKey(date);
}

// 0 for Monday … 6 for Sunday.
export function weekdayIndex(key) {
  return (toDate(key).getUTCDay() + 6) % 7;
}

// The Monday of the week `key` is in.
export function weekStart(key) {
  return addDays(key, -weekdayIndex(key));
}

export function monthStart(key) {
  return `${key.slice(0, 7)}-01`;
}

function monthEnd(key) {
  const date = toDate(monthStart(key));
  date.setUTCMonth(date.getUTCMonth() + 1, 0); // day 0 of the next month: this month's last day
  return toKey(date);
}

// The days a view shows for the day `anchor`: a week is Monday to Sunday; a month is
// the whole weeks (Monday to Sunday) that hold its first and its last day, 4 to 6 rows.
// Returns {from, to, days}: the first and last day keys and every key in between.
export function calendarRange(view, anchor) {
  const from = view === 'month' ? weekStart(monthStart(anchor)) : weekStart(anchor);
  const to = view === 'month' ? addDays(weekStart(monthEnd(anchor)), 6) : addDays(from, 6);
  const days = [];
  for (let key = from; key <= to; key = addDays(key, 1)) days.push(key);
  return { from, to, days };
}

// The anchor one week or one month before (step -1) or after (step 1); a month step
// lands on the first of that month, so 31 January never skips February.
export function stepAnchor(view, anchor, step) {
  if (view !== 'month') return addDays(anchor, 7 * step);
  const date = toDate(monthStart(anchor));
  date.setUTCMonth(date.getUTCMonth() + step);
  return toKey(date);
}

function shortDay(key) {
  return `${Number(key.slice(8, 10))} ${MONTHS[Number(key.slice(5, 7)) - 1].slice(0, 3)}`;
}

// "December 2026" for a month; "14 – 20 Dec 2026" or "28 Dec 2026 – 3 Jan 2027" for a week.
export function rangeTitle(view, anchor) {
  if (view === 'month') return `${MONTHS[Number(anchor.slice(5, 7)) - 1]} ${anchor.slice(0, 4)}`;
  const { from, to } = calendarRange('week', anchor);
  if (from.slice(0, 4) !== to.slice(0, 4)) return `${shortDay(from)} ${from.slice(0, 4)} – ${shortDay(to)} ${to.slice(0, 4)}`;
  if (from.slice(5, 7) !== to.slice(5, 7)) return `${shortDay(from)} – ${shortDay(to)} ${to.slice(0, 4)}`;
  return `${Number(from.slice(8, 10))} – ${shortDay(to)} ${to.slice(0, 4)}`;
}

// Calendar items by day key ("2026-11-02" -> [items]), in the order given. Items
// without a usable time are left out.
export function groupByDay(items) {
  const days = new Map();
  for (const item of items) {
    const iso = item.scheduled_time;
    if (typeof iso !== 'string' || !/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}/.test(iso)) continue;
    const key = iso.slice(0, 10);
    if (!days.has(key)) days.set(key, []);
    days.get(key).push(item);
  }
  return days;
}

// The new wall-clock time ("YYYY-MM-DDTHH:MM") of a post dropped on `day`: the post's
// own time of day is kept; a week view's hour row also sets the hour (minutes kept).
// null for a post without a usable time.
export function dropTime(iso, day, hour = null) {
  if (typeof iso !== 'string' || !/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}/.test(iso) || !isDayKey(day)) return null;
  const hours = hour === null ? iso.slice(11, 13) : pad(hour);
  return `${day}T${hours}:${iso.slice(14, 16)}`;
}

// Whether a wall-clock time ("YYYY-MM-DDTHH:MM") is not after `nowIso`'s, both Kyiv
// time. Same-width strings compare in time order.
export function notInFuture(value, nowIso) {
  return typeof nowIso === 'string' && value <= nowIso.slice(0, 16);
}

// Whether a whole day (or one hour of it) is over by `nowIso`'s Kyiv clock, so nothing
// can be dropped there.
export function slotIsPast(day, hour, nowIso) {
  if (typeof nowIso !== 'string') return false;
  const last = hour === null ? `${day}T23:59` : `${day}T${pad(hour)}:59`;
  return last <= nowIso.slice(0, 16);
}
