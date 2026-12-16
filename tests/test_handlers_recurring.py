"""Recurring posts: single-post and bulk flows, routing, Markdown and DST.

Each test drives the real handlers through the dispatcher / text entry point
with the fakes from handler_helpers.
"""

import glob
import json
import logging
import os
import re
from datetime import datetime

import pytest
from telegram.error import BadRequest

from config import UPLOADS_DIR, BotStates
from bot.database import Database
from bot.utils import get_kyiv_timezone
import bot.handlers.recurring as recurring_module
from handler_helpers import (FakeContext, FakeUser, RecordingScheduler, press,
                             run, send_text)

KYIV = get_kyiv_timezone()
CH = "-1001"
CH2 = "-1002"


# --- helpers ---------------------------------------------------------------------

def make_file(name):
    os.makedirs(UPLOADS_DIR, exist_ok=True)
    path = os.path.join(UPLOADS_DIR, name)
    with open(path, 'wb') as f:
        f.write(b'x' * 10)
    return path


def all_rows():
    conn = Database.get_connection()
    rows = conn.execute(
        "SELECT id, file_path, media_type, is_recurring, scheduled_time, channel_id, "
        "media_bundle_json, caption_entities, mode, recurring_interval_hours, "
        "recurring_count, recurring_end_date FROM posts ORDER BY id").fetchall()
    conn.close()
    keys = ['id', 'file_path', 'media_type', 'is_recurring', 'scheduled_time', 'channel_id',
            'media_bundle_json', 'caption_entities', 'mode', 'interval', 'count', 'end_date']
    return [dict(zip(keys, r)) for r in rows]


def row(post_id):
    return next(r for r in all_rows() if r['id'] == post_id)


def keyboard_data(markup):
    return [b.callback_data for r in markup.inline_keyboard for b in r]


def last_reply(message):
    """(text, kwargs) of the last thing the bot replied to a user message."""
    kind, text, kwargs = message.sent[-1]
    return text, kwargs


def freeze(monkeypatch, naive_kyiv):
    """Freeze 'now' for the recurring handlers at a Kyiv wall-clock time."""
    frozen = KYIV.localize(naive_kyiv)
    monkeypatch.setattr(recurring_module, 'get_current_kyiv_time', lambda: frozen)
    # Function-local "from bot.utils import ..." would bypass the module patch
    monkeypatch.setattr('bot.utils.get_current_kyiv_time', lambda: frozen)
    return frozen


def stored_time(post_id):
    return datetime.fromisoformat(row(post_id)['scheduled_time'])


def make_single_recurring_post(user):
    """A post created by Recurring mode after the description step."""
    path = make_file("recurring.mp4")
    return Database.add_post(user.id, path, media_type='video', description="hello",
                             mode=3, channel_id=CH)


# --- finding 1: single post "End on date" ------------------------------------------

def test_single_post_end_date_goes_to_start_time_and_keeps_queue():
    user = FakeUser()
    Database.add_user_channel(user.id, CH, "Chan")
    other_path = make_file("queued_other.mp4")
    other = Database.add_post(user.id, other_path, media_type='video', mode=1, channel_id=CH)
    pid = make_single_recurring_post(user)
    before = len(all_rows())
    ctx = FakeContext(scheduler=RecordingScheduler())

    run(press(user, f"recurring_date_24_{pid}", ctx))
    try:
        msg = run(send_text(user, "2030-01-01 12:00", ctx))
    except BadRequest as e:  # pragma: no cover - reported as a failure below
        pytest.fail(f"reply failed: {e}")

    mode, session = Database.get_user_session(user.id)
    assert mode == "RECURRING_START_TIME"
    assert "When should the first post be sent" in last_reply(msg)[0]

    query = run(press(user, "recurring_start_now", ctx))
    assert "Recurring Post Scheduled" in query.last_text()

    rows = all_rows()
    assert len(rows) == before                     # nothing copied
    post = row(pid)
    assert post['is_recurring'] and post['media_type'] == 'video'
    assert post['interval'] == 24
    assert datetime.fromisoformat(post['end_date']) == KYIV.localize(datetime(2030, 1, 1, 12, 0))
    assert post['scheduled_time'] is not None
    assert pid in ctx.scheduler.jobs
    # The unrelated queued post and both files are untouched
    assert row(other)['is_recurring'] == 0 and row(other)['scheduled_time'] is None
    assert os.path.exists(other_path) and os.path.exists(post['file_path'])


