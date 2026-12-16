// The week and month views: the Scheduled tab's posts on a calendar, rescheduled by drag and drop.
//
// A post dropped on another day keeps its time of day; dropped on an hour row of the
// week view it takes that hour and keeps its minutes. A drop sends the same PATCH as
// the edit panel's time field, so the server's rules hold (owner only, at least a
// minute ahead, never a post being sent; a recurring post moves this run only). The
// keyboard way is the edit panel: every post is a button that opens it, with its time
// field. The date arithmetic lives in calendar_dates.js; this module draws and listens.
import { ApiError, getJson, sendJson } from './api.js';
import {
  VIEWS, calendarRange, dropTime, groupByDay, isDayKey, notInFuture, rangeTitle, slotIsPast, stepAnchor,
} from './calendar_dates.js';
import {
  MEDIA_TYPES, ROW_THUMB_W, THUMB_TYPES, channelTone, hooks, icon, loadMe, make, reportFailure, reportSuccess,
  showToast, thumbUrl, writeHash,
} from './list.js';
import { openPanel } from './panel.js';
import { state, el } from './state.js';
import { dayKey, dayLabel, hasIsoDate, hhmm, relativeDay } from './time.js';

const MONTH_CHIPS = 4; // posts listed in a month cell before "+N more"
const WEEKDAY_NAMES = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'];
const HOURS = Array.from({ length: 24 }, (_, hour) => hour);

let request = null;   // AbortController of the calendar load in flight
let dragging = null;  // the item being dragged, while a drag is on
let moving = false;   // a drop's PATCH is in flight; further drops wait
// The calendar item each post button was drawn from.
const chipItems = new WeakMap();

function today() {
  return state.me && hasIsoDate(state.me.now) ? dayKey(state.me.now) : new Date().toISOString().slice(0, 10);
}

function anchor() {
  return isDayKey(state.day) ? state.day : today();
}

function calendarUrl(from, to) {
  const params = new URLSearchParams({ from, to });
  if (state.channel) params.set('channel', state.channel);
  if (state.q) params.set('q', state.q);
  return `/api/calendar?${params}`;
}

// --- view switching -------------------------------------------------------------------

// Show the list or a calendar view, as state.view says.
export function syncView() {
  const calendar = state.view !== 'list';
  for (const button of el.viewButtons) button.setAttribute('aria-pressed', String(button.dataset.view === state.view));
  el.tabList.hidden = calendar;
  for (const node of [el.list, el.status, el.sentinel]) node.hidden = calendar;
  if (calendar) el.empty.hidden = true;
  el.calendar.hidden = !calendar;
  document.body.classList.toggle('calendar-view', calendar);
}

function chooseView(view) {
  if (!VIEWS.includes(view) || view === state.view) return;
  state.view = view;
  writeHash();
  hooks.viewChanged(); // list.js shows the view, clears the rows and the selection, then loads it
}

function moveAnchor(step) {
  state.day = step === 0 ? today() : stepAnchor(state.view, anchor(), step);
  writeHash();
  loadCalendar();
}

// --- loading ----------------------------------------------------------------------------

// Load and draw the calendar for the view, its day and the filters. Resolves to whether
// the posts shown are the fresh ones.
export async function loadCalendar() {
  if (state.view === 'list') return false;
  if (request) request.abort();
  const controller = new AbortController();
  request = controller;
  const view = state.view;
  const { from, to, days } = calendarRange(view, anchor());
  el.calendarTitle.textContent = rangeTitle(view, anchor());
  el.calendar.setAttribute('aria-busy', 'true');
  el.calendarStatus.textContent = 'Loading…';
  try {
    const page = await getJson(calendarUrl(from, to), controller.signal);
    if (request !== controller) return false;
    render(view, days, page);
    reportSuccess('list');
    return true;
  } catch (error) {
    if (request === controller) {
      el.calendarStatus.textContent = '';
      reportFailure('list', error);
    }
    return false;
  } finally {
    if (request === controller) {
      request = null;
      el.calendar.setAttribute('aria-busy', 'false');
    }
  }
}

// --- drawing ----------------------------------------------------------------------------

