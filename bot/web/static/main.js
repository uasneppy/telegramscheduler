// Post board: tabs, filters, the post list, the edit panel and the bulk bar.
//
// Plain browser JavaScript, no framework and no build step. Text from the API is
// only ever written with textContent or setAttribute; the one exception is the
// server's sanitized caption preview HTML (setPreviewHtml). Times are cut out of
// the server's Kyiv ISO strings ("2026-11-02T10:00:00+02:00") and sent back as
// Kyiv wall-clock "YYYY-MM-DDTHH:MM"; the browser's own time zone is never
// consulted. The view (tab, channel, search) lives in the URL hash, e.g.
// #tab=scheduled&channel=-1001&q=news.
//
// The code is ES modules, loaded from this file (no bundler):
//   state.js    the shared `state` and `el` objects
//   api.js      fetch with the board's rules, the JSON helpers, ApiError
//   time.js     Kyiv ISO strings -> the times and days shown
//   keys.js     the letter of a Ctrl/Cmd shortcut on any keyboard layout
//   list.js     tabs, filters, hash, rows, loading, counts, banner, toast
//   panel.js    the edit panel
//   actions.js  selection and the bulk bar, deletes with Undo, the skipped-posts summary
//   calendar.js the week and month views, with drag and drop to reschedule
//   calendar_dates.js  the calendar's date arithmetic (pure functions)
//   main.js     this file: wires the modules together and starts the board
import { bindActions, syncSelection } from './actions.js';
import { setSignedOutHandler } from './api.js';
import { bindCalendar, calendarFocusTarget, loadCalendar, syncView } from './calendar.js';
import {
  bindControls, hooks, readHash, refreshAll, showSignedOut, showView, syncControls, writeHash,
} from './list.js';
import { bindPanel, dropPanel } from './panel.js';
import { el } from './state.js';

setSignedOutHandler(showSignedOut);
hooks.dropPanel = dropPanel;
hooks.rowsChanged = syncSelection;
hooks.loadView = loadCalendar;
hooks.focusView = calendarFocusTarget;
hooks.syncView = syncView;
hooks.viewChanged = showView;

async function start() {
  Object.assign(el, {
    app: document.getElementById('app'),
    signedOut: document.getElementById('signed-out'),
    list: document.getElementById('post-list'),
    empty: document.getElementById('empty-state'),
    status: document.getElementById('list-status'),
    sentinel: document.getElementById('list-sentinel'),
    channel: document.getElementById('channel-filter'),
    search: document.getElementById('search'),
    refresh: document.getElementById('refresh'),
    signout: document.getElementById('signout'),
    banner: document.getElementById('banner'),
    bannerText: document.getElementById('banner-text'),
    bannerRetry: document.getElementById('banner-retry'),
    toast: document.getElementById('toast'),
    announcer: document.getElementById('announcer'),
    tabs: [...document.querySelectorAll('.tab[data-tab]')],
    tabList: document.getElementById('tab-list'),
    viewButtons: [...document.querySelectorAll('.view-button[data-view]')],
    calendar: document.getElementById('calendar'),
    calendarTitle: document.getElementById('calendar-title'),
    calendarStatus: document.getElementById('calendar-status'),
    calendarGrid: document.getElementById('calendar-grid'),
    calendarPrev: document.getElementById('calendar-prev'),
    calendarNext: document.getElementById('calendar-next'),
    calendarToday: document.getElementById('calendar-today'),
    // Made inert while the panel is open; the dock with the banner and toast is not.
    background: [...document.querySelectorAll('#app > .topbar, #app > .tabs, #app > .board')],
    panel: document.getElementById('edit-panel'),
    scrim: document.getElementById('panel-scrim'),
    panelTitle: document.getElementById('panel-title'),
    panelMeta: document.getElementById('panel-meta'),
    panelClose: document.getElementById('panel-close'),
    panelLoading: document.getElementById('panel-loading'),
    panelNotices: document.getElementById('panel-notices'),
    panelFields: document.getElementById('panel-fields'),
    mediaView: document.getElementById('media-view'),
    mediaCaption: document.getElementById('media-caption'),
    mediaReplace: document.getElementById('media-replace'),
    mediaInput: document.getElementById('replace-media-input'),
    asFile: document.getElementById('as-file'),
    reuseSection: document.getElementById('reuse-section'),
    reuseInput: document.getElementById('reuse-input'),
    reuseNote: document.getElementById('reuse-note'),
    mediaStaged: document.getElementById('media-staged'),
    mediaFileName: document.getElementById('media-file-name'),
    mediaUnstage: document.getElementById('media-unstage'),
    toolbar: document.getElementById('caption-toolbar'),
    tools: [...document.querySelectorAll('#caption-toolbar [data-fmt]')],
    linkButton: document.querySelector('[data-fmt="link"]'),
    linkRow: document.getElementById('link-row'),
    linkUrl: document.getElementById('link-url'),
    linkApply: document.getElementById('link-apply'),
    captionInput: document.getElementById('caption-input'),
    counter: document.getElementById('caption-counter'),
    signatureNote: document.getElementById('signature-note'),
    preview: document.getElementById('caption-preview'),
    previewSignature: document.getElementById('preview-signature'),
    channelSelect: document.getElementById('channel-select'),
    timeInput: document.getElementById('time-input'),
    unschedule: document.getElementById('unschedule'),
    timeHint: document.getElementById('time-hint'),
    panelError: document.getElementById('panel-error'),
    save: document.getElementById('save'),
    postNow: document.getElementById('post-now'),
    retry: document.getElementById('retry'),
    deleteButton: document.getElementById('delete'),
    updatePublished: document.getElementById('update-published'),
    bulkBar: document.getElementById('bulk-bar'),
    bulkCount: document.getElementById('bulk-count'),
    bulkClear: document.getElementById('bulk-clear'),
    bulkSelectAll: document.getElementById('bulk-select-all'),
    bulkDelete: document.getElementById('bulk-delete'),
    bulkDeleteLabel: document.getElementById('bulk-delete-label'),
    bulkMoveGroup: document.getElementById('bulk-move-group'),
    bulkMove: document.getElementById('bulk-move'),
    bulkMoveApply: document.getElementById('bulk-move-apply'),
    bulkShiftGroup: document.getElementById('bulk-shift-group'),
    bulkShiftAmount: document.getElementById('bulk-shift-amount'),
    bulkShiftUnit: document.getElementById('bulk-shift-unit'),
    bulkShiftApply: document.getElementById('bulk-shift-apply'),
    bulkShiftNote: document.getElementById('bulk-shift-note'),
    bulkSummary: document.getElementById('bulk-summary'),
    bulkSummaryTitle: document.getElementById('bulk-summary-title'),
    bulkSummaryClose: document.getElementById('bulk-summary-close'),
    bulkSkipped: document.getElementById('bulk-skipped'),
  });
  readHash();
  syncControls();
  syncView();
  bindControls();
  bindPanel();
  bindActions();
  bindCalendar();
  writeHash();
  // /api/me first: its channel list decides whether the hash's channel is valid.
  await refreshAll();
}

start();
