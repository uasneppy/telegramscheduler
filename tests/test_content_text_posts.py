"""Text-only posts: queued from an upload mode, previewed, kept out of file-only code paths."""

import json
import os
import shutil
from datetime import timedelta

import pytest

from handler_helpers import FakeContext, FakeMessage, FakeUser, press, run, send_text

from bot.content import PreviewUnavailable, reply_with_post
from bot.database import Database, serialize_dt
from bot.handlers.common import post_text_error
from bot.utils import get_current_kyiv_time
from config import BotStates, UPLOADS_DIR

CHANNEL = "-1001"


class Entity:
    def __init__(self, type, offset, length):
        self.type, self.offset, self.length = type, offset, length
        self.url = self.user = self.language = self.custom_emoji_id = None


@pytest.fixture(autouse=True)
def empty_uploads_dir():
    shutil.rmtree(UPLOADS_DIR, ignore_errors=True)
    yield


def _start_mode(user, mode):
    Database.add_user_channel(user.id, CHANNEL, "Chan")
    run(press(user, f"mode{mode}_channel_{CHANNEL}", FakeContext()))


def _offer_button(message, action="save"):
    """The callback of the offer's Queue (save) or No (drop) button."""
    markup = message.sent[-1][2]["reply_markup"]
    (save, drop), = markup.inline_keyboard
    return (save if action == "save" else drop).callback_data


def _posts(user):
    return Database.get_pending_posts(user.id, unscheduled_only=True)


def _file(name="a.jpg"):
    os.makedirs(UPLOADS_DIR, exist_ok=True)
    path = os.path.join(UPLOADS_DIR, name)
    with open(path, "wb") as f:
        f.write(b"x")
    return path


# --- queuing ------------------------------------------------------------------------------

def test_text_in_bulk_mode_is_offered_then_queued_with_its_formatting():
    user = FakeUser()
    _start_mode(user, 1)

    message = run(send_text(user, "Big <news> today", entities=[Entity("bold", 0, 3)]))

    assert _posts(user) == []  # nothing is queued until the user says so
    offer_text, offer_kwargs = message.sent[-1][1], message.sent[-1][2]
    assert "text post" in offer_text and offer_kwargs["parse_mode"] == "HTML"
    assert "Chan" in offer_text

    query = run(press(user, _offer_button(message)))

    (post,) = _posts(user)
    row = Database.get_post_by_id(post["id"])
    assert row["media_type"] == "text" and row["file_path"] is None
    assert row["description"] == "Big <news> today"
    assert json.loads(row["caption_entities"])[0]["type"] == "bold"
    assert row["channel_id"] == CHANNEL and row["mode"] == 1
    assert "Text post queued" in query.last_text() and "&lt;news&gt;" in query.last_text()
    mode, session = Database.get_user_session(user.id)
    assert mode == BotStates.MODE1_PHOTOS and session["pending_text_posts"] == {}
    assert session["media_items"][-1]["media_type"] == "text"


def test_declined_text_is_not_queued():
    user = FakeUser()
    _start_mode(user, 2)

    message = run(send_text(user, "just chatting"))
    assert "caption a photo" in message.sent[-1][1]  # the With-captions hint stays
    query = run(press(user, _offer_button(message, "drop")))

    assert _posts(user) == []
    assert "Not queued" in query.last_text()
    assert not Database.get_user_session(user.id)[1].get("pending_text_posts")
    # A second press of the old offer's buttons does nothing
    late = run(press(user, _offer_button(message)))
    assert "no longer waiting" in late.alert()
    assert _posts(user) == []


def test_each_offer_queues_its_own_text_even_after_more_text_arrives():
    user = FakeUser()
    _start_mode(user, 1)
    first = run(send_text(user, "first words"))
    second = run(send_text(user, "second words"))

    run(press(user, _offer_button(first)))
    assert [p["description"] for p in _posts(user)] == ["first words"]
    # The first offer's button can't be used twice
    assert "no longer waiting" in run(press(user, _offer_button(first))).alert()

    run(press(user, _offer_button(second, "drop")))
    assert [p["description"] for p in _posts(user)] == ["first words"]


def test_a_button_from_an_older_upload_does_not_queue_new_text():
    user = FakeUser()
    _start_mode(user, 1)
    old = run(send_text(user, "old words"))
    run(press(user, _offer_button(old, "drop")))
    run(send_text(user, "new words"))

    assert "no longer waiting" in run(press(user, _offer_button(old))).alert()
    assert "no longer waiting" in run(press(user, "txp_save")).alert()  # a button from before tokens
    assert _posts(user) == []


def test_text_over_4096_characters_is_refused():
    user = FakeUser()
    _start_mode(user, 1)

    message = run(send_text(user, "x" * 4097))

    assert "4096" in message.sent[-1][1]
    assert not Database.get_user_session(user.id)[1].get("pending_text_posts")


def test_long_text_up_to_4096_is_accepted():
    user = FakeUser()
    _start_mode(user, 1)
    message = run(send_text(user, "y" * 3000))
    run(press(user, _offer_button(message)))
    assert Database.get_post_by_id(_posts(user)[0]["id"])["description"] == "y" * 3000


def test_text_after_an_album_still_becomes_the_album_caption():
    user = FakeUser()
    _start_mode(user, 2)
    album = Database.add_post(user.id, _file(), media_type="album", mode=2, channel_id=CHANNEL,
                              media_bundle_json=json.dumps([{"file_path": _file("b.jpg"), "media_type": "photo"}] * 2))
    mode, session = Database.get_user_session(user.id)
    session["pending_album_post_id"] = album
    Database.update_user_session(user.id, mode, session)

    run(send_text(user, "Album caption"))

    assert Database.get_post_by_id(album)["description"] == "Album caption"
    assert not any(p["media_type"] == "text" for p in _posts(user))


