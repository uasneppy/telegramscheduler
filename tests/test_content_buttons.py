"""Link buttons under posts: parsing, the bot's "Add buttons" flow, previews and the edit menu."""

import json
import os
import shutil

import pytest

from handler_helpers import FakeUser, press, run, send_text

from bot.content import (
    BUTTON_ROWS_MAX, BUTTON_TEXT_MAX, buttons_as_text, buttons_from_json, buttons_to_json, parse_buttons,
    post_send_markup,
)
from bot.database import Database
from config import BotStates, UPLOADS_DIR

CHANNEL = "-1001"


@pytest.fixture(autouse=True)
def empty_uploads_dir():
    shutil.rmtree(UPLOADS_DIR, ignore_errors=True)
    yield


def _file(name="a.jpg"):
    os.makedirs(UPLOADS_DIR, exist_ok=True)
    path = os.path.join(UPLOADS_DIR, name)
    with open(path, "wb") as f:
        f.write(b"x")
    return path


def _post(user, **cols):
    Database.add_user_channel(user.id, CHANNEL, "Chan")
    cols.setdefault("media_type", "photo")
    path = None if cols["media_type"] == "text" else _file()
    return Database.add_post(user.id, path, channel_id=CHANNEL, mode=1, **cols)


# --- parsing ------------------------------------------------------------------------------

def test_parse_buttons_rows_and_schemes():
    rows, error = parse_buttons(
        "Site - https://example.com\n\n"
        "Shop – http://shop.example.com/a?b=1 | Chat — tg://resolve?domain=somechannel\n"
        "A - B - https://x.example.org"
    )
    assert error is None
    assert rows == [
        [{"text": "Site", "url": "https://example.com"}],
        [{"text": "Shop", "url": "http://shop.example.com/a?b=1"},
         {"text": "Chat", "url": "tg://resolve?domain=somechannel"}],
        [{"text": "A - B", "url": "https://x.example.org"}],
    ]
    # stored JSON round-trips to the typed format
    assert buttons_from_json(buttons_to_json(rows)) == rows
    assert buttons_as_text(buttons_to_json(rows)).splitlines()[1] == (
        "Shop - http://shop.example.com/a?b=1 | Chat - tg://resolve?domain=somechannel")


@pytest.mark.parametrize("text, expected", [
    ("", "No buttons"),
    ("Just a label", "Line 1"),
    ("Bad - javascript:alert(1)", "https://, http:// or tg://"),
    ("Bad - ftp://example.com", "https://, http:// or tg://"),
    ("Bad - https://localhost", "no valid site name"),
    ("Ok - https://example.com\nBad - example.com", "Line 2"),
    ("x" * (BUTTON_TEXT_MAX + 1) + " - https://example.com", f"at most {BUTTON_TEXT_MAX}"),
    ("Long - https://example.com/" + "a" * 2048, "over 2048"),
    (" | ".join(f"B{i} - https://example.com" for i in range(4)), "at most 3 buttons"),
    ("\n".join(f"B{i} - https://example.com" for i in range(BUTTON_ROWS_MAX + 1)), f"At most {BUTTON_ROWS_MAX} rows"),
])
def test_parse_buttons_refuses_bad_input(text, expected):
    rows, error = parse_buttons(text)
    assert rows is None and expected in error


def test_buttons_from_json_drops_malformed_entries():
    assert buttons_from_json("not json") == []
    assert buttons_from_json(json.dumps([[{"text": "a"}], "x", [{"text": "b", "url": "https://e.com"}]])) == [
        [{"text": "b", "url": "https://e.com"}]]


def test_albums_are_published_without_buttons():
    stored = buttons_to_json([[{"text": "a", "url": "https://e.com"}]])
    assert post_send_markup({"media_type": "album", "buttons_json": stored}) is None
    markup = post_send_markup({"media_type": "photo", "buttons_json": stored})
    assert markup.inline_keyboard[0][0].url == "https://e.com"


# --- the bot flow -------------------------------------------------------------------------

