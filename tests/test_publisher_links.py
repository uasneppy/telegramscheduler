"""Quick win 1: each published post keeps its channel message id(s) and chat id, and the
"published" notice links to the post."""

import asyncio
import json
from datetime import timedelta

from publisher_fakes import (
    CHANNEL,
    USER,
    FakeBot,
    album_columns,
    insert_post,
    publisher,
    raw,
    row,
)

from bot.database import Database, init_database
from bot.utils import get_current_kyiv_time, message_link


def _publish(post_id, bot=None):
    p = publisher(bot)
    asyncio.run(p._post_to_channel(post_id))
    return p


def test_message_link_for_private_public_and_other_chats():
    assert message_link(-1001234567890, 42) == "https://t.me/c/1234567890/42"
    assert message_link("-1001234567890", 42, username="alpha_news") == "https://t.me/alpha_news/42"
    assert message_link(-1001234567890, 42, username="") == "https://t.me/c/1234567890/42"
    # A basic group or a private chat has no message links
    assert message_link(-4242, 42) is None
    assert message_link(-1001234567890, None) is None


def test_single_post_stores_its_message_and_links_to_it():
    post_id = insert_post(get_current_kyiv_time())
    bot = FakeBot()

    _publish(post_id, bot)

    published = Database.get_published_message(post_id)
    assert published["chat_id"] == int(CHANNEL)
    assert published["message_ids"] == [published["message_id"]]
    assert row(post_id)["status"] == "posted"
    [notice] = bot.texts()
    assert f"https://t.me/c/1234567890/{published['message_id']}" in notice


def test_public_channel_notice_uses_the_username_link():
    post_id = insert_post(get_current_kyiv_time())
    bot = FakeBot(username="alpha_news")

    _publish(post_id, bot)

    message_id = Database.get_published_message(post_id)["message_id"]
    assert f"https://t.me/alpha_news/{message_id}" in bot.texts()[0]


def test_album_stores_every_message_id():
    post_id = insert_post(get_current_kyiv_time(), **album_columns(3))

    _publish(post_id)

    published = Database.get_published_message(post_id)
    assert len(published["message_ids"]) == 3
    assert published["message_id"] == published["message_ids"][0]
    assert json.loads(raw(post_id, "posted_message_ids_json")[0]) == published["message_ids"]


def test_recurring_post_keeps_the_latest_run():
    post_id = insert_post(get_current_kyiv_time(), is_recurring=1, recurring_interval_hours=24)
    _publish(post_id)
    first = Database.get_published_message(post_id)["message_id"]
    conn = Database.get_connection()
    conn.execute("UPDATE posts SET scheduled_time = ? WHERE id = ?",
                 ((get_current_kyiv_time() - timedelta(seconds=1)).isoformat(), post_id))
    conn.commit()
    conn.close()

    _publish(post_id)

    assert Database.get_published_message(post_id)["message_id"] > first


def test_unpublished_post_has_no_message():
    assert Database.get_published_message(insert_post()) is None
    assert Database.get_published_message(999999) is None


def test_old_database_gets_the_columns():
    init_database()  # a second run on an upgraded database changes nothing
    assert raw(insert_post(), "posted_chat_id", "posted_message_id", "posted_message_ids_json") == (None, None, None)


def test_notice_without_message_ids_still_goes_out():
    """A bot answer without a message (as older fakes return) is published without a link."""
    post_id = insert_post(get_current_kyiv_time())

    class NoAnswerBot(FakeBot):
        async def send_photo(self, chat_id, photo, **kwargs):
            self.calls.append(("send_photo", chat_id, kwargs))

    bot = NoAnswerBot()
    _publish(post_id, bot)

    assert row(post_id)["status"] == "posted"
    assert Database.get_published_message(post_id) is None
    assert "t.me" not in bot.texts(USER)[0]
