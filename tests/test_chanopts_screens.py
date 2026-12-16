"""The bot's screens for channel options (Quick win 4, Bigger feature 4) and for
editing a published post's caption (Bigger feature 6)."""

import json
import os

import pytest
from editing_html_check import install
from handler_helpers import FakeContext, FakeUser, press, run, send_text
from telegram import MessageEntity
from telegram.error import BadRequest, Forbidden

from bot import channel_options as co
from bot.database import Database
from bot.handlers.channels import show_edit_post_details
from bot.states import BotStates
from config import UPLOADS_DIR

CHANNEL = "-1001234567890"
NAME = "News <&> *_x"


@pytest.fixture(autouse=True)
def html_checked(monkeypatch):
    install(monkeypatch)


@pytest.fixture
def user():
    u = FakeUser()
    Database.add_user_channel(u.id, CHANNEL, NAME)
    return u


_n = iter(range(10_000))


def _file():
    os.makedirs(UPLOADS_DIR, exist_ok=True)
    path = os.path.join(UPLOADS_DIR, f"co{next(_n)}.jpg")
    with open(path, "wb") as f:
        f.write(b"x")
    return path


def _post(user, caption="hello", status="pending", media_type="photo", **cols):
    post_id = Database.add_post(user.id, _file(), media_type=media_type, mode=2, channel_id=CHANNEL,
                                description=caption)
    sets = {"status": status, **cols}
    conn = Database.get_connection()
    conn.execute(f"UPDATE posts SET {', '.join(f'{k} = ?' for k in sets)} WHERE id = ?", (*sets.values(), post_id))
    conn.commit()
    conn.close()
    return post_id


def _published(user, caption="hello", message_ids=(77,), **cols):
    post_id = _post(user, caption, status="posted", **cols)
    Database.save_published_message(post_id, int(CHANNEL), list(message_ids))
    return post_id


def _buttons(query):
    for kind, _payload, kwargs in reversed(query.log):
        if kind == "edit" and kwargs.get("reply_markup"):
            return [b for row in kwargs["reply_markup"].inline_keyboard for b in row]
    return []


def _datas(query):
    return [b.callback_data for b in _buttons(query)]


# --- channel options screen ---------------------------------------------------------------


def test_channel_menu_offers_publishing_options(user):
    query = run(press(user, "main_channels"))
    assert "chopt_list" in _datas(query)
    query = run(press(user, "chopt_list"))
    assert f"chopt_{CHANNEL}" in _datas(query)


def test_options_screen_shows_the_defaults_with_the_name_escaped(user):
    query = run(press(user, f"chopt_{CHANNEL}"))
    text = query.last_text()
    assert "News &lt;&amp;&gt; *_x" in text
    assert "Silent:</b> off" in text and "Pin:</b> off" in text and "Auto-delete:</b> never" in text
    assert {f"chopt_tog_silent_{CHANNEL}", f"chopt_tog_protect_{CHANNEL}", f"chopt_tog_spoiler_{CHANNEL}",
            f"chopt_tog_above_{CHANNEL}", f"chopt_pin_{CHANNEL}", f"chopt_del_{CHANNEL}"} <= set(_datas(query))


@pytest.mark.parametrize("code, key", [("silent", "silent"), ("protect", "protect"), ("spoiler", "spoiler"),
                                       ("above", "caption_above")])
def test_toggles_switch_on_and_off(user, code, key):
    query = run(press(user, f"chopt_tog_{code}_{CHANNEL}"))
    assert co.get_channel_options(user.id, CHANNEL)[key] is True
    assert any(b.text.endswith(": on") for b in _buttons(query))
    run(press(user, f"chopt_tog_{code}_{CHANNEL}"))
    assert co.get_channel_options(user.id, CHANNEL)[key] is False


def test_pin_cycles_through_its_modes(user):
    seen = []
    for _ in range(3):
        run(press(user, f"chopt_pin_{CHANNEL}"))
        seen.append(co.get_channel_options(user.id, CHANNEL)["pin"])
    assert seen == ["silent", "notify", "off"]


