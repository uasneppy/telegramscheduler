"""Messages of the editing, uploads, channels and misc screens are sent as HTML.

Every text and caption a test here makes the bot send with parse_mode="HTML" is
checked by check_telegram_html (tests/editing_html_check.py), so a message
Telegram would refuse fails the test. Names, captions and backup names are full of
characters that broke the old legacy-Markdown messages (*, _) and that HTML needs
escaped (<, >, &).
"""

import asyncio
import html
import os
from datetime import timedelta

import pytest
from telegram.error import BadRequest

from editing_html_check import check_telegram_html, install
from handler_helpers import FakeContext, FakeUser, RecordingScheduler, press, run, run_command, send_text

from bot.database import Database
from bot.utils import get_current_kyiv_time
from config import BotStates, UPLOADS_DIR

CHANNEL = "-1001"
NASTY = "<b>Tom & Jerry</b> *star* _snake_ `tick` [x](y) a<b"
CAPTION = "5 > 3 & 2 < 4 *bold?* _it_ </i>"


@pytest.fixture(autouse=True)
def html_checked(monkeypatch):
    install(monkeypatch)


@pytest.fixture
def user():
    u = FakeUser()
    Database.add_user_channel(u.id, CHANNEL, NASTY)
    return u


def _file(name="a.jpg"):
    os.makedirs(UPLOADS_DIR, exist_ok=True)
    path = os.path.join(UPLOADS_DIR, name)
    with open(path, "wb") as f:
        f.write(b"x")
    return path


def _post(user, scheduled=True, description=CAPTION, mode=2, name="a.jpg"):
    when = get_current_kyiv_time() + timedelta(days=1) if scheduled else None
    return Database.add_post(user.id, _file(name), mode=mode, channel_id=CHANNEL, description=description,
                             scheduled_time=when)


def _texts(query=None, message=None, ctx=None):
    texts = []
    if query is not None:
        texts += [p for kind, p, _ in query.log if kind in ('edit', 'edit_caption')]
        texts += [t for _, t, _ in query.message.sent]
    if message is not None:
        texts += [t for _, t, _ in message.sent]
    if ctx is not None:
        texts += [kw.get('text') or kw.get('caption') for _, kw in ctx.bot.calls]
    return [t for t in texts if isinstance(t, str)]


def _assert_ok(texts):
    assert texts, "the bot sent nothing"
    for t in texts:
        assert "Something went wrong" not in t
        assert "Error" not in t, t


# --- the checker itself ------------------------------------------------------------------


@pytest.mark.parametrize("text", [
    "<b>bold</b> <i>it</i> <code>x</code> <pre>y</pre> <a href=\"https://t.me\">l</a>",
    "a &lt; b &amp;&amp; c &gt; d &#39; &quot;",
    "<span class=\"tg-spoiler\">s</span> <tg-spoiler>t</tg-spoiler> <blockquote>q</blockquote>",
    "plain text",
])
def test_checker_accepts_telegram_html(text):
    check_telegram_html(text)


@pytest.mark.parametrize("text", [
    "<b>unclosed", "<b><i>crossed</b></i>", "</b>", "<div>x</div>", "<br/>", "a < b", "a > b",
    "Tom & Jerry", "<a>no href</a>", "<span>x</span>", "&nbsp;",
])
def test_checker_rejects_what_telegram_rejects(text):
    with pytest.raises(BadRequest):
        check_telegram_html(text)


def test_checker_runs_on_the_fakes():
    ctx = FakeContext()
    with pytest.raises(BadRequest):
        run(ctx.bot.send_message(chat_id=1, text="a < b", parse_mode='HTML'))


# --- channels -----------------------------------------------------------------------------


@pytest.mark.parametrize("data", [
    "channels_list", "channels_remove", f"remove_channel_{CHANNEL}", "channels_signatures",
    f"channels_sig_{CHANNEL}", "main_channels", "stats_channels", f"stats_channel_{CHANNEL}",
    "mode1_channel_" + CHANNEL, "mode2_channel_" + CHANNEL, "mode3_channel_" + CHANNEL,
    "main_preview", f"preview_channel_{CHANNEL}", "preview_channel_all", "editposts_menu",
    f"editposts_channel_{CHANNEL}", f"edit_mode2_{CHANNEL}",
])
def test_channel_screens_escape_the_channel_name(user, data):
    _post(user)
    query = run(press(user, data, FakeContext(scheduler=RecordingScheduler())))
    texts = _texts(query)
    _assert_ok(texts)


def test_channel_list_shows_the_name_escaped(user):
    query = run(press(user, "channels_list", FakeContext()))
    assert html.escape(NASTY) in query.last_text()


def test_channels_command(user):
    from bot.handlers import channels_handler
    msg = run(run_command(channels_handler, user, FakeContext()))
    assert html.escape(NASTY) in msg.texts()[-1]