def test_single_post_end_count_goes_to_start_time():
    user = FakeUser()
    Database.add_user_channel(user.id, CH, "Chan")
    pid = make_single_recurring_post(user)
    ctx = FakeContext(scheduler=RecordingScheduler())

    run(press(user, f"recurring_count_24_{pid}", ctx))
    msg = run(send_text(user, "5", ctx))
    assert Database.get_user_session(user.id)[0] == "RECURRING_START_TIME"
    assert "When should the first post be sent" in last_reply(msg)[0]

    run(press(user, "recurring_start_in1h", ctx))
    post = row(pid)
    assert post['is_recurring'] and post['count'] == 5 and post['end_date'] is None
    assert pid in ctx.scheduler.jobs


# --- finding 1 + 3: bulk recurring from /schedule ------------------------------------

def _bulk_queue(user):
    """Queue in two channels: a video with entities and an album in CH, a photo in CH2."""
    Database.add_user_channel(user.id, CH, "Chan_one")
    Database.add_user_channel(user.id, CH2, "Chan two")
    video = make_file("v.mp4")
    entities = json.dumps([{'type': 'bold', 'offset': 0, 'length': 2}])
    v_id = Database.add_post(user.id, video, media_type='video', description="hi there",
                             mode=2, channel_id=CH, caption_entities=entities)
    a1, a2 = make_file("a1.jpg"), make_file("a2.jpg")
    bundle = json.dumps([{'file_path': a1, 'media_type': 'photo'},
                         {'file_path': a2, 'media_type': 'photo'}])
    alb_id = Database.add_post(user.id, a1, media_type='album', mode=2, channel_id=CH,
                               media_bundle_json=bundle)
    other = make_file("other.jpg")
    o_id = Database.add_post(user.id, other, media_type='photo', mode=1, channel_id=CH2)
    return v_id, alb_id, o_id, entities, bundle


def _assert_bulk_converted(user, ctx, v_id, alb_id, o_id, entities, bundle, before, interval=24):
    rows = all_rows()
    assert len(rows) == before                     # converted in place, no copies
    v, alb, o = row(v_id), row(alb_id), row(o_id)
    assert v['is_recurring'] and alb['is_recurring']
    assert v['media_type'] == 'video' and v['caption_entities'] == entities
    assert alb['media_type'] == 'album' and alb['media_bundle_json'] == bundle
    assert v['channel_id'] == CH and alb['channel_id'] == CH
    assert v['interval'] == interval and v['scheduled_time'] and alb['scheduled_time']
    assert v_id in ctx.scheduler.jobs and alb_id in ctx.scheduler.jobs
    # The other channel's queue is untouched
    assert not o['is_recurring'] and o['scheduled_time'] is None
    for r in rows:
        assert os.path.exists(r['file_path'])
    for item in json.loads(bundle):
        assert os.path.exists(item['file_path'])
    assert Database.get_user_session(user.id)[0] == BotStates.IDLE


def _pick_channel(user, ctx, markup):
    data = keyboard_data(markup)
    pick = [d for d in data if d.startswith(f"recurring_channel_{CH}_")]
    assert pick, data
    return run(press(user, pick[0], ctx))


def test_bulk_recurring_with_count_converts_only_chosen_channel():
    user = FakeUser()
    v_id, alb_id, o_id, entities, bundle = _bulk_queue(user)
    before = len(all_rows())
    ctx = FakeContext(scheduler=RecordingScheduler())

    run(press(user, "schedule_recurring", ctx))
    run(press(user, "recurring_daily", ctx))
    q = run(press(user, "recurring_count_24", ctx))
    assert "No media file" not in (q.last_text() or "")
    assert Database.get_user_session(user.id)[0] == "waiting_recurring_count"

    msg = run(send_text(user, "5", ctx))
    text, kwargs = last_reply(msg)
    q = _pick_channel(user, ctx, kwargs['reply_markup'])
    assert "Recurring Schedule Activated" in q.last_text()
    _assert_bulk_converted(user, ctx, v_id, alb_id, o_id, entities, bundle, before)
    assert row(v_id)['count'] == 5


def test_bulk_recurring_with_end_date():
    user = FakeUser()
    v_id, alb_id, o_id, entities, bundle = _bulk_queue(user)
    before = len(all_rows())
    ctx = FakeContext(scheduler=RecordingScheduler())

    run(press(user, "recurring_weekly", ctx))
    run(press(user, "recurring_date_168", ctx))
    msg = run(send_text(user, "2030-01-01 12:00", ctx))
    text, kwargs = last_reply(msg)
    assert "Failed" not in text
    q = _pick_channel(user, ctx, kwargs['reply_markup'])
    assert "Recurring Schedule Activated" in q.last_text()
    _assert_bulk_converted(user, ctx, v_id, alb_id, o_id, entities, bundle, before, interval=168)
    assert datetime.fromisoformat(row(v_id)['end_date']) == KYIV.localize(datetime(2030, 1, 1, 12, 0))


