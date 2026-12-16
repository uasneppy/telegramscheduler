"""Post captions stay out of the log.

A caption is the user's content: the log records the post id and the caption's length,
never its text (the log is kept by Docker and read by whoever runs the server).
"""

import asyncio
import json
import logging
import os
import shutil

import pytest

import config
from bot.database import Database, serialize_dt
from bot.scheduler import PostScheduler
from bot.utils import get_current_kyiv_time
from config import UPLOADS_DIR
from handler_helpers import FakeContext, FakeMessage, FakeUpdate, FakeUser, press, run

USER = 1
CHANNEL = "-1001"
SECRET = "Secret caption text 7f3a"


class ChannelBot:
    """Accepts every send and records it."""

    def __init__(self):
        self.sent = []

    async def _send(self, method, chat_id, **kwargs):
        self.sent.append((method, chat_id, kwargs))

    async def send_photo(self, chat_id, photo, **kwargs):
        await self._send("photo", chat_id, **kwargs)

    async def send_video(self, chat_id, video, **kwargs):
        await self._send("video", chat_id, **kwargs)

    async def send_document(self, chat_id, document, **kwargs):
        await self._send("document", chat_id, **kwargs)

    async def send_animation(self, chat_id, animation, **kwargs):
        await self._send("animation", chat_id, **kwargs)

    async def send_audio(self, chat_id, audio, **kwargs):
        await self._send("audio", chat_id, **kwargs)

    async def send_media_group(self, chat_id, media, **kwargs):
        await self._send("album", chat_id, media=media, **kwargs)

    async def send_message(self, chat_id, text, **kwargs):
        self.sent.append(("message", chat_id, {"text": text, **kwargs}))


@pytest.fixture
def no_sleep(monkeypatch):
    async def fake_sleep(*args, **kwargs):
        return None
    monkeypatch.setattr(asyncio, "sleep", fake_sleep)


def _publisher(bot):
    publisher = PostScheduler.__new__(PostScheduler)
    publisher.scheduler = None
    publisher.bot = bot
    return publisher


def _media_file(name):
    os.makedirs(config.UPLOADS_DIR, exist_ok=True)
    path = os.path.join(config.UPLOADS_DIR, name)
    with open(path, "wb") as f:
        f.write(b"data")
    return path


def _post(**cols):
    Database.add_user_channel(USER, CHANNEL, "Alpha")
    fields = {"user_id": USER, "mode": 2, "status": "pending", "channel_id": CHANNEL,
              "scheduled_time": serialize_dt(get_current_kyiv_time()), "description": SECRET, **cols}
    conn = Database.get_connection()
    cur = conn.execute(
        f"INSERT INTO posts ({', '.join(fields)}) VALUES ({', '.join('?' * len(fields))})",
        list(fields.values()),
    )
    conn.commit()
    post_id = cur.lastrowid
    conn.close()
    return post_id


def _log_text(caplog):
    return "\n".join(record.getMessage() for record in caplog.records)


@pytest.mark.parametrize("media_type", ["photo", "video", "document", "animation", "audio"])
def test_publishing_a_single_post_does_not_log_its_caption(no_sleep, caplog, media_type):
    post_id = _post(file_path=_media_file(f"{media_type}.bin"), media_type=media_type)
    bot = ChannelBot()

    with caplog.at_level(logging.DEBUG):
        asyncio.run(_publisher(bot)._post_to_channel(post_id))

    assert [s[0] for s in bot.sent if s[0] != "message"] == [media_type]
    assert bot.sent[0][2]["caption"] == SECRET  # the caption itself still goes out
    logged = _log_text(caplog)
    assert SECRET not in logged
    assert f"Post {post_id}" in logged
    assert f"{len(SECRET)} chars" in logged


def test_publishing_an_album_does_not_log_its_caption(no_sleep, caplog):
    bundle = [{"file_path": _media_file("a1.jpg"), "media_type": "photo"},
              {"file_path": _media_file("a2.jpg"), "media_type": "photo"}]
    post_id = _post(file_path=bundle[0]["file_path"], media_type="album",
                    media_bundle_json=json.dumps(bundle))
    bot = ChannelBot()

    with caplog.at_level(logging.DEBUG):
        asyncio.run(_publisher(bot)._post_to_channel(post_id))

    assert [s[0] for s in bot.sent if s[0] != "message"] == ["album"]
    assert bot.sent[0][2]["media"][0].caption == SECRET
    logged = _log_text(caplog)
    assert SECRET not in logged
    assert f"Post {post_id}" in logged


# --- Mode 2 upload ---------------------------------------------------------------------------


class FakeTgFile:
    async def download_to_drive(self, path, *args, **kwargs):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(b"photo")


class FakeMedia:
    def __init__(self, file_id):
        self.file_id = file_id
        self.file_unique_id = file_id
        self.file_size = 5
        self.width = self.height = 10
        self.file_name = None
        self.mime_type = None


@pytest.fixture
def empty_uploads():
    shutil.rmtree(UPLOADS_DIR, ignore_errors=True)
    yield


def test_mode2_upload_does_not_log_its_caption(caplog, empty_uploads):
    from bot.handlers import media_handler
    user = FakeUser()
    Database.add_user_channel(user.id, CHANNEL, "Chan")
    ctx = FakeContext()

    async def get_file(file_id, *args, **kwargs):
        return FakeTgFile()
    ctx.bot.get_file = get_file
    run(press(user, f"mode2_channel_{CHANNEL}", ctx))

    media = FakeMedia("p1")
    media.get_file = lambda *a, **k: get_file("p1")
    message = FakeMessage(user=user, photo=[media], caption=SECRET)
    with caplog.at_level(logging.DEBUG):
        run(media_handler(FakeUpdate(user, message=message), ctx))

    posts = Database.get_unscheduled_posts(user.id)
    assert [p["description"] for p in posts] == [SECRET]
    logged = _log_text(caplog)
    assert SECRET not in logged
    assert f"caption {len(SECRET)} chars" in logged