function itemLabel(item) {
  const caption = (item.caption_text || '').trim();
  const text = caption ? (caption.length > 40 ? `${caption.slice(0, 40)}…` : caption) : 'no caption';
  const status = item.status === 'sending' ? ', being sent' : '';
  return `${hhmm(item.scheduled_time)}, ${item.channel_name || 'no channel'}, ${text}${status}`;
}

function chipMedia(item) {
  const [name, label] = MEDIA_TYPES[item.media_type] || ['file', 'Media'];
  if (THUMB_TYPES.has(item.media_type) && item.media_count > 0) {
    const image = make('img', 'cal-thumb');
    image.setAttribute('loading', 'lazy');
    image.decoding = 'async';
    image.alt = '';
    image.width = 20;
    image.height = 20;
    image.addEventListener('error', () => image.replaceWith(icon(name)), { once: true });
    image.src = thumbUrl(item.id, 0, ROW_THUMB_W);
    return image;
  }
  const svg = icon(name);
  svg.setAttribute('aria-label', label);
  return svg;
}

// A post on the calendar. A div acting as a button, not a <button>: Firefox never starts
// a drag on a <button>.
function postChip(item) {
  const chip = make('div', `cal-post ${channelTone(item.channel_id)}`);
  chip.setAttribute('role', 'button');
  chip.tabIndex = 0;
  chip.dataset.id = String(item.id);
  chip.dataset.status = item.status;
  const movable = item.status === 'scheduled';
  chip.draggable = movable;
  if (item.is_recurring) chip.classList.add('is-recurring');
  if (item.overdue) chip.classList.add('is-overdue');
  chip.setAttribute('aria-label', `${movable ? 'Edit' : 'Open'} post, ${itemLabel(item)}`);
  chip.title = (item.caption_text || '').trim() || 'No caption';
  const time = make('time', 'cal-time', hhmm(item.scheduled_time));
  time.dateTime = item.scheduled_time;
  const name = make('span', 'cal-channel', item.channel_name || 'No channel');
  chip.append(chipMedia(item), time, name);
  if (item.is_recurring) chip.append(make('span', 'cal-mark', '↻'));
  chipItems.set(chip, item);
  return chip;
}

function dayHeading(key, className) {
  const heading = make('div', className);
  const relative = relativeDay(key);
  heading.append(make('span', 'cal-weekday', dayLabel(key).slice(0, 3)), make('span', 'cal-date', key.slice(8, 10).replace(/^0/, '')));
  heading.title = relative ? `${relative}, ${dayLabel(key)}` : dayLabel(key);
  if (key === today()) heading.classList.add('is-today');
  return heading;
}

function dropCell(key, hour, className) {
  const cell = make('div', className);
  cell.dataset.day = key;
  if (hour !== null) cell.dataset.hour = String(hour);
  if (state.me && slotIsPast(key, hour, state.me.now)) cell.classList.add('is-past');
  return cell;
}

function renderWeek(days, byDay) {
  const grid = make('div', 'cal-week');
  grid.setAttribute('role', 'grid');
  grid.setAttribute('aria-label', `Week of ${dayLabel(days[0])}`);
  const head = make('div', 'cal-row cal-week-head');
  head.setAttribute('role', 'row');
  head.append(make('div', 'cal-hour-label'));
  for (const key of days) {
    const heading = dayHeading(key, 'cal-day-head');
    heading.setAttribute('role', 'columnheader');
    head.append(heading);
  }
  grid.append(head);
  for (const hour of HOURS) {
    const row = make('div', 'cal-row');
    row.setAttribute('role', 'row');
    const label = make('div', 'cal-hour-label', `${String(hour).padStart(2, '0')}:00`);
    label.setAttribute('role', 'rowheader');
    row.append(label);
    for (const key of days) {
      const cell = dropCell(key, hour, 'cal-slot');
      cell.setAttribute('role', 'gridcell');
      cell.setAttribute('aria-label', `${dayLabel(key)} ${String(hour).padStart(2, '0')}:00`);
      for (const item of byDay.get(key) || []) {
        if (Number(item.scheduled_time.slice(11, 13)) === hour) cell.append(postChip(item));
      }
      row.append(cell);
    }
    grid.append(row);
  }
  return grid;
}