def test_signature_saved_message_escapes_the_signature(user):
    run(press(user, f"channels_sig_{CHANNEL}", FakeContext()))
    msg = run(send_text(user, "Join <us> & *friends*", FakeContext()))
    assert html.escape("Join <us> & *friends*") in msg.texts()[-1]
    query = run(press(user, f"channels_sig_{CHANNEL}", FakeContext()))
    assert html.escape("Join <us> & *friends*") in query.last_text()


def test_remove_channel_confirmation_and_result(user):
    query = run(press(user, f"remove_channel_confirm_{CHANNEL}", FakeContext(scheduler=RecordingScheduler())))
    assert html.escape(NASTY) in query.last_text()
    assert "removed" in query.last_text()


# --- editing ------------------------------------------------------------------------------


def test_edit_post_screens_escape_caption_and_name(user):
    post_id = _post(user)
    ctx = FakeContext(scheduler=RecordingScheduler())
    for data in (f"editposts_channel_{CHANNEL}", "editposts_nav_0", f"editposts_caption_{post_id}",
                 f"editposts_media_{post_id}", f"editposts_schedule_{post_id}",
                 f"editposts_schedcustom_{post_id}", f"editposts_delete_{post_id}",
                 f"edit_post_{post_id}", f"edit_schedule_{post_id}", f"edit_description_{post_id}"):
        query = run(press(user, data, ctx))
        texts = _texts(query)
        _assert_ok(texts)
    query = run(press(user, f"edit_post_{post_id}", ctx))
    assert html.escape(CAPTION) in query.last_text()
    assert html.escape(NASTY) in query.last_text()


def test_new_caption_confirmation_escapes_the_caption(user):
    post_id = _post(user)
    ctx = FakeContext(scheduler=RecordingScheduler())
    run(press(user, f"editposts_caption_{post_id}", ctx))
    msg = run(send_text(user, "<new> & *caption*", ctx))
    _assert_ok(msg.texts())
    assert Database.get_post_by_id(post_id)['description'] == "<new> & *caption*"


def test_preview_command_and_caption_edit_flow(user):
    from bot.handlers import preview_handler
    post_id = _post(user, scheduled=False)
    msg = run(run_command(preview_handler, user, FakeContext()))
    _assert_ok(msg.texts())
    query = run(press(user, f"edit_caption_{post_id}", FakeContext()))
    _assert_ok(_texts(query))
    msg = run(send_text(user, "x < y", FakeContext()))
    assert html.escape("x < y") in msg.texts()[-1]


def test_edit_captions_flow(user):
    from bot.handlers import edit_captions_handler
    _post(user)
    ctx = FakeContext()
    msg = run(run_command(edit_captions_handler, user, ctx))
    _assert_ok(msg.texts())
    query = run(press(user, f"edit_captions_channel_{CHANNEL}", ctx))
    texts = _texts(query)
    _assert_ok(texts)
    assert html.escape(CAPTION) in texts[-1]


def test_delete_all_captions_screen(user):
    from bot.handlers import delete_all_captions_handler
    _post(user)
    msg = run(run_command(delete_all_captions_handler, user, FakeContext()))
    _assert_ok(msg.texts())


def test_description_and_time_edit_confirmations(user):
    post_id = _post(user)
    Database.update_user_session(user.id, BotStates.WAITING_DESCRIPTION_INPUT, {'editing_post_id': post_id})
    msg = run(send_text(user, "<desc> & more", FakeContext()))
    assert html.escape("<desc> & more") in msg.texts()[-1]
    assert html.escape(NASTY) in msg.texts()[-1]

    Database.update_user_session(user.id, BotStates.WAITING_DATE_INPUT, {'editing_post_id': post_id})
    when = (get_current_kyiv_time() + timedelta(days=2)).strftime("%Y-%m-%d") + " 12:00"
    msg = run(send_text(user, when, FakeContext(scheduler=RecordingScheduler())))
    _assert_ok(msg.texts())


def test_caption_too_long_message_is_html(user):
    post_id = _post(user)
    Database.update_user_session(user.id, BotStates.WAITING_DESCRIPTION_INPUT, {'editing_post_id': post_id})
    msg = run(send_text(user, "x" * 1100, FakeContext()))
    kind, text, kwargs = msg.sent[-1]
    assert "<b>Caption too long!</b>" in text and kwargs['parse_mode'] == 'HTML'


# --- uploads --------------------------------------------------------------------------------


def test_mode2_upload_confirmation_escapes_the_caption(user):
    from handler_helpers import FakeMessage, FakeUpdate
    from bot.handlers import media_handler
    Database.update_user_session(user.id, BotStates.MODE2_PHOTOS, {'selected_channel_id': CHANNEL})

    class _File:
        async def download_to_drive(self, path):
            with open(path, "wb") as f:
                f.write(b"x")

        async def download_as_bytearray(self):
            return bytearray(b"x")

    class _Photo:
        file_id = "p1"
        file_size = 1

        async def get_file(self):
            return _File()

    ctx = FakeContext()

    async def get_file(file_id):
        return _File()
    ctx.bot.get_file = get_file
    message = FakeMessage(user=user, caption=CAPTION, photo=[_Photo()])
    run(media_handler(FakeUpdate(user, message=message), ctx))
    _assert_ok(message.texts())
    assert html.escape(CAPTION) in message.texts()[-1]