def test_auto_delete_picker_sets_and_clears_the_delay(user):
    query = run(press(user, f"chopt_del_{CHANNEL}"))
    assert "48 hours" in query.last_text()
    datas = _datas(query)
    assert f"chopt_dset_360_{CHANNEL}" in datas and f"chopt_dset_10080_{CHANNEL}" in datas
    assert f"chopt_dcus_{CHANNEL}" in datas and f"chopt_{CHANNEL}" in datas
    run(press(user, f"chopt_dset_360_{CHANNEL}"))
    assert co.get_channel_options(user.id, CHANNEL)["delete_after"] == 360
    query = run(press(user, f"chopt_dset_0_{CHANNEL}"))
    assert co.get_channel_options(user.id, CHANNEL)["delete_after"] is None
    assert "Auto-delete:</b> never" in query.last_text()


def test_custom_delay_is_typed(user):
    run(press(user, f"chopt_dcus_{CHANNEL}"))
    assert Database.get_user_session(user.id)[0] == BotStates.WAITING_AUTODELETE_CUSTOM
    message = run(send_text(user, "soon", FakeContext()))
    assert "couldn't read" in message.texts()[-1]
    assert Database.get_user_session(user.id)[0] == BotStates.WAITING_AUTODELETE_CUSTOM
    message = run(send_text(user, "31d", FakeContext()))
    assert "couldn't read" in message.texts()[-1]
    message = run(send_text(user, "3d 12h", FakeContext()))
    assert co.get_channel_options(user.id, CHANNEL)["delete_after"] == 84 * 60
    assert "after 3 d 12 h" in message.texts()[-1] and "48 hours" in message.texts()[-1]
    assert Database.get_user_session(user.id)[0] == BotStates.IDLE


def test_short_custom_delay_has_no_48_hour_note(user):
    run(press(user, f"chopt_dcus_{CHANNEL}"))
    message = run(send_text(user, "90m", FakeContext()))
    assert co.get_channel_options(user.id, CHANNEL)["delete_after"] == 90
    assert "48 hours" not in message.texts()[-1]


def test_someone_elses_channel_is_refused():
    stranger = FakeUser(user_id=99)
    Database.add_user_channel(42, CHANNEL, NAME)
    for data in (f"chopt_{CHANNEL}", f"chopt_tog_silent_{CHANNEL}", f"chopt_pin_{CHANNEL}",
                 f"chopt_dset_60_{CHANNEL}"):
        query = run(press(stranger, data))
        assert "don't have access" in query.last_text()
    assert co.get_channel_options(42, CHANNEL) == co.CHANNEL_DEFAULTS


# --- a post's own options -------------------------------------------------------------------


def test_edit_post_view_has_an_options_button(user):
    from handler_helpers import FakeCallbackQuery
    post_id = _post(user)
    query = FakeCallbackQuery("x", user)
    run(show_edit_post_details(query, user, Database.get_post_by_id(post_id), 0, 1, NAME))
    assert f"postopt_{post_id}" in _datas(query)


def test_post_options_cycle_and_fall_back_to_the_channel(user):
    co.set_channel_option(user.id, CHANNEL, "delete_after", 60)
    post_id = _post(user)
    query = run(press(user, f"postopt_{post_id}"))
    text = query.last_text()
    assert "Spoiler blur:</b> channel default (off)" in text
    assert "Auto-delete:</b> channel default (after 1 h)" in text

    for expected in (True, False, None):
        run(press(user, f"postopt_spo_{post_id}"))
        assert co.get_post_overrides(post_id)["spoiler"] is expected
    for expected in ("off", "silent", "notify", None):
        run(press(user, f"postopt_pin_{post_id}"))
        assert co.get_post_overrides(post_id)["pin"] == expected

    query = run(press(user, f"postopt_del_{post_id}"))
    assert f"postopt_dset_def_{post_id}" in _datas(query)
    run(press(user, f"postopt_dset_0_{post_id}"))
    assert co.get_post_overrides(post_id)["delete_after"] == 0
    query = run(press(user, f"postopt_{post_id}"))
    assert "Auto-delete:</b> never" in query.last_text()
    run(press(user, f"postopt_dset_def_{post_id}"))
    assert co.get_post_overrides(post_id)["delete_after"] is None