function renderMonth(days, byDay, month) {
  const grid = make('div', 'cal-month');
  grid.setAttribute('role', 'grid');
  grid.setAttribute('aria-label', rangeTitle('month', month));
  const head = make('div', 'cal-row cal-month-head');
  head.setAttribute('role', 'row');
  for (const name of WEEKDAY_NAMES) {
    const heading = make('div', 'cal-weekday-name', name);
    heading.setAttribute('role', 'columnheader');
    head.append(heading);
  }
  grid.append(head);
  for (let start = 0; start < days.length; start += 7) {
    const row = make('div', 'cal-row');
    row.setAttribute('role', 'row');
    for (const key of days.slice(start, start + 7)) {
      const cell = dropCell(key, null, 'cal-day');
      cell.setAttribute('role', 'gridcell');
      if (key.slice(0, 7) !== month.slice(0, 7)) cell.classList.add('is-other-month');
      const items = byDay.get(key) || [];
      // The day number always shows; the count is said, not drawn in its place.
      const number = make('button', 'cal-day-number', String(Number(key.slice(8, 10))));
      number.type = 'button';
      number.dataset.week = key;
      number.setAttribute('aria-label', `${dayLabel(key)}, ${items.length === 1 ? '1 post' : `${items.length} posts`}. Show the week`);
      if (key === today()) number.classList.add('is-today');
      cell.append(number);
      for (const item of items.slice(0, MONTH_CHIPS)) cell.append(postChip(item));
      if (items.length > MONTH_CHIPS) {
        const more = make('button', 'cal-more', `+${items.length - MONTH_CHIPS} more`);
        more.type = 'button';
        more.dataset.week = key;
        more.setAttribute('aria-label', `${items.length - MONTH_CHIPS} more posts on ${dayLabel(key)}. Show the week`);
        cell.append(more);
      }
      row.append(cell);
    }
    grid.append(row);
  }
  return grid;
}

function render(view, days, page) {
  const focused = document.activeElement instanceof Element && el.calendar.contains(document.activeElement)
    ? document.activeElement.closest('.cal-post') : null;
  const byDay = groupByDay(page.items);
  const grid = view === 'week' ? renderWeek(days, byDay) : renderMonth(days, byDay, anchor());
  el.calendarGrid.replaceChildren(grid);
  const count = page.items.length;
  let status = count === 0 ? 'No scheduled posts in these days.' : `${count === 1 ? '1 post' : `${count} posts`} scheduled.`;
  if (page.truncated) status += ' Not all posts fit: narrow it down with the channel filter or search.';
  el.calendarStatus.textContent = status;
  if (focused) {
    const again = el.calendarGrid.querySelector(`.cal-post[data-id="${Number(focused.dataset.id)}"]`);
    if (again) again.focus({ preventScroll: true });
  }
}

// --- drag and drop ----------------------------------------------------------------------

function dropCellOf(target) {
  return target instanceof Element ? target.closest('.cal-slot, .cal-day') : null;
}

function clearDropMarks() {
  for (const node of el.calendarGrid.querySelectorAll('.is-drop-target')) node.classList.remove('is-drop-target');
}

function onDragStart(event) {
  const chip = event.target instanceof Element ? event.target.closest('.cal-post') : null;
  const item = chip ? chipItems.get(chip) : null;
  if (!item || !chip.draggable || moving) {
    event.preventDefault();
    return;
  }
  dragging = item;
  event.dataTransfer.effectAllowed = 'move';
  event.dataTransfer.setData('text/plain', String(item.id)); // Firefox starts a drag only with data
  chip.classList.add('is-dragging');
}

function onDragOver(event) {
  const cell = dropCellOf(event.target);
  if (!dragging || !cell || cell.classList.contains('is-past')) return;
  event.preventDefault(); // allows the drop
  event.dataTransfer.dropEffect = 'move';
  if (!cell.classList.contains('is-drop-target')) {
    clearDropMarks();
    cell.classList.add('is-drop-target');
  }
}

function onDragLeave(event) {
  const cell = dropCellOf(event.target);
  if (cell && !cell.contains(event.relatedTarget)) cell.classList.remove('is-drop-target');
}

function onDragEnd() {
  dragging = null;
  clearDropMarks();
  for (const node of el.calendarGrid.querySelectorAll('.is-dragging')) node.classList.remove('is-dragging');
}