def test_bulk_recurring_never_end():
    user = FakeUser()
    v_id, alb_id, o_id, entities, bundle = _bulk_queue(user)
    before = len(all_rows())
    ctx = FakeContext(scheduler=RecordingScheduler())

    q = run(press(user, "recurring_never_24", ctx))
    markup = next(kw['reply_markup'] for kind, _t, kw in q.log if kind == 'edit')
    q = _pick_channel(user, ctx, markup)
    assert "Recurring Schedule Activated" in q.last_text()
    _assert_bulk_converted(user, ctx, v_id, alb_id, o_id, entities, bundle, before)
    assert row(v_id)['count'] is None and row(v_id)['end_date'] is None


def test_bulk_recurring_ignores_scheduled_and_other_users_posts():
    user, other_user = FakeUser(), FakeUser(user_id=77)
    Database.add_user_channel(user.id, CH, "Chan")
    Database.add_user_channel(other_user.id, CH, "Chan")
    queued = Database.add_post(user.id, make_file("q.jpg"), mode=1, channel_id=CH)
    when = KYIV.localize(datetime(2031, 5, 5, 10, 0))
    scheduled = Database.add_post(user.id, make_file("s.jpg"), mode=1, channel_id=CH,
                                  scheduled_time=when)
    foreign = Database.add_post(other_user.id, make_file("f.jpg"), mode=1, channel_id=CH)
    ctx = FakeContext(scheduler=RecordingScheduler())

    q = run(press(user, "recurring_never_24", ctx))
    markup = next(kw['reply_markup'] for kind, _t, kw in q.log if kind == 'edit')
    _pick_channel(user, ctx, markup)
    assert row(queued)['is_recurring']
    assert not row(scheduled)['is_recurring']
    assert datetime.fromisoformat(row(scheduled)['scheduled_time']) == when
    assert not row(foreign)['is_recurring'] and row(foreign)['scheduled_time'] is None


def test_bulk_recurring_for_username_channel_with_underscores():
    user = FakeUser()
    chan = "@my_recurring_24_never"
    Database.add_user_channel(user.id, chan, "Chan")
    pid = Database.add_post(user.id, make_file("u.jpg"), mode=1, channel_id=chan)
    ctx = FakeContext(scheduler=RecordingScheduler())
    q = run(press(user, "recurring_never_24", ctx))
    markup = next(kw['reply_markup'] for kind, _t, kw in q.log if kind == 'edit')
    data = keyboard_data(markup)
    assert f"recurring_channel_{chan}_24_never" in data
    assert all(len(d.encode()) <= 64 for d in data)
    q = run(press(user, f"recurring_channel_{chan}_24_never", ctx))
    assert "Recurring Schedule Activated" in q.last_text()
    assert row(pid)['is_recurring']


def test_bulk_channel_button_rejects_foreign_channel():
    user = FakeUser()
    Database.add_user_channel(user.id, CH, "Chan")
    Database.add_user_channel(99, "-1009", "Not yours")
    foreign = Database.add_post(99, make_file("x.jpg"), mode=1, channel_id="-1009")
    q = run(press(user, "recurring_channel_-1009_24_never", FakeContext(scheduler=RecordingScheduler())))
    assert "access" in q.last_text().lower()
    assert not row(foreign)['is_recurring']


# --- finding 2: picking a channel for Recurring mode keeps the queue --------------------

def test_recurring_channel_pick_keeps_guided_captioning_queue():
    user = FakeUser()
    Database.add_user_channel(user.id, CH, "Chan")
    path = make_file("guided.jpg")
    guided = Database.add_post(user.id, path, mode=3, channel_id=CH, description="cap")

    q = run(press(user, f"recurring_channel_{CH}", FakeContext()))
    assert "Recurring Mode - Ready" in q.last_text()
    assert Database.get_user_session(user.id)[0] == BotStates.RECURRING_MODE
    assert Database.get_post_by_id(guided) is not None
    assert os.path.exists(path)


def test_recurring_channel_pick_with_username_channel():
    user = FakeUser()
    Database.add_user_channel(user.id, "@my_chan_24", "Chan")
    q = run(press(user, "recurring_channel_@my_chan_24", FakeContext()))
    assert "Recurring Mode - Ready" in q.last_text()


# --- finding 3: routing ------------------------------------------------------------------

