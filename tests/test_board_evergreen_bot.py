"""Reuse old posts in the bot: the channel settings screens, marking posts, and the
toggle under the "published" notice."""

import asyncio
import os
from datetime import timedelta

import pytest

from editing_html_check import install
from handler_helpers import FakeUser, press, run

from bot import evergreen
from bot.database import Database, serialize_dt
from bot.utils import get_current_kyiv_time
from publisher_fakes import CHANNEL, FakeBot, insert_post, publisher, raw
from publisher_fakes import media_file as _media_file

USER_ID = 42
NOW = get_current_kyiv_time()
_names = iter(range(10**6))


@pytest.fixture(autouse=True)
def html_checked(monkeypatch):
    install(monkeypatch)

    async def instant(seconds, *args, **kwargs):
        return None
    monkeypatch.setattr(asyncio, "sleep", instant)  # the publisher's pause before a send


def _published(days_ago=40, reuse=False, user_id=USER_ID, **cols):
    return insert_post(
        status="posted", posted_at=serialize_dt(NOW - timedelta(days=days_ago)), user_id=user_id,
        evergreen=1 if reuse else 0, file_path=_media_file(f"evg_bot_{next(_names)}.jpg"), **cols,
    )


def _buttons(query):
    markup = None
    for kind, _payload, kwargs in reversed(query.log):
        if kind == "edit":
            markup = kwargs.get("reply_markup")
            break
        if kind == "markup":
            markup = _payload
            break
    return {b.text: b.callback_data for row in markup.inline_keyboard for b in row}


def _setup_channel(name="Alpha"):
    Database.add_user_channel(USER_ID, CHANNEL, name)


def test_channels_menu_links_to_the_reuse_screen():
    _setup_channel()
    query = run(press(FakeUser(USER_ID), "main_channels"))
    assert _buttons(query)["♻️ Reuse old posts"] == "evg_menu"

    query = run(press(FakeUser(USER_ID), "evg_menu"))
    assert "Reuse old posts" in query.last_text()
    assert _buttons(query)["📺 Alpha"] == f"evg_ch_{CHANNEL}"


def test_channel_screen_shows_the_settings_and_counts_and_escapes_the_name():
    _setup_channel()
    _published(days_ago=40, reuse=True)
    _published(days_ago=5, reuse=True)
    Database.add_user_channel(USER_ID, CHANNEL, "<b>Tom & Jerry</b>")

    query = run(press(FakeUser(USER_ID), f"evg_ch_{CHANNEL}"))

    text = query.last_text()
    assert "&lt;b&gt;Tom &amp; Jerry&lt;/b&gt;" in text
    assert "Status: <b>Off</b>" in text
    assert "Marked for reuse: 2 (ready now: 1)" in text
    buttons = _buttons(query)
    assert buttons["▶️ Turn on"] == f"evg_tg_{CHANNEL}"
    assert buttons["• 3 •"] == f"evg_th_3_{CHANNEL}"
    assert buttons["• 30d •"] == f"evg_dy_30_{CHANNEL}"


def test_turning_on_and_picking_the_numbers_saves_them():
    _setup_channel()
    user = FakeUser(USER_ID)
    query = run(press(user, f"evg_tg_{CHANNEL}"))
    assert query.alert() == "Reuse turned on."
    assert "Status: <b>On</b>" in query.last_text()

    run(press(user, f"evg_th_10_{CHANNEL}"))
    query = run(press(user, f"evg_dy_90_{CHANNEL}"))
    assert evergreen.get_settings(USER_ID, CHANNEL) == {
        "enabled": True, "threshold": 10, "min_days": 90, "channel_name": "Alpha",
    }
    assert "• 90d •" in _buttons(query)

    # A value that is not offered (an old or forged button) changes nothing
    query = run(press(user, f"evg_th_4_{CHANNEL}"))
    assert query.alert() == "That button is out of date."
    assert evergreen.get_settings(USER_ID, CHANNEL)["threshold"] == 10


def test_someone_elses_channel_is_not_found():
    _setup_channel()
    stranger = FakeUser(7)
    for data in (f"evg_ch_{CHANNEL}", f"evg_tg_{CHANNEL}", f"evg_th_5_{CHANNEL}", f"evg_all_1_{CHANNEL}"):
        query = run(press(stranger, data))
        assert query.alert() == "Channel not found."
    assert evergreen.get_settings(USER_ID, CHANNEL)["enabled"] is False


