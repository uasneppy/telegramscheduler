"""Bug 3: a post deleted while it is being sent stays deleted.

The send may already have reached the channel when the delete lands, so the post is
not brought back: a recurring post is not re-armed, a one-off is not flipped to
'posted', and the owner is told plainly that this one copy went out.
"""

import asyncio

import pytest
from publisher_fakes import USER, FakeBot, insert_post, publisher, row

from bot.database import Database
from bot.utils import get_current_kyiv_time


@pytest.fixture(autouse=True)
def no_waits(monkeypatch):
    async def instant(seconds, *args, **kwargs):
        return None
    monkeypatch.setattr(asyncio, "sleep", instant)


def _hard_delete(post_id):
    conn = Database.get_connection()
    conn.execute("DELETE FROM posts WHERE id = ?", (post_id,))
    conn.commit()
    conn.close()


DELETES = {
    "bot delete": lambda post_id: Database.delete_post(post_id, USER),
    "channel removed": lambda post_id: Database.delete_post(post_id, USER),
    "row gone": _hard_delete,
}


@pytest.mark.parametrize("delete", DELETES)
def test_recurring_post_deleted_during_its_send_is_not_rearmed(delete):
    now = get_current_kyiv_time().replace(microsecond=0)
    post_id = insert_post(now, is_recurring=1, recurring_interval_hours=24)
    bot = FakeBot(on_send=lambda method: DELETES[delete](post_id))
    p = publisher(bot)

    asyncio.run(p._post_to_channel(post_id, scheduled_for=now))

    assert bot.sends() == ["send_photo"]
    after = row(post_id)
    assert after is None or after["status"] == "deleted"
    assert p.scheduler.get_job(f"post_{post_id}") is None
    [notice] = bot.texts()
    assert "deleted" in notice and "already" in notice and "won't be posted again" in notice


@pytest.mark.parametrize("delete", DELETES)
def test_one_off_deleted_during_its_send_stays_deleted(delete):
    post_id = insert_post(get_current_kyiv_time())
    bot = FakeBot(on_send=lambda method: DELETES[delete](post_id))

    asyncio.run(publisher(bot)._post_to_channel(post_id))

    after = row(post_id)
    assert after is None or after["status"] == "deleted"
    assert any("deleted" in text for text in bot.texts())


def test_post_deleted_during_the_pause_before_sending_is_not_sent(monkeypatch):
    post_id = insert_post(get_current_kyiv_time())

    async def delete_during_the_pause(seconds, *args, **kwargs):
        Database.delete_post(post_id, USER)

    monkeypatch.setattr(asyncio, "sleep", delete_during_the_pause)
    bot = FakeBot()

    asyncio.run(publisher(bot)._post_to_channel(post_id))

    assert bot.sends() == []
    assert row(post_id)["status"] == "deleted"
    assert bot.texts() == []


def test_post_deleted_during_a_failed_send_stays_deleted():
    from telegram.error import BadRequest
    post_id = insert_post(get_current_kyiv_time())

    def delete_then_fail(method):
        Database.delete_post(post_id, USER)

    bot = FakeBot(errors={"send_photo": [BadRequest("Chat not found")]}, on_send=delete_then_fail)

    asyncio.run(publisher(bot)._post_to_channel(post_id))

    assert row(post_id)["status"] == "deleted"
    assert bot.texts() == []


def test_post_published_normally_is_recorded():
    post_id = insert_post(get_current_kyiv_time(), is_recurring=1, recurring_interval_hours=24)
    p = publisher()

    asyncio.run(p._post_to_channel(post_id))

    assert row(post_id)["status"] == "pending"
    assert p.scheduler.get_job(f"post_{post_id}") is not None