def test_manage_recurring_button_opens_management_menu():
    user = FakeUser()
    q = run(press(user, "recurring_manage_menu", FakeContext()))
    assert "No Recurring Posts" in q.last_text()

    Database.add_user_channel(user.id, CH, "Chan")
    Database.add_post(user.id, make_file("r.jpg"), mode=3, channel_id=CH, is_recurring=True,
                      recurring_interval_hours=24,
                      scheduled_time=KYIV.localize(datetime(2031, 1, 1, 10, 0)))
    q = run(press(user, "recurring_manage_menu", FakeContext()))
    assert "Manage Recurring Posts" in q.last_text()


def test_schedule_settings_confirm_button_works_with_several_channels():
    user = FakeUser()
    Database.add_user_channel(user.id, CH, "Chan")
    Database.add_user_channel(user.id, CH2, "Chan2")
    p1 = Database.add_post(user.id, make_file("p1.jpg"), mode=1, channel_id=CH)
    p2 = Database.add_post(user.id, make_file("p2.jpg"), mode=1, channel_id=CH2)
    Database.update_user_session(user.id, BotStates.WAITING_SCHEDULE_INPUT)
    ctx = FakeContext(scheduler=RecordingScheduler())

    msg = run(send_text(user, "10 20 2", ctx))
    data = keyboard_data(last_reply(msg)[1]['reply_markup'])
    confirm = data[0]
    q = run(press(user, confirm, ctx))
    assert "Successfully scheduled 2 posts" in q.last_text()
    assert row(p1)['scheduled_time'] and row(p2)['scheduled_time']

    # A button from an older message still does something
    p3 = Database.add_post(user.id, make_file("p3.jpg"), mode=1, channel_id=CH)
    q = run(press(user, "schedule_select_channel", ctx))
    assert row(p3)['scheduled_time']


def test_every_button_the_bot_builds_has_a_route(caplog):
    """Press one sample of every callback_data the source builds; none may be unhandled."""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    datas = set()
    for path in glob.glob(os.path.join(root, 'bot', 'handlers', '*.py')):
        src = open(path, encoding='utf-8').read()
        for m in re.finditer(r'callback_data\s*=\s*f?"([^"]*)"', src):
            datas.add(re.sub(r'\{[^}]*\}', '1', m.group(1)))
    assert len(datas) > 100
    user = FakeUser()
    with caplog.at_level(logging.WARNING):
        for data in sorted(datas):
            run(press(user, data, FakeContext(scheduler=RecordingScheduler())))
    unhandled = [r.getMessage() for r in caplog.records if 'Unhandled callback' in r.getMessage()]
    # cfg grid buttons are built as f"{prefix}{h}" and sampled here as "11"
    unhandled = [m for m in unhandled if not m.startswith('Unhandled callback data: 11 ')]
    assert unhandled == []


# --- findings 4 and 5: Markdown --------------------------------------------------------

def test_recurring_description_with_underscore_replies_and_advances_state():
    user = FakeUser()
    Database.add_user_channel(user.id, CH, "Chan")
    path = make_file("d.jpg")
    Database.update_user_session(user.id, BotStates.RECURRING_DESCRIPTION, {
        'current_media_path': path, 'current_media_type': 'photo', 'channel_id': CH})

    msg = run(send_text(user, "my_snake_case *caption", FakeContext()))
    text, kwargs = last_reply(msg)
    assert "Recurring Post Ready" in text
    assert Database.get_user_session(user.id)[0] == BotStates.RECURRING_SCHEDULE

    # A second text must not create another post
    try:
        run(send_text(user, "again", FakeContext()))
    except BadRequest:
        pass
    assert len(all_rows()) == 1


def test_recurring_description_state_advances_even_if_reply_fails(monkeypatch):
    user = FakeUser()
    Database.add_user_channel(user.id, CH, "Chan")
    Database.update_user_session(user.id, BotStates.RECURRING_DESCRIPTION, {
        'current_media_path': make_file("d.jpg"), 'current_media_type': 'photo', 'channel_id': CH})
    from handler_helpers import FakeMessage

    async def boom(self, text, **kw):
        raise BadRequest("Timed out")
    monkeypatch.setattr(FakeMessage, 'reply_text', boom)
    with pytest.raises(BadRequest):
        run(send_text(user, "caption", FakeContext()))
    assert Database.get_user_session(user.id)[0] == BotStates.RECURRING_SCHEDULE