def test_mark_all_and_unmark_all():
    _setup_channel()
    first, second = _published(), _published()
    recurring = _published(is_recurring=1, recurring_interval_hours=24)
    queued = insert_post(user_id=USER_ID)
    user = FakeUser(USER_ID)

    query = run(press(user, f"evg_all_1_{CHANNEL}"))
    assert query.alert() == "Marked 2 published posts for reuse."
    assert [raw(p, "evergreen")[0] for p in (first, second, recurring, queued)] == [1, 1, 0, 0]

    query = run(press(user, f"evg_all_0_{CHANNEL}"))
    assert query.alert() == "Unmarked 2 posts."
    assert [raw(p, "evergreen")[0] for p in (first, second)] == [0, 0]


def test_the_toggle_under_a_notice_marks_and_unmarks_one_post():
    _setup_channel()
    post_id = _published()
    user = FakeUser(USER_ID)

    query = run(press(user, f"evg_post_{post_id}"))
    assert raw(post_id, "evergreen") == (1,)
    assert query.alert() == f"Post #{post_id} will be reused when the queue runs low."
    assert _buttons(query) == {evergreen.REUSE_BUTTON_ON: f"evg_post_{post_id}"}

    query = run(press(user, f"evg_post_{post_id}"))
    assert raw(post_id, "evergreen") == (0,)
    assert _buttons(query) == {evergreen.REUSE_BUTTON_OFF: f"evg_post_{post_id}"}

    assert run(press(FakeUser(7), f"evg_post_{post_id}")).alert() == "Post not found."
    assert raw(post_id, "evergreen") == (0,)


def test_a_recurring_post_cannot_be_marked():
    _setup_channel()
    post_id = _published(is_recurring=1, recurring_interval_hours=24)
    query = run(press(FakeUser(USER_ID), f"evg_post_{post_id}"))
    assert query.alert() == "This post can't be reused."
    assert raw(post_id, "evergreen") == (0,)


def _publish_one(**cols):
    post_id = insert_post(NOW, user_id=USER_ID, **cols)
    bot = FakeBot()
    asyncio.run(publisher(bot)._post_to_channel(post_id))
    notices = [(text, kwargs) for chat, text, kwargs in bot.messages if chat == USER_ID]
    return post_id, notices


def test_the_published_notice_offers_the_toggle_only_where_reuse_is_on():
    _setup_channel()
    post_id, notices = _publish_one()
    (text, kwargs), = notices
    assert "successfully published" in text and _reuse_buttons(kwargs) == []

    evergreen.update_settings(USER_ID, CHANNEL, enabled=True)
    post_id, notices = _publish_one()
    (text, kwargs), = notices
    assert _reuse_buttons(kwargs) == [(evergreen.REUSE_BUTTON_OFF, f"evg_post_{post_id}")]
    # the other buttons on the notice (Edit caption) stay
    assert any(b.callback_data == f"pubedit_{post_id}" for row in kwargs["reply_markup"].inline_keyboard for b in row)

    _post_id, notices = _publish_one(is_recurring=1, recurring_interval_hours=24)
    assert all(_reuse_buttons(kwargs) == [] for _text, kwargs in notices)


def _reuse_buttons(kwargs):
    markup = kwargs.get("reply_markup")
    rows = markup.inline_keyboard if markup else []
    return [(b.text, b.callback_data) for row in rows for b in row if b.callback_data.startswith("evg_post_")]


def test_toggling_reuse_keeps_the_notice_s_other_buttons():
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    from bot.handlers.evergreen import _with_reuse_button
    edit = InlineKeyboardButton("✏️ Edit caption", callback_data="pubedit_5")
    old = InlineKeyboardMarkup([[edit], [InlineKeyboardButton(evergreen.REUSE_BUTTON_OFF, callback_data="evg_post_5")]])
    query = type("Q", (), {"message": type("M", (), {"reply_markup": old})()})()
    rows = _with_reuse_button(query, 5, True).inline_keyboard
    assert [[(b.text, b.callback_data) for b in row] for row in rows] == [
        [("✏️ Edit caption", "pubedit_5")], [(evergreen.REUSE_BUTTON_ON, "evg_post_5")]]


def test_a_reused_post_s_notice_shows_it_is_still_marked():
    _setup_channel()
    evergreen.update_settings(USER_ID, CHANNEL, enabled=True)
    post_id, notices = _publish_one(evergreen=1)
    (_text, kwargs), = notices
    assert _reuse_buttons(kwargs) == [(evergreen.REUSE_BUTTON_ON, f"evg_post_{post_id}")]
    assert os.path.exists(raw(post_id, "file_path")[0])
