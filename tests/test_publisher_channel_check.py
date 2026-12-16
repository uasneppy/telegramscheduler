"""Quick win 5: a daily check that the bot can still post in channels with pending posts.

Once a day, for every channel that has pending posts, the bot asks Telegram for its own
membership there. If it is no longer an admin, or may not post messages, each owner of
those posts gets one warning for the day, before a post fails.
"""

import asyncio
from datetime import timedelta
from types import SimpleNamespace

import pytest
from publisher_fakes import CHANNEL, USER, FakeBot, insert_post, publisher
from telegram.error import BadRequest, Forbidden, TimedOut

import config
from bot.utils import get_current_kyiv_time

OTHER = "-1007777777777"


def _check(bot):
    asyncio.run(publisher(bot)._check_channel_rights())


def _member(status, can_post=None):
    return SimpleNamespace(status=status, can_post_messages=can_post)


def test_channel_where_the_bot_lost_admin_is_reported_once_per_owner():
    soon = get_current_kyiv_time() + timedelta(hours=3)
    insert_post(soon)
    insert_post(soon + timedelta(hours=2))
    insert_post(None)  # queued counts too
    bot = FakeBot(members={(CHANNEL, FakeBot.id): _member("left")})

    _check(bot)

    [warning] = bot.texts(USER)
    assert "Alpha" in warning and "3 posts" in warning and "admin" in warning
    assert bot.messages[0][2].get("parse_mode") == "HTML"
    assert [c[1] for c in bot.calls if c[0] == "get_chat_member"] == [int(CHANNEL)]


def test_admin_without_the_right_to_post_is_reported():
    insert_post(get_current_kyiv_time() + timedelta(hours=1))
    bot = FakeBot(members={(CHANNEL, FakeBot.id): _member("administrator", can_post=False)})

    _check(bot)

    assert "post messages" in bot.texts(USER)[0]


@pytest.mark.parametrize("error", [Forbidden("Forbidden: bot is not a member of the channel chat"),
                                   BadRequest("Chat not found")])
def test_channel_the_bot_was_removed_from_is_reported(error):
    insert_post(get_current_kyiv_time() + timedelta(hours=1))
    bot = FakeBot(errors={"get_chat_member": [error]})

    _check(bot)

    assert len(bot.texts(USER)) == 1


def test_healthy_channels_and_unknown_answers_send_nothing():
    insert_post(get_current_kyiv_time() + timedelta(hours=1))
    insert_post(get_current_kyiv_time() + timedelta(hours=1), channel_id=OTHER)
    bot = FakeBot(errors={"get_chat_member": [TimedOut()]})  # first channel: no answer

    _check(bot)

    assert bot.messages == []


def test_one_message_per_owner_lists_every_broken_channel():
    insert_post(get_current_kyiv_time() + timedelta(hours=1))
    insert_post(get_current_kyiv_time() + timedelta(hours=1), channel_id=OTHER)
    insert_post(get_current_kyiv_time() + timedelta(hours=1), user_id=2, channel_id=OTHER)
    bot = FakeBot(members={(CHANNEL, FakeBot.id): _member("left"), (OTHER, FakeBot.id): _member("kicked")})

    _check(bot)

    assert sorted(chat for chat, _, _ in bot.messages) == [USER, 2]
    assert len([c for c in bot.calls if c[0] == "get_chat_member"]) == 2


def test_channels_without_pending_posts_are_not_checked():
    insert_post(get_current_kyiv_time() - timedelta(days=1), status="posted")
    bot = FakeBot(members={(CHANNEL, FakeBot.id): _member("left")})

    _check(bot)

    assert bot.calls == []


def test_owner_removed_from_the_allowlist_is_not_warned(monkeypatch):
    insert_post(get_current_kyiv_time() + timedelta(hours=1))
    monkeypatch.setattr(config, "ALLOWED_USER_IDS", {999})
    bot = FakeBot(members={(CHANNEL, FakeBot.id): _member("left")})

    _check(bot)

    assert bot.messages == []


def test_channel_names_are_escaped():
    from bot.database import Database
    insert_post(get_current_kyiv_time() + timedelta(hours=1), channel_id=OTHER)
    conn = Database.get_connection()
    conn.execute("UPDATE user_channels SET channel_name = ? WHERE channel_id = ?", ("<b>A&B</b>", OTHER))
    conn.commit()
    conn.close()
    bot = FakeBot(members={(OTHER, FakeBot.id): _member("left")})

    _check(bot)

    assert "&lt;b&gt;A&amp;B&lt;/b&gt;" in bot.texts(USER)[0]
