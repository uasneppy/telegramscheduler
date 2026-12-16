"""Screens (scheduling, recurring, batches, menu) send HTML: user text is escaped, markup is valid.

Bug 9: a channel named with * or _ broke the legacy-Markdown screens
(schedule_current, next slot, main_overdue, clearscheduled) with
"Can't parse entities"; the posts got scheduled but the user saw an error.
"""

import sys
from datetime import datetime

import pytest
import pytz

from handler_helpers import FakeContext, FakeUser, RecordingScheduler, press, run, run_command
from screens_html import assert_valid_messages, check_telegram_html, visible_text
from bot.database import Database
from telegram.error import BadRequest

KYIV = pytz.timezone('Europe/Kiev')
CH = "-1001"
ODD = "my_chan*1 <b>&co"     # Markdown and HTML special characters in one name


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
def odd():
    u = FakeUser(first_name="Ann_*<i>")
    Database.add_user_channel(u.id, CH, ODD)
    Database.update_scheduling_config(u.id, 10, 20, 2)
    return u


def queue(user, n):
    return [Database.add_post(user.id, f"/q{i}.jpg", mode=1, channel_id=CH) for i in range(n)]


def shows_name(text):
    return ODD in visible_text(text)


# --- the checker itself --------------------------------------------------------------------

@pytest.mark.parametrize("bad", ["<b>x", "x</b>", "<b><i>x</b></i>", "a < b", "a > b", "a & b", "<p>x</p>",
                                 "<a>x</a b>", "<span>x</span>"])
def test_checker_rejects_bad_html(bad):
    with pytest.raises(BadRequest):
        check_telegram_html(bad)


@pytest.mark.parametrize("good", ["<b>x</b> &amp; <i>y</i>", "<a href=\"https://t.me/x\">l</a>", "<pre>a\nb</pre>",
                                  "<code>&lt;b&gt;</code>", "<span class=\"tg-spoiler\">s</span>", "&#39;&quot;"])
def test_checker_accepts_telegram_html(good):
    check_telegram_html(good)


# --- bug 9: the four screens -------------------------------------------------------------------

@pytest.mark.parametrize("data", ["schedule_current", "schedule_next_slot"])
def test_scheduling_result_with_markdown_channel_name(odd, set_now, data):
    set_now(2027, 1, 10, 9, 0)
    ids = queue(odd, 2)
    ctx = FakeContext(scheduler=RecordingScheduler())
    query = run(press(odd, data, ctx))
    msgs = assert_valid_messages(query=query)
    text = query.last_text()
    assert 'Successfully scheduled 2 posts' in visible_text(text)
    assert shows_name(text)
    assert msgs[-1][1].get('parse_mode') == 'HTML'
    assert sorted(ctx.scheduler.jobs) == sorted(ids)


def test_main_overdue_with_markdown_channel_name(odd, set_now):
    set_now(2027, 1, 10, 9, 0)
    Database.add_post(odd.id, "/o.jpg", mode=1, channel_id=CH, scheduled_time=kyiv(2025, 1, 9, 10, 0))
    query = run(press(odd, "main_overdue", FakeContext(scheduler=RecordingScheduler())))
    assert_valid_messages(query=query)
    text = query.last_text()
    assert 'Overdue Posts Found' in text and shows_name(text)


def test_clearscheduled_with_markdown_channel_name(odd, set_now):
    set_now(2027, 1, 10, 9, 0)
    Database.add_post(odd.id, "/s.jpg", mode=1, channel_id=CH, scheduled_time=kyiv(2027, 1, 12, 10, 0))
    from bot.handlers import clearscheduled_handler
    message = run(run_command(clearscheduled_handler, odd, FakeContext()))
    assert_valid_messages(message=message)
    assert 'Clear Scheduled Posts' in message.texts()[-1] and shows_name(message.texts()[-1])

    query = run(press(odd, f"clearscheduled_channel_{CH}", FakeContext(scheduler=RecordingScheduler())))
    assert_valid_messages(query=query)
    text = query.last_text()
    assert 'Channel Scheduled Posts Cleared' in text and shows_name(text)


# --- the other screens of these modules: valid HTML with hostile names -----------------------------------