async function onDrop(event) {
  const cell = dropCellOf(event.target);
  const item = dragging;
  onDragEnd();
  if (!item || !cell || cell.classList.contains('is-past')) return;
  event.preventDefault();
  const hour = cell.dataset.hour === undefined ? null : Number(cell.dataset.hour);
  const value = dropTime(item.scheduled_time, cell.dataset.day, hour);
  if (!value || value === item.scheduled_time.slice(0, 16)) return;
  if (state.me && notInFuture(value, state.me.now)) {
    showToast('That time has already passed in Kyiv. Drop the post on a later time.');
    return;
  }
  await movePost(item, value, { undo: true });
}

// "Wed 04.12 at 10:00" from a wall-clock value.
function whenWords(value) {
  const key = value.slice(0, 10);
  const relative = relativeDay(key);
  return `${relative ? relative.toLowerCase() : dayLabel(key)} at ${value.slice(11, 16)}`;
}

// PATCH the post's time; on success redraw and say so (with Undo after a drop), on a
// refusal say why and redraw, so the calendar shows the post where it really is.
async function movePost(item, value, { undo }) {
  if (moving) return;
  moving = true;
  const chip = el.calendarGrid.querySelector(`.cal-post[data-id="${Number(item.id)}"]`);
  if (chip) chip.setAttribute('aria-busy', 'true');
  let detail;
  try {
    detail = await sendJson(`/api/posts/${item.id}`, 'PATCH', { scheduled_time: value });
  } catch (error) {
    moving = false;
    if (error.name === 'AbortError' || error.status === 401) return;
    if (!(error instanceof ApiError)) console.error(error); // a bug in this page
    showToast(error instanceof ApiError ? error.message : 'Something went wrong on this page. Try again.');
    loadCalendar();
    loadMe();
    return;
  }
  moving = false;
  await loadCalendar();
  loadMe();
  const series = item.is_recurring ? ' Only this run moved; the series keeps its times.' : '';
  const text = `Moved to ${whenWords(detail.scheduled_time.slice(0, 16))} Kyiv time.${series}`;
  if (!undo) {
    showToast(text);
    return;
  }
  const previous = item.scheduled_time.slice(0, 16);
  showToast(text, {
    label: 'Undo',
    hint: 'The Undo button moves it back within',
    run: () => {
      if (state.me && notInFuture(previous, state.me.now)) {
        showToast('Its old time has already passed, so it stays where it is. Open it to pick a time.');
        return;
      }
      movePost({ ...item, ...detail }, previous, { undo: false });
    },
  });
}

// --- binding ------------------------------------------------------------------------------

export function bindCalendar() {
  for (const button of el.viewButtons) button.addEventListener('click', () => chooseView(button.dataset.view));
  el.calendarPrev.addEventListener('click', () => moveAnchor(-1));
  el.calendarNext.addEventListener('click', () => moveAnchor(1));
  el.calendarToday.addEventListener('click', () => moveAnchor(0));
  el.calendarGrid.addEventListener('click', (event) => {
    const target = event.target instanceof Element ? event.target : null;
    const week = target ? target.closest('[data-week]') : null;
    if (week) {
      state.day = week.dataset.week;
      if (state.view !== 'week') {
        chooseView('week');
      } else {
        writeHash();
        loadCalendar();
      }
      return;
    }
    const chip = target ? target.closest('.cal-post') : null;
    if (chip) openPanel(Number(chip.dataset.id), chip, 'calendar');
  });
  el.calendarGrid.addEventListener('keydown', (event) => {
    const chip = event.target instanceof Element && event.target.classList.contains('cal-post') ? event.target : null;
    if (!chip || (event.key !== 'Enter' && event.key !== ' ')) return;
    event.preventDefault();
    openPanel(Number(chip.dataset.id), chip, 'calendar');
  });
  el.calendarGrid.addEventListener('dragstart', onDragStart);
  el.calendarGrid.addEventListener('dragover', onDragOver);
  el.calendarGrid.addEventListener('dragleave', onDragLeave);
  el.calendarGrid.addEventListener('dragend', onDragEnd);
  el.calendarGrid.addEventListener('drop', onDrop);
}

// The element focus goes to when there is no better place in a calendar view.
export function calendarFocusTarget() {
  return el.viewButtons.find((button) => button.dataset.view === state.view) || el.viewButtons[0];
}