def test_post_text_error_rules():
    text_post = {"media_type": "text"}
    assert post_text_error(text_post, "") and "needs its text" in post_text_error(text_post, "  ")
    assert post_text_error(text_post, "z" * 4096) is None
    assert "4096" in post_text_error(text_post, "z" * 4097)
    assert "1024" in post_text_error({"media_type": "photo"}, "z" * 1025)
    assert post_text_error({"media_type": "photo"}, "") is None


# --- previews -----------------------------------------------------------------------------

def test_preview_of_a_text_post_is_a_message_with_its_entities_and_buttons():
    post = {"media_type": "text", "description": "Hello",
            "buttons_json": json.dumps([[{"text": "Site", "url": "https://example.com"}]])}
    message = FakeMessage(user=FakeUser())

    run(reply_with_post(message, post, caption="Hello", header="<b>Post 1</b>", parse_mode="HTML"))

    kinds = [kind for kind, _, _ in message.sent]
    assert kinds == ["text", "text"]
    # the header is the caller's (HTML); the post itself goes as Telegram text with its entities
    assert message.sent[0][1] == "<b>Post 1</b>" and message.sent[0][2]["parse_mode"] == "HTML"
    assert message.sent[1][1] == "Hello" and "parse_mode" not in message.sent[1][2]
    markup = message.sent[1][2]["reply_markup"]
    assert markup.inline_keyboard[0][0].url == "https://example.com"


def test_preview_of_a_file_post_uses_its_file_id_and_falls_back_to_the_file():
    from telegram.error import BadRequest

    class Message(FakeMessage):
        def __init__(self, refuse):
            super().__init__(user=FakeUser())
            self.refuse, self.photos = refuse, []

        async def reply_photo(self, photo=None, caption=None, **kwargs):
            if self.refuse and isinstance(photo, str):
                raise BadRequest("Wrong file identifier/http url specified")
            self.photos.append(photo)
            return await super().reply_photo(photo=photo, caption=caption, **kwargs)

    path = _file()
    post = {"media_type": "photo", "file_path": path, "file_id": "AgAD-id", "description": "c"}

    by_id = Message(refuse=False)
    run(reply_with_post(by_id, post, caption="c"))
    assert by_id.photos == ["AgAD-id"]

    fallback = Message(refuse=True)
    run(reply_with_post(fallback, post, caption="c"))
    assert len(fallback.photos) == 1 and not isinstance(fallback.photos[0], str)

    with pytest.raises(PreviewUnavailable):
        run(reply_with_post(Message(refuse=False), {"media_type": "photo", "file_path": None}))


def test_editposts_preview_of_a_text_post():
    user = FakeUser()
    Database.add_user_channel(user.id, CHANNEL, "Chan")
    post_id = Database.add_post(user.id, None, media_type="text", description="Plain words", mode=1,
                                channel_id=CHANNEL,
                                scheduled_time=get_current_kyiv_time() + timedelta(hours=2))
    from bot.handlers.editing import send_post_preview_to_user
    from handler_helpers import FakeCallbackQuery

    query = FakeCallbackQuery("preview", user)
    run(send_post_preview_to_user(query, post_id, user.id))

    assert query.message.texts() == ["🔍 Preview", "Plain words"]
    assert query.alert() == "✅ Preview sent!"


# --- file-only code paths -----------------------------------------------------------------

def test_delete_all_captions_keeps_the_text_of_text_posts():
    user = FakeUser()
    Database.add_user_channel(user.id, CHANNEL, "Chan")
    text_id = Database.add_post(user.id, None, media_type="text", description="keep me", channel_id=CHANNEL)
    photo_id = Database.add_post(user.id, _file(), media_type="photo", description="drop me", channel_id=CHANNEL)

    assert Database.delete_all_captions(user.id) == 1

    assert Database.get_post_by_id(text_id)["description"] == "keep me"
    assert Database.get_post_by_id(photo_id)["description"] is None


def test_media_cleanup_skips_posts_without_a_file():
    from bot.utils import cleanup_old_media_files
    user = FakeUser()
    Database.add_user_channel(user.id, CHANNEL, "Chan")
    post_id = Database.add_post(user.id, None, media_type="text", description="t", channel_id=CHANNEL)
    conn = Database.get_connection()
    conn.execute("UPDATE posts SET status = 'posted', posted_at = ? WHERE id = ?",
                 (serialize_dt(get_current_kyiv_time() - timedelta(days=10)), post_id))
    conn.commit()
    conn.close()

    cleanup_old_media_files()

    conn = Database.get_connection()
    cleanup_date = conn.execute("SELECT cleanup_date FROM posts WHERE id = ?", (post_id,)).fetchone()[0]
    conn.close()
    assert cleanup_date is not None


def test_recover_interactive_lists_file_id_posts_and_skips_text_posts():
    from bot.caption_recovery import handle_recover_captions_interactive
    from handler_helpers import run_command
    user = FakeUser()
    Database.add_user_channel(user.id, CHANNEL, "Chan")
    Database.add_post(user.id, None, media_type="text", description="", channel_id=CHANNEL)
    big = Database.add_post(user.id, None, media_type="video", channel_id=CHANNEL, file_id="BAAD")

    message = run(run_command(handle_recover_captions_interactive, user))

    reply = message.texts()[-1]
    assert "Found 1 pending" in reply and f"post #{big}" in reply and "file on Telegram" in reply