def test_recover_captions_notice_is_html(user):
    from bot.caption_recovery import handle_recover_captions_command
    msg = run(run_command(handle_recover_captions_command, user, FakeContext()))
    kind, text, kwargs = msg.sent[-1]
    assert kwargs['parse_mode'] == 'HTML'
    assert "/recover_interactive" in text and "\\_" not in text


# --- misc: retry, backups, settings, queue ---------------------------------------------------


def test_retry_screens_escape_the_channel_name(user):
    from bot.handlers import retry_handler
    for name in ("a.jpg", "b.jpg"):
        Database.mark_post_as_failed(_post(user, name=name), "boom <x>")
    Database.add_user_channel(user.id, "-1002", "Other & co")
    Database.mark_post_as_failed(Database.add_post(user.id, _file("c.jpg"), mode=1, channel_id="-1002"), "e")
    msg = run(run_command(retry_handler, user, FakeContext()))
    assert html.escape(NASTY) in msg.texts()[-1]
    ctx = FakeContext(scheduler=RecordingScheduler())
    for data in ("retry_by_channel", f"retry_channel_{CHANNEL}"):
        query = run(press(user, data, ctx))
        _assert_ok(_texts(query))
    assert html.escape(NASTY) in query.last_text()


def test_backup_screens_escape_the_backup_name(user):
    from bot.handlers import backup_handler, restore_handler
    _post(user)
    name = "<my> & *backup* _1_"
    ctx = FakeContext(scheduler=RecordingScheduler())
    msg = run(run_command(backup_handler, user, ctx))
    _assert_ok(msg.texts())
    Database.update_user_session(user.id, BotStates.WAITING_BACKUP_NAME)
    msg = run(send_text(user, name, ctx))
    assert html.escape(name) in msg.texts()[-1]
    backup_id = Database.get_user_backups(user.id)[0]['id']
    for data in (f"backup_open_{backup_id}", f"backup_rm_{backup_id}", f"restore_pick_{backup_id}",
                 f"restore_run_add_{backup_id}"):
        query = run(press(user, data, ctx))
        _assert_ok(_texts(query))
        assert html.escape(name) in query.last_text()
    msg = run(run_command(restore_handler, user, ctx))
    _assert_ok(msg.texts())
    query = run(press(user, f"backup_rmok_{backup_id}", ctx))
    assert html.escape(name) in query.last_text()


def test_settings_and_queue_screens(user):
    from bot.handlers import clearqueue_handler, reset_handler, settings_handler
    _post(user, scheduled=False)
    ctx = FakeContext(scheduler=RecordingScheduler())
    for handler in (settings_handler, clearqueue_handler, reset_handler):
        msg = run(run_command(handler, user, ctx))
        _assert_ok(msg.texts())
    for data in ("settings_toggle_reminder", "settings_notify_cycle", "clearqueue_confirm", "upload_discard"):
        _assert_ok(_texts(run(press(user, data, ctx))))


# --- publisher notices (bot/scheduler.py) ------------------------------------------------------


def _publisher():
    from publisher_fakes import publisher
    return publisher()


def _notices(p):
    sent = [(text, kwargs) for _, text, kwargs in p.bot.messages]
    for text, kwargs in sent:
        assert kwargs.get('parse_mode') == 'HTML'
        check_telegram_html(text)
    return [text for text, _ in sent]


def test_failure_notices_escape_error_text_and_paths():
    p = _publisher()
    asyncio.run(p._notify_post_failure(7, 1, {'error_type': 'bad_request', 'error_message': "Bad <tag> & *x*",
                                              'solution': "Fix a < b"}))
    asyncio.run(p._notify_file_error(7, 1, "/data/uploads/user_1/a_<b>.jpg"))
    asyncio.run(p._notify_unexpected_error(7, 1, "boom <x> & _y_"))
    texts = _notices(p)
    assert len(texts) == 3
    assert html.escape("Bad <tag> & *x*") in texts[0] and "<b>Post #7 Failed to Publish</b>" in texts[0]
    assert html.escape("/data/uploads/user_1/a_<b>.jpg") in texts[1]
    assert html.escape("boom <x> & _y_") in texts[2]


def test_digest_and_reminder_are_html():
    from publisher_fakes import insert_post
    Database.set_notify_mode(1, "digest")
    insert_post(status="failed")
    Database.update_reminder_settings(1, enabled=True, threshold=5)
    p = _publisher()
    asyncio.run(p._send_daily_digests())
    asyncio.run(p._check_and_send_reminders())
    texts = _notices(p)
    assert any("<b>Daily posting digest</b>" in t for t in texts)
    assert any("<b>Low Post Alert!</b>" in t for t in texts)