def test_post_custom_delay(user):
    post_id = _post(user)
    run(press(user, f"postopt_dcus_{post_id}"))
    message = run(send_text(user, "2h", FakeContext()))
    assert co.get_post_overrides(post_id)["delete_after"] == 120
    markup = message.sent[-1][2]["reply_markup"]
    assert markup.inline_keyboard[0][0].callback_data == f"postopt_{post_id}"


def test_post_options_only_for_a_queued_post_of_the_user(user):
    posted = _post(user, status="posted")
    query = run(press(user, f"postopt_pin_{posted}"))
    assert "already been published" in query.alert()
    assert co.get_post_overrides(posted)["pin"] is None
    other = _post(user)
    query = run(press(FakeUser(user_id=99), f"postopt_pin_{other}"))
    assert "access denied" in query.alert()
    assert co.get_post_overrides(other)["pin"] is None


# --- published posts: list, view, edit caption ---------------------------------------------


def test_channel_stats_link_to_published_posts(user):
    _published(user)
    query = run(press(user, f"stats_channel_{CHANNEL}"))
    assert f"publist_{CHANNEL}" in _datas(query)


def test_published_list_and_view(user):
    post_id = _published(user, caption="Look <here>")
    _post(user, caption="queued")
    query = run(press(user, f"publist_{CHANNEL}"))
    assert _datas(query)[0] == f"pubview_{post_id}"
    assert len(_datas(query)) == 2  # the post and Back
    query = run(press(user, f"pubview_{post_id}"))
    assert "Look &lt;here&gt;" in query.last_text()
    buttons = _buttons(query)
    assert buttons[0].callback_data == f"pubedit_{post_id}"
    assert buttons[1].url == "https://t.me/c/1234567890/77"


def test_post_published_without_a_message_id_cannot_be_edited(user):
    post_id = _post(user, status="posted")
    query = run(press(user, f"pubview_{post_id}"))
    assert "older version" in query.last_text()
    assert f"pubedit_{post_id}" not in _datas(query)
    query = run(press(user, f"pubedit_{post_id}"))
    assert "older version" in query.alert()


def test_edit_caption_of_a_published_post(user):
    Database.set_channel_signature(user.id, CHANNEL, "— @news")
    post_id = _published(user, caption="old")
    query = run(press(user, f"pubedit_{post_id}"))
    assert "New caption for published post" in query.message.texts()[-1]
    assert Database.get_user_session(user.id)[0] == BotStates.EDIT_PUBLISHED_CAPTION

    ctx = FakeContext()
    bold = MessageEntity(type="bold", offset=0, length=3)
    message = run(send_text(user, "New text", ctx, entities=[bold]))
    [call] = ctx.bot.sent("edit_message_caption")
    assert call["chat_id"] == int(CHANNEL) and call["message_id"] == 77
    assert call["caption"] == "New text\n\n— @news"
    assert [(e.type, e.offset, e.length) for e in call["caption_entities"]] == [("bold", 0, 3)]
    assert "show_caption_above_media" not in call
    stored = Database.get_post_by_id(post_id)
    assert stored["description"] == "New text"
    assert json.loads(stored["caption_entities"])[0]["type"] == "bold"
    assert "now has the new caption" in message.texts()[-1]
    assert "https://t.me/c/1234567890/77" in message.texts()[-1]
    assert Database.get_user_session(user.id)[0] == BotStates.IDLE


def test_edit_keeps_caption_above_media(user):
    co.set_channel_option(user.id, CHANNEL, "caption_above", True)
    post_id = _published(user)
    run(press(user, f"pubedit_{post_id}"))
    ctx = FakeContext()
    run(send_text(user, "x", ctx))
    [call] = ctx.bot.sent("edit_message_caption")
    assert call.get("show_caption_above_media") is (True if co.EDIT_CAPTION_ABOVE_SUPPORTED else None)


