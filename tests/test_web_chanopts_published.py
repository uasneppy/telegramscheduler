"""Web board: change a published post's caption in its channel (Bigger feature 6)."""

import asyncio
import json

import pytest
from telegram.error import BadRequest, Forbidden, NetworkError, RetryAfter
from web_helpers import FakeScheduler, add_channel, board_client, insert_post

from bot.database import Database

BASE = "http://localhost:8080"
WRITE = {"Origin": BASE, "X-Board": "1"}
CHANNEL = "-1001234567890"


class EditBot:
    """Records the edit calls; `error` is raised by the next one."""

    def __init__(self):
        self.calls = []
        self.error = None

    async def _call(self, method, **kwargs):
        self.calls.append((method, kwargs))
        if self.error is not None:
            error, self.error = self.error, None
            raise error
        return True

    async def edit_message_caption(self, **kwargs):
        return await self._call("edit_message_caption", **kwargs)

    async def edit_message_text(self, **kwargs):
        return await self._call("edit_message_text", **kwargs)


class BotScheduler(FakeScheduler):
    def __init__(self):
        super().__init__()
        self.bot = EditBot()


def _posted(user_id=1, caption="old", entities=None, message_ids=(42,), **cols):
    add_channel(user_id, CHANNEL, "Alpha")
    post_id = insert_post(user_id=user_id, status="posted", channel_id=CHANNEL, description=caption,
                          caption_entities=json.dumps(entities) if entities else None, **cols)
    if message_ids:
        Database.save_published_message(post_id, int(CHANNEL), list(message_ids))
    return post_id


def _run(scenario):
    asyncio.run(scenario())


def test_info_for_a_published_post():
    post_id = _posted()

    async def scenario():
        async with board_client(scheduler=BotScheduler()) as client:
            response = await client.get(f"/api/posts/{post_id}/published")
            assert response.status == 200
            assert await response.json() == {"editable": True, "reason": None,
                                             "link": "https://t.me/c/1234567890/42", "caption_limit": 1024}
    _run(scenario)


def test_info_says_why_a_post_cannot_be_edited():
    old = _posted(message_ids=())
    queued = insert_post(channel_id=CHANNEL)

    async def scenario():
        async with board_client(scheduler=BotScheduler()) as client:
            body = await (await client.get(f"/api/posts/{old}/published")).json()
            assert body["editable"] is False and "older version" in body["reason"]
            body = await (await client.get(f"/api/posts/{queued}/published")).json()
            assert body["editable"] is False and "hasn't been published" in body["reason"]
    _run(scenario)


def test_edit_caption_in_the_channel_and_store_it():
    Database.add_user_channel(1, CHANNEL, "Alpha")
    Database.set_channel_signature(1, CHANNEL, "— @alpha")
    post_id = _posted(caption="old")
    scheduler = BotScheduler()

    async def scenario():
        async with board_client(scheduler=scheduler) as client:
            response = await client.patch(f"/api/posts/{post_id}/published",
                                          json={"caption": "<b>New</b> & better"}, headers=WRITE)
            assert response.status == 200, await response.text()
            body = await response.json()
            assert body["changed"] is True and body["link"] == "https://t.me/c/1234567890/42"
            assert body["detail"]["caption_tagged"] == "<b>New</b> &amp; better"
            assert body["detail"]["status"] == "posted"
    _run(scenario)
    [(method, kwargs)] = scheduler.bot.calls
    assert method == "edit_message_caption"
    assert kwargs["chat_id"] == int(CHANNEL) and kwargs["message_id"] == 42
    assert kwargs["caption"] == "New & better\n\n— @alpha"
    assert [(e.type, e.offset, e.length) for e in kwargs["caption_entities"]] == [("bold", 0, 3)]
    stored = Database.get_post_by_id(post_id)
    assert stored["description"] == "New & better"


def test_album_edits_its_first_message():
    post_id = _posted(media_type="album", message_ids=(50, 51, 52))
    scheduler = BotScheduler()

    async def scenario():
        async with board_client(scheduler=scheduler) as client:
            response = await client.patch(f"/api/posts/{post_id}/published", json={"caption": "x"}, headers=WRITE)
            assert response.status == 200
    _run(scenario)
    assert scheduler.bot.calls[0][1]["message_id"] == 50


