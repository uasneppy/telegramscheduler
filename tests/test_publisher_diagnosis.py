"""Bug 12: send errors are classified by what python-telegram-bot actually raises.

PTB (20.8 and 22.8) strips Telegram's "Bad Request: " prefix and capitalises the rest, so
BadRequest messages never contain "bad request". Telegram answered, so nothing was posted:
a BadRequest is a permanent rejection (no retry, a clear reason). A 413 comes as a plain
NetworkError("Request Entity Too Large") (20.8 adds " (413)"): the file is too large,
nothing reached the channel.
"""

import asyncio

import pytest
from publisher_fakes import FakeBot, insert_post, publisher, row
from telegram.error import BadRequest, ChatMigrated, Forbidden, NetworkError

from bot.scheduler import PostScheduler
from bot.utils import get_current_kyiv_time


@pytest.fixture(autouse=True)
def no_waits(monkeypatch):
    async def instant(seconds, *args, **kwargs):
        return None
    monkeypatch.setattr(asyncio, "sleep", instant)


def _diagnose(error):
    return asyncio.run(PostScheduler.__new__(PostScheduler)._diagnose_telegram_error(error, 1))


# What Telegram sends ("description") -> the error_type the owner sees
REJECTIONS = {
    "Bad Request: message caption is too long": "invalid_caption",
    "Bad Request: can't parse entities: unsupported start tag": "invalid_caption",
    "Bad Request: not enough rights to send photos to the chat": "no_rights",
    "Bad Request: not enough rights to send videos to the chat": "no_rights",
    "Bad Request: need administrator rights in the channel chat": "no_rights",
    "Bad Request: IMAGE_PROCESS_FAILED": "invalid_media",
    "Bad Request: wrong file identifier/HTTP URL specified": "invalid_media",
    "Bad Request: PHOTO_INVALID_DIMENSIONS": "invalid_media",
    "Bad Request: file must be non-empty": "invalid_media",
    "Bad Request: chat not found": "chat_not_found",
    "Bad Request: something new": "bad_request",
}


@pytest.mark.parametrize("description", REJECTIONS)
def test_bad_request_is_a_permanent_rejection(description):
    error = BadRequest(description)
    assert "bad request" not in str(error).lower()  # what PTB really hands over

    diagnosis = _diagnose(error)

    assert diagnosis["retry_possible"] is False
    assert diagnosis["user_action_required"] is True
    assert diagnosis["error_type"] == REJECTIONS[description]
    assert diagnosis["solution"]


@pytest.mark.parametrize("message", ["Request Entity Too Large", "Request Entity Too Large (413)"])
def test_413_is_too_large_not_maybe_delivered(message):
    diagnosis = _diagnose(NetworkError(message))

    assert diagnosis["error_type"] == "file_too_large"
    assert diagnosis["retry_possible"] is False
    assert "may already be in the channel" not in diagnosis["error_message"]


def test_bot_removed_from_the_channel():
    diagnosis = _diagnose(Forbidden("Forbidden: bot is not a member of the channel chat"))
    assert (diagnosis["error_type"], diagnosis["retry_possible"]) == ("bot_blocked", False)


def test_group_upgraded_to_a_supergroup():
    diagnosis = _diagnose(ChatMigrated(-1009876))
    assert (diagnosis["error_type"], diagnosis["retry_possible"]) == ("chat_not_found", False)


def test_bad_gateway_is_still_maybe_delivered():
    diagnosis = _diagnose(NetworkError("Bad Gateway"))
    assert diagnosis["error_type"] == "delivery_uncertain"
    assert diagnosis["retry_possible"] is False


def test_rejected_photo_is_tried_once_and_explained():
    post_id = insert_post(get_current_kyiv_time())
    bot = FakeBot(errors={"send_photo": [BadRequest("Bad Request: not enough rights to send photos to the chat")]})

    asyncio.run(publisher(bot)._post_to_channel(post_id))

    assert bot.sends() == ["send_photo"]
    after = row(post_id)
    assert after["status"] == "failed"
    assert "Not enough rights to send photos" in after["failure_reason"]
    [notice] = bot.texts()
    assert "No Rights" in notice
    assert "Unknown" not in notice


def test_too_large_upload_is_explained_as_too_large():
    post_id = insert_post(get_current_kyiv_time())
    bot = FakeBot(errors={"send_photo": [NetworkError("Request Entity Too Large")]})

    asyncio.run(publisher(bot)._post_to_channel(post_id))

    assert bot.sends() == ["send_photo"]
    after = row(post_id)
    assert after["status"] == "failed"
    assert "may already be in the channel" not in after["failure_reason"]
    assert "File Too Large" in bot.texts()[0]
