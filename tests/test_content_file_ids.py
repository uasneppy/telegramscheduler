"""Uploads keep their Telegram file id; files over 20 MB are queued by id instead of failing."""

import asyncio
import json
import os
import shutil

import pytest
from telegram.error import BadRequest

from handler_helpers import FakeContext, FakeMessage, FakeUpdate, FakeUser, press, run

from bot.content import BOT_DOWNLOAD_LIMIT
from bot.database import Database
from config import UPLOADS_DIR

CHANNEL = "-1001"
BIG = BOT_DOWNLOAD_LIMIT + 1


class FakeTgFile:
    def __init__(self, data=b"media"):
        self.data = data
        self.file_size = len(data)

    async def download_to_drive(self, path):
        with open(path, "wb") as f:
            f.write(self.data)

    async def download_as_bytearray(self):
        return bytearray(self.data)


class FakeMedia:
    def __init__(self, file_id, file_size=None, mime_type=None, file_name=None):
        self.file_id = file_id
        self.file_unique_id = f"u-{file_id}"
        self.file_size = file_size
        self.mime_type = mime_type
        self.file_name = file_name


@pytest.fixture(autouse=True)
def empty_uploads_dir():
    shutil.rmtree(UPLOADS_DIR, ignore_errors=True)
    yield


@pytest.fixture
def fast_albums(monkeypatch):
    import bot.handlers.uploads as uploads
    monkeypatch.setattr(uploads, "ALBUM_DEBOUNCE_SECONDS", 0.02)


def _ctx(too_big=()):
    """A context whose get_file serves small files and refuses the ids in too_big like Telegram does."""
    ctx = FakeContext()
    ctx.downloads = []

    async def get_file(file_id, *args, **kwargs):
        ctx.downloads.append(file_id)
        if file_id in too_big:
            raise BadRequest("File is too big")
        return FakeTgFile()
    ctx.bot.get_file = get_file
    return ctx


def _start(user, mode):
    Database.add_user_channel(user.id, CHANNEL, "Chan")
    run(press(user, f"mode{mode}_channel_{CHANNEL}"))


async def _send(user, ctx, **kwargs):
    from bot.handlers import media_handler
    message = FakeMessage(user=user, **kwargs)
    await media_handler(FakeUpdate(user, message=message), ctx)
    return message


async def _send_album(user, ctx, items):
    sent = []
    for kwargs in items:
        sent.append(await _send(user, ctx, media_group_id="g", **kwargs))
    for _ in range(200):
        if not ctx.user_data.get("media_groups"):
            break
        await asyncio.sleep(0.01)
    return sent


def _rows(user):
    return [Database.get_post_by_id(p["id"]) for p in Database.get_pending_posts(user.id, unscheduled_only=True)]


def test_upload_stores_the_file_id_and_keeps_the_local_copy():
    user = FakeUser()
    _start(user, 1)
    ctx = _ctx()

    run(_send(user, ctx, photo=[FakeMedia("small", file_size=1000)]))

    (row,) = _rows(user)
    assert row["file_id"] == "small" and row["file_unique_id"] == "u-small"
    assert row["file_path"] and os.path.exists(row["file_path"])  # the board's thumbnail needs it
    assert ctx.downloads == ["small"]


@pytest.mark.parametrize("mode", [1, 2])
def test_file_over_20_mb_is_queued_by_id_without_downloading(mode):
    user = FakeUser()
    _start(user, mode)
    ctx = _ctx()

    message = run(_send(user, ctx, video=FakeMedia("huge", file_size=BIG), caption="Big one" if mode == 2 else None))

    (row,) = _rows(user)
    assert row["file_path"] is None and row["file_id"] == "huge" and row["media_type"] == "video"
    assert ctx.downloads == []
    assert "Over 20 MB" in message.sent[-1][1] and message.sent[-1][2]["parse_mode"] == "HTML"
    if mode == 2:
        assert row["description"] == "Big one"


def test_too_big_answer_from_telegram_also_queues_by_id():
    user = FakeUser()
    _start(user, 1)
    ctx = _ctx(too_big={"nosize"})

    message = run(_send(user, ctx, document=FakeMedia("nosize", mime_type="application/zip", file_name="a.zip")))

    (row,) = _rows(user)
    assert row["file_path"] is None and row["file_id"] == "nosize" and row["media_type"] == "document"
    assert "Error" not in message.sent[-1][1]


def test_other_download_errors_still_fail():
    user = FakeUser()
    _start(user, 1)
    ctx = FakeContext()

    async def get_file(file_id, *args, **kwargs):
        raise BadRequest("Temporary failure")
    ctx.bot.get_file = get_file

    message = run(_send(user, ctx, photo=[FakeMedia("p")]))

    assert _rows(user) == []
    assert "Error processing" in message.sent[-1][1]


def test_album_with_a_big_video_keeps_it_by_id(fast_albums):
    user = FakeUser()
    _start(user, 2)
    ctx = _ctx()

    sent = run(_send_album(user, ctx, [
        {"photo": [FakeMedia("p1", file_size=100)], "caption": "Trip"},
        {"video": FakeMedia("v-big", file_size=BIG)},
        {"document": FakeMedia("d-big", file_size=BIG, mime_type="video/mp4", file_name="clip.mp4")},
    ]))

    rows = _rows(user)
    album = next(r for r in rows if r["media_type"] == "album")
    bundle = json.loads(album["media_bundle_json"])
    assert [(i["media_type"], i["file_id"], bool(i["file_path"])) for i in bundle] == [
        ("photo", "p1", True), ("video", "v-big", False)]
    assert album["file_path"] == bundle[0]["file_path"] and album["description"] == "Trip"
    # A big video sent as a file can't join the album by id: it becomes a post of its own
    separate = next(r for r in rows if r["media_type"] == "document")
    assert separate["file_path"] is None and separate["file_id"] == "d-big"
    assert ctx.downloads == ["p1"]
    assert "Over 20 MB" in sent[0].texts()[-1] and "(2 items)" in sent[0].texts()[-1]


def test_board_detail_marks_telegram_only_media_and_text_posts():
    from bot.web.queries import get_post_detail
    user = FakeUser(1)
    Database.add_user_channel(user.id, CHANNEL, "Chan")
    big = Database.add_post(user.id, None, media_type="video", channel_id=CHANNEL, file_id="huge")
    text = Database.add_post(user.id, None, media_type="text", description="words", channel_id=CHANNEL)

    detail = get_post_detail(user.id, big)
    assert detail["media"] == [{"index": 0, "media_type": "video", "exists": False, "telegram_only": True}]
    assert detail["can"]["media"] is True  # a new file may replace it

    detail = get_post_detail(user.id, text)
    assert detail["media"] == [] and detail["can"]["media"] is False