@pytest.mark.parametrize("error, status, words", [
    (BadRequest("Message to edit not found"), 409, "no longer in the channel"),
    (BadRequest("Message can't be edited"), 409, "no longer lets the bot edit"),
    (Forbidden("Forbidden: bot was kicked from the channel chat"), 409, "can't edit posts in this channel"),
    (BadRequest("MESSAGE_TOO_LONG"), 400, "too long"),
    (RetryAfter(20), 422, "slow down"),
    (NetworkError("Bad Gateway"), 422, "Couldn't reach Telegram"),
    (BadRequest("Wrong file identifier"), 422, "Telegram refused the edit: Wrong file identifier"),
])
def test_telegram_refusals(error, status, words):
    post_id = _posted(caption="old")
    scheduler = BotScheduler()
    scheduler.bot.error = error

    async def scenario():
        async with board_client(scheduler=scheduler) as client:
            response = await client.patch(f"/api/posts/{post_id}/published", json={"caption": "new"}, headers=WRITE)
            assert response.status == status
            body = await response.json()
            assert words in body["message"]
            if status == 409:
                assert body["status"] == "posted"
    _run(scenario)
    assert Database.get_post_by_id(post_id)["description"] == "old"


def test_not_modified_counts_as_done():
    post_id = _posted(caption="same")
    scheduler = BotScheduler()
    scheduler.bot.error = BadRequest("Message is not modified")

    async def scenario():
        async with board_client(scheduler=scheduler) as client:
            response = await client.patch(f"/api/posts/{post_id}/published", json={"caption": "same"}, headers=WRITE)
            assert response.status == 200
            assert (await response.json())["changed"] is False
    _run(scenario)


def test_bad_requests_change_nothing():
    post_id = _posted(caption="old")
    queued = insert_post(channel_id=CHANNEL, description="q")
    scheduler = BotScheduler()

    async def scenario():
        async with board_client(scheduler=scheduler) as client:
            url = f"/api/posts/{post_id}/published"
            for body in ({}, {"caption": 5}, {"caption": "x", "channel_id": CHANNEL}, {"caption": "<b>x"}):
                response = await client.patch(url, json=body, headers=WRITE)
                assert response.status == 400, body
            response = await client.patch(url, json={"caption": "x" * 1025}, headers=WRITE)
            assert response.status == 400
            response = await client.patch(f"/api/posts/{queued}/published", json={"caption": "x"}, headers=WRITE)
            assert response.status == 409
            assert (await response.json())["status"] == "queued"
    _run(scenario)
    assert scheduler.bot.calls == []
    assert Database.get_post_by_id(post_id)["description"] == "old"


def test_security_checks_still_apply():
    mine = _posted(user_id=1)
    theirs = _posted(user_id=2)
    scheduler = BotScheduler()

    async def scenario():
        async with board_client(scheduler=scheduler, allowed=frozenset({1, 2})) as client:
            url = f"/api/posts/{mine}/published"
            response = await client.patch(url, json={"caption": "x"}, headers={"Origin": "https://evil.example",
                                                                                 "X-Board": "1"})
            assert response.status == 403
            response = await client.patch(url, json={"caption": "x"}, headers={"Origin": BASE})
            assert response.status == 403
            response = await client.patch(f"/api/posts/{theirs}/published", json={"caption": "x"}, headers=WRITE)
            assert response.status == 404
            response = await client.get(f"/api/posts/{theirs}/published")
            assert response.status == 404
            client.session.cookie_jar.clear()
            response = await client.patch(url, json={"caption": "x"}, headers=WRITE)
            assert response.status == 401
    _run(scenario)
    assert scheduler.bot.calls == []


def test_no_bot_is_503():
    post_id = _posted()

    async def scenario():
        async with board_client(scheduler=FakeScheduler()) as client:
            response = await client.patch(f"/api/posts/{post_id}/published", json={"caption": "x"}, headers=WRITE)
            assert response.status == 503
    _run(scenario)