@pytest.mark.parametrize("data", [
    "back_to_main", "main_menu", "main_calendar", "cal_week", "cal_day_2027-01-12", "main_overdue",
    "overdue_reschedule_all", "main_reschedule", "main_help", "help_scheduled_posts", "schedule_custom",
    "schedule_custom_date", "cfg_s_10", "main_recurring", f"recurring_channel_{CH}", "schedule_recurring",
    "recurring_daily", "recurring_count_24", "recurring_date_24", "recurring_custom", "recurring_never_24",
    "recurring_manage_menu", "main_multibatch", "batch_create", f"batch_channel_{CH}", "batch_list",
    "help_mode1", "help_mode2", "help_channels", "help_recurring", "help_management", "help_batches",
    f"help_delete_post|{CH}|0", "reschedule_custom", "clearscheduled_select_channel", "bulkedit_all",
])
def test_screens_send_valid_html(odd, set_now, data):
    set_now(2027, 1, 10, 9, 0)
    queue(odd, 2)
    Database.add_post(odd.id, "/s.jpg", mode=2, channel_id=CH, scheduled_time=kyiv(2027, 1, 12, 10, 0),
                      description="caption <with> *stars* & _under_")
    Database.add_post(odd.id, "/o.jpg", mode=1, channel_id=CH, scheduled_time=kyiv(2025, 1, 9, 10, 0))
    Database.add_post(odd.id, "/r.jpg", mode=3, channel_id=CH, scheduled_time=kyiv(2027, 1, 13, 10, 0),
                      is_recurring=True, recurring_interval_hours=24, description="rec <x> & *y*")
    batch_id = Database.create_batch(odd.id, "Batch_<1>*", CH)
    Database.add_post_to_batch(odd.id, "/b.jpg", batch_id)
    ctx = FakeContext(scheduler=RecordingScheduler())
    query = run(press(odd, data, ctx))
    msgs = assert_valid_messages(query=query, ctx=ctx)
    assert msgs, data
    assert 'Something went wrong' not in str(msgs)


def test_batch_and_recurring_detail_screens(odd, set_now):
    set_now(2027, 1, 10, 9, 0)
    batch_id = Database.create_batch(odd.id, "Batch_<1>*", CH)
    Database.add_post_to_batch(odd.id, "/b.jpg", batch_id)
    rid = Database.add_post(odd.id, "/r.jpg", mode=3, channel_id=CH, scheduled_time=kyiv(2027, 1, 13, 10, 0),
                            is_recurring=True, recurring_interval_hours=24, description="rec <x> & *y*")
    for data in (f"batch_select_{batch_id}", f"batch_delete_{batch_id}", f"recur_manage_ch_{CH}",
                 f"recur_editint_{rid}", f"recur_editend_{rid}", f"recur_delete_{rid}", f"recur_editcap_{rid}",
                 f"recur_setend_{rid}_date", f"batch_schedule_{batch_id}"):
        ctx = FakeContext(scheduler=RecordingScheduler())
        query = run(press(odd, data, ctx))
        msgs = assert_valid_messages(query=query, ctx=ctx)
        assert msgs, data
        if data.startswith("batch_select_"):
            assert "Batch_<1>*" in visible_text(query.last_text())
        if data.startswith("recur_manage_ch_"):
            text = visible_text(query.last_text())
            assert "rec <x> & *y*" in text and ODD in text


def test_schedule_options_panel_is_valid_html(odd):
    queue(odd, 2)
    from bot.handlers import build_schedule_options
    msg, _kb = build_schedule_options(odd)
    check_telegram_html(msg)
    assert ODD in visible_text(msg)


@pytest.mark.xfail(reason="dispatch.py sends build_schedule_options with parse_mode='Markdown'; "
                          "it must send 'HTML' (dispatch.py belongs to the editing worker)")
def test_upload_done_shows_schedule_panel(odd, set_now):
    set_now(2027, 1, 10, 9, 0)
    queue(odd, 2)
    query = run(press(odd, "upload_done", FakeContext(scheduler=RecordingScheduler())))
    assert_valid_messages(query=query)
    assert shows_name(query.last_text())


def test_main_menu_escapes_first_name(odd):
    from bot.handlers import build_main_menu
    msg, _kb = build_main_menu(odd)
    check_telegram_html(msg)
    assert "Ann_*<i>" in visible_text(msg)


def test_screen_modules_use_no_markdown():
    """The four screen modules send HTML only (bug 9: legacy Markdown can't escape inside bold)."""
    import bot.handlers.batches as batches
    import bot.handlers.menu as menu
    import bot.handlers.recurring as recurring
    import bot.handlers.scheduling as scheduling
    for module in (scheduling, recurring, batches, menu):
        src = open(module.__file__, encoding='utf-8').read()
        assert "Markdown'" not in src and 'Markdown"' not in src, module.__name__
        assert 'escape_markdown' not in src, module.__name__