def test_add_buttons_to_a_queued_post():
    user = FakeUser()
    post_id = _post(user)

    query = run(press(user, f"pbtn_set_{post_id}"))
    assert Database.get_user_session(user.id)[0] == BotStates.WAITING_POST_BUTTONS
    assert "Text - https://link" in query.last_text()

    message = run(send_text(user, "Site - https://example.com | Docs - https://docs.example.com\nShop - https://shop.example.com"))

    stored = json.loads(Database.get_post_by_id(post_id)["buttons_json"])
    assert [[b["text"] for b in row] for row in stored] == [["Site", "Docs"], ["Shop"]]
    reply, kwargs = message.sent[-1][1], message.sent[-1][2]
    assert "3 link buttons saved" in reply
    assert kwargs["reply_markup"].inline_keyboard[0][1].url == "https://docs.example.com"
    assert Database.get_user_session(user.id)[0] == BotStates.IDLE

    # The prompt shows the current buttons and offers to remove them
    query = run(press(user, f"pbtn_set_{post_id}"))
    assert "Site - https://example.com | Docs" in query.last_text()
    run(press(user, f"pbtn_clear_{post_id}"))
    assert Database.get_post_by_id(post_id)["buttons_json"] is None


def test_bad_buttons_keep_waiting():
    user = FakeUser()
    post_id = _post(user, media_type="text", description="hello")
    run(press(user, f"pbtn_set_{post_id}"))

    message = run(send_text(user, "Evil - javascript:alert(1)"))

    assert "https://, http:// or tg://" in message.sent[-1][1]
    assert message.sent[-1][2]["parse_mode"] == "HTML"
    assert Database.get_post_by_id(post_id)["buttons_json"] is None
    assert Database.get_user_session(user.id)[0] == BotStates.WAITING_POST_BUTTONS


def test_albums_cannot_get_buttons():
    user = FakeUser()
    bundle = json.dumps([{"file_path": _file("1.jpg"), "media_type": "photo"},
                         {"file_path": _file("2.jpg"), "media_type": "photo"}])
    post_id = _post(user, media_type="album", media_bundle_json=bundle)

    query = run(press(user, f"pbtn_set_{post_id}"))

    assert "doesn't allow link buttons under an album" in query.alert()
    assert Database.get_user_session(user.id)[0] != BotStates.WAITING_POST_BUTTONS


def test_other_users_post_is_refused():
    owner, other = FakeUser(1), FakeUser(2)
    post_id = _post(owner)
    query = run(press(other, f"pbtn_set_{post_id}"))
    assert "not found" in query.alert()


def test_edit_menu_offers_buttons_and_preview_shows_them():
    from bot.handlers.editing import send_post_preview_to_user
    from handler_helpers import FakeCallbackQuery
    user = FakeUser()
    post_id = _post(user, media_type="text", description="Read more below")
    conn = Database.get_connection()
    conn.execute("UPDATE posts SET buttons_json = ? WHERE id = ?",
                 (buttons_to_json([[{"text": "More", "url": "https://example.com/more"}]]), post_id))
    conn.commit()
    conn.close()

    query = FakeCallbackQuery("preview", user)
    run(send_post_preview_to_user(query, post_id, user.id))

    kind, text, kwargs = query.message.sent[-1]
    assert text == "Read more below"
    assert kwargs["reply_markup"].inline_keyboard[0][0].url == "https://example.com/more"

    from bot.handlers.editing import show_edit_post_details
    menu = FakeCallbackQuery("x", user)
    listed = {k: v for k, v in Database.get_post_by_id(post_id).items() if k != "buttons_json"}
    run(show_edit_post_details(menu, user, listed, 0, 1, "Chan"))
    kind, text, kwargs = menu.log[-1]
    labels = [b.text for row in kwargs["reply_markup"].inline_keyboard for b in row]
    assert "🔗 Buttons (1)" in labels and "🖼️ Replace Media" not in labels  # a text post has no media
    assert "Text:" in text


def test_preview_screen_offers_buttons_for_every_single_post():
    user = FakeUser()
    post_id = _post(user)  # a Bulk (mode 1) post: not in the With-captions edit menu
    query = run(press(user, f"preview_nav_channel_{CHANNEL}_0"))
    kwargs = next(kw for kind, _, kw in query.log if kind == "edit")
    rows = kwargs["reply_markup"].inline_keyboard
    assert any(b.callback_data == f"pbtn_set_{post_id}" and b.text == "🔗 Add buttons" for row in rows for b in row)