def test_no_literal_double_asterisks_in_recurring_messages():
    user = FakeUser()
    Database.add_user_channel(user.id, CH, "Chan")
    Database.add_post(user.id, make_file("q.jpg"), mode=1, channel_id=CH)
    ctx = FakeContext(scheduler=RecordingScheduler())
    texts = []
    for data in ("schedule_recurring", "recurring_daily", "recurring_count_24"):
        texts.append(run(press(user, data, ctx)).last_text())
    texts.append(last_reply(run(send_text(user, "0", ctx)))[0])
    for data in ("recurring_custom",):
        texts.append(run(press(user, data, ctx)).last_text())
    texts.append(last_reply(run(send_text(user, "500", ctx)))[0])
    texts.append(last_reply(run(send_text(user, "12", ctx)))[0])
    run(press(user, "recurring_date_12", ctx))
    texts.append(last_reply(run(send_text(user, "not a date", ctx)))[0])
    for t in texts:
        assert "**" not in t, t
    src = open(recurring_module.__file__, encoding='utf-8').read()
    # No **bold** anywhere in the module's messages ({**dict} unpacking aside)
    assert [line for line in src.splitlines() if '**' in line and '{**' not in line] == []


def _check_markdown_v2(text):
    """Reserved MarkdownV2 characters outside code spans must be escaped."""
    plain = re.sub(r'`[^`]*`', '', text.replace('\\\\', ''))
    plain = re.sub(r'\\.', '', plain)
    bad = [c for c in plain if c in '_[]()~>#+-=|{}.!']
    assert not bad, (bad, text)


def test_recurring_end_date_edit_replies_are_valid_markdown_v2(monkeypatch):
    user = FakeUser()
    Database.add_user_channel(user.id, CH, "Chan")
    pid = Database.add_post(user.id, make_file("r.jpg"), mode=3, channel_id=CH, is_recurring=True,
                            recurring_interval_hours=24,
                            scheduled_time=KYIV.localize(datetime(2031, 1, 1, 10, 0)))
    freeze(monkeypatch, datetime(2030, 6, 1, 12, 0))
    Database.update_user_session(user.id, 'RECURRING_EDIT_END_DATE', {'editing_recurring_id': pid})
    msg = run(send_text(user, "2020-01-01 10:00", FakeContext()))
    text, kwargs = last_reply(msg)
    assert kwargs.get('parse_mode') == 'MarkdownV2'
    _check_markdown_v2(text)

    msg = run(send_text(user, "2031-02-03 18:00", FakeContext()))
    text, kwargs = last_reply(msg)
    assert "End Date Updated" in text
    _check_markdown_v2(text)


# --- finding 6: DST -----------------------------------------------------------------------

def _start_single(monkeypatch, now_naive, choice):
    user = FakeUser()
    Database.add_user_channel(user.id, CH, "Chan")
    pid = make_single_recurring_post(user)
    freeze(monkeypatch, now_naive)
    ctx = FakeContext(scheduler=RecordingScheduler())
    run(press(user, f"recurring_never_24_{pid}", ctx))
    q = run(press(user, f"recurring_start_{choice}", ctx))
    return pid, ctx, q


def test_tomorrow_10_across_spring_forward(monkeypatch):
    # Saturday 2027-03-27 15:00 EET; clocks go forward at 03:00 on Sunday
    pid, ctx, q = _start_single(monkeypatch, datetime(2027, 3, 27, 15, 0), "tomorrow10")
    expected = KYIV.localize(datetime(2027, 3, 28, 10, 0))      # 10:00 EEST (+03:00)
    assert stored_time(pid) == expected
    assert stored_time(pid).utcoffset().total_seconds() == 3 * 3600
    assert ctx.scheduler.jobs[pid] == expected
    assert "2027-03-28 10:00" in q.last_text()


def test_today_18_on_spring_forward_day(monkeypatch):
    pid, ctx, q = _start_single(monkeypatch, datetime(2027, 3, 28, 1, 0), "today18")
    expected = KYIV.localize(datetime(2027, 3, 28, 18, 0))
    assert stored_time(pid) == expected
    assert ctx.scheduler.jobs[pid] == expected


def test_today_18_after_six_rolls_to_next_day_across_dst(monkeypatch):
    pid, ctx, q = _start_single(monkeypatch, datetime(2027, 3, 27, 19, 0), "today18")
    assert stored_time(pid) == KYIV.localize(datetime(2027, 3, 28, 18, 0))


def test_in_one_hour_across_spring_forward(monkeypatch):
    pid, ctx, q = _start_single(monkeypatch, datetime(2027, 3, 28, 2, 30), "in1h")
    # One real hour after 02:30 EET is 04:30 EEST
    expected = KYIV.localize(datetime(2027, 3, 28, 4, 30))
    assert stored_time(pid) == expected
    assert "04:30" in q.last_text()
