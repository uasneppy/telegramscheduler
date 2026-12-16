"""Bug 8: access is checked when a post is sent and before reminders, not only when a
user talks to the bot.

- A user removed from ALLOWED_USER_IDS gets nothing published and no reminders or digests;
  their posts fail with a clear reason (nothing is deleted).
- A user who is no longer an admin of the channel (getChatMember) can't post there through
  the bot. The check is cached, so it is not one API call per post.
- An ALLOWED_USER_IDS value that parses to no ids (" , ") refuses to start.
"""

import asyncio
import os
import subprocess
import sys
from types import SimpleNamespace

import pytest
from publisher_fakes import CHANNEL, USER, FakeBot, insert_post, publisher, row

import config
from bot.database import Database
from bot.utils import get_current_kyiv_time

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture(autouse=True)
def no_waits(monkeypatch):
    async def instant(seconds, *args, **kwargs):
        return None
    monkeypatch.setattr(asyncio, "sleep", instant)


# --- the allowlist at send time ----------------------------------------------------------


def test_post_of_a_user_removed_from_the_allowlist_is_not_published(monkeypatch):
    post_id = insert_post(get_current_kyiv_time())
    monkeypatch.setattr(config, "ALLOWED_USER_IDS", {999})
    bot = FakeBot()

    asyncio.run(publisher(bot)._post_to_channel(post_id))

    assert bot.sends() == []
    after = row(post_id)
    assert after["status"] == "failed"
    assert "no longer allowed" in after["failure_reason"]
    assert bot.messages == []  # nothing goes to a user the bot no longer serves


def test_post_of_an_allowed_user_is_published(monkeypatch):
    post_id = insert_post(get_current_kyiv_time())
    monkeypatch.setattr(config, "ALLOWED_USER_IDS", {USER})

    asyncio.run(publisher()._post_to_channel(post_id))

    assert row(post_id)["status"] == "posted"


def test_open_bot_publishes_for_anyone(monkeypatch):
    post_id = insert_post(get_current_kyiv_time())
    monkeypatch.setattr(config, "ALLOWED_USER_IDS", set())

    asyncio.run(publisher()._post_to_channel(post_id))

    assert row(post_id)["status"] == "posted"


def test_reminders_skip_users_removed_from_the_allowlist(monkeypatch):
    Database.update_reminder_settings(USER, enabled=True, threshold=5)
    Database.update_reminder_settings(2, enabled=True, threshold=5)
    monkeypatch.setattr(config, "ALLOWED_USER_IDS", {2})
    bot = FakeBot()

    asyncio.run(publisher(bot)._check_and_send_reminders())

    assert [chat for chat, _, _ in bot.messages] == [2]


def test_digest_skips_users_removed_from_the_allowlist(monkeypatch):
    for user_id in (USER, 2):
        Database.set_notify_mode(user_id, "digest")
        insert_post(user_id=user_id, status="failed")
    monkeypatch.setattr(config, "ALLOWED_USER_IDS", {2})
    bot = FakeBot()

    asyncio.run(publisher(bot)._send_daily_digests())

    assert [chat for chat, _, _ in bot.messages] == [2]


# --- channel admin at send time ------------------------------------------------------------


def test_owner_no_longer_admin_cannot_post_through_the_bot():
    post_id = insert_post(get_current_kyiv_time())
    bot = FakeBot(members={(CHANNEL, USER): "member"})

    asyncio.run(publisher(bot)._post_to_channel(post_id))

    assert bot.sends() == []
    after = row(post_id)
    assert after["status"] == "failed"
    assert "no longer an admin" in after["failure_reason"]
    [notice] = bot.texts()
    assert f"retry_post_{post_id}" in str(bot.messages[0][2]["reply_markup"].to_dict())
    assert "admin" in notice


def test_admin_without_the_right_to_post_cannot_post_through_the_bot():
    post_id = insert_post(get_current_kyiv_time())
    member = SimpleNamespace(status="administrator", can_post_messages=False)
    bot = FakeBot(members={(CHANNEL, USER): member})

    asyncio.run(publisher(bot)._post_to_channel(post_id))

    assert bot.sends() == []
    assert "post messages" in row(post_id)["failure_reason"]


@pytest.mark.parametrize("status", ["creator", "administrator"])
def test_owner_or_admin_posts(status):
    post_id = insert_post(get_current_kyiv_time())
    bot = FakeBot(members={(CHANNEL, USER): status})

    asyncio.run(publisher(bot)._post_to_channel(post_id))

    assert row(post_id)["status"] == "posted"


def test_admin_check_is_cached_across_posts():
    posts = [insert_post(get_current_kyiv_time()) for _ in range(3)]
    bot = FakeBot()
    p = publisher(bot)

    for post_id in posts:
        asyncio.run(p._post_to_channel(post_id))

    assert [row(post_id)["status"] for post_id in posts] == ["posted"] * 3
    assert [c for c in bot.calls if c[0] == "get_chat_member"] == [("get_chat_member", int(CHANNEL), {"user_id": USER})]


def test_check_that_cannot_reach_telegram_does_not_block_the_post():
    from telegram.error import TimedOut
    post_id = insert_post(get_current_kyiv_time())
    bot = FakeBot(errors={"get_chat_member": [TimedOut()]})

    asyncio.run(publisher(bot)._post_to_channel(post_id))

    assert row(post_id)["status"] == "posted"


# --- an allowlist that parses to nothing ---------------------------------------------------


def _import_config(value):
    env = {k: v for k, v in os.environ.items() if k != "ALLOWED_USER_IDS"}
    if value is not None:
        env["ALLOWED_USER_IDS"] = value
    return subprocess.run([sys.executable, "-c", "import config; print(sorted(config.ALLOWED_USER_IDS))"],
                          cwd=REPO, env=env, capture_output=True, text=True, timeout=60, check=False)


@pytest.mark.parametrize("value", [" , ", ",", ";", "  ,,  ", "   "])
def test_allowlist_without_any_id_refuses_to_start(value):
    result = _import_config(value)
    assert result.returncode != 0
    assert "ALLOWED_USER_IDS" in result.stderr


@pytest.mark.parametrize("value, ids", [(None, "[]"), ("", "[]"), ("12, 34", "[12, 34]")])
def test_unset_empty_and_listed_allowlists_still_load(value, ids):
    result = _import_config(value)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == ids