def test_dash_removes_the_caption(user):
    post_id = _published(user, caption="old")
    run(press(user, f"pubedit_{post_id}"))
    ctx = FakeContext()
    run(send_text(user, "-", ctx))
    [call] = ctx.bot.sent("edit_message_caption")
    assert call["caption"] == "" and call["caption_entities"] is None
    assert Database.get_post_by_id(post_id)["description"] is None


def test_album_caption_is_edited_on_its_first_message(user):
    post_id = _published(user, media_type="album", message_ids=(80, 81, 82))
    run(press(user, f"pubedit_{post_id}"))
    ctx = FakeContext()
    run(send_text(user, "Album", ctx))
    assert ctx.bot.sent("edit_message_caption")[0]["message_id"] == 80


def test_text_post_is_edited_as_text(user):
    post_id = _published(user, media_type="text", caption="old text")
    run(press(user, f"pubedit_{post_id}"))
    ctx = FakeContext()
    run(send_text(user, "new text", ctx))
    [call] = ctx.bot.sent("edit_message_text")
    assert call["text"] == "new text" and call["message_id"] == 77
    assert ctx.bot.sent("edit_message_caption") == []


def test_not_modified_is_not_an_error(user):
    post_id = _published(user, caption="same")
    run(press(user, f"pubedit_{post_id}"))
    ctx = FakeContext()
    ctx.bot.fail_with["edit_message_caption"] = BadRequest("Message is not modified: specified new message "
                                                           "content and reply markup are exactly the same")
    message = run(send_text(user, "same", ctx))
    assert "already had this caption" in message.texts()[-1]
    assert Database.get_user_session(user.id)[0] == BotStates.IDLE


@pytest.mark.parametrize("error, words, keeps_waiting", [
    (BadRequest("Message to edit not found"), "no longer in the channel", False),
    (BadRequest("Message can't be edited"), "no longer lets the bot edit", False),
    (Forbidden("Forbidden: bot is not a member of the channel chat"), "can't edit posts in this channel", False),
    (BadRequest("Message caption is too long"), "too long", True),
    (BadRequest("Something <odd>"), "Telegram refused the edit: Something &lt;odd&gt;", False),
])
def test_telegram_refusals_are_explained(user, error, words, keeps_waiting):
    post_id = _published(user, caption="old")
    run(press(user, f"pubedit_{post_id}"))
    ctx = FakeContext()
    ctx.bot.fail_with["edit_message_caption"] = error
    message = run(send_text(user, "new", ctx))
    assert words in message.texts()[-1].replace("&#x27;", "'")
    assert Database.get_post_by_id(post_id)["description"] == "old"
    state = Database.get_user_session(user.id)[0]
    assert state == (BotStates.EDIT_PUBLISHED_CAPTION if keeps_waiting else BotStates.IDLE)


def test_too_long_caption_is_refused_before_telegram(user):
    post_id = _published(user)
    run(press(user, f"pubedit_{post_id}"))
    ctx = FakeContext()
    message = run(send_text(user, "x" * 1025, ctx))
    assert "limit is 1024" in message.texts()[-1]
    assert ctx.bot.calls == []


def test_only_the_owners_published_post(user):
    post_id = _published(user)
    query = run(press(FakeUser(user_id=99), f"pubedit_{post_id}"))
    assert "not found" in query.alert()
    queued = _post(user)
    query = run(press(user, f"pubedit_{queued}"))
    assert "hasn't been published" in query.alert()


def test_post_deleted_while_waiting_for_the_caption(user):
    post_id = _published(user)
    run(press(user, f"pubedit_{post_id}"))
    conn = Database.get_connection()
    conn.execute("UPDATE posts SET status = 'deleted' WHERE id = ?", (post_id,))
    conn.commit()
    conn.close()
    ctx = FakeContext()
    message = run(send_text(user, "new", ctx))
    assert "not found" in message.texts()[-1]
    assert ctx.bot.calls == []
    assert Database.get_user_session(user.id)[0] == BotStates.IDLE
