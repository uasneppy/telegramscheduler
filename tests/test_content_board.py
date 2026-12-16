"""The web board with text posts (4096-character text, no media) and files kept only on Telegram."""

import asyncio
from datetime import datetime

import pytest
import pytz

from web_helpers import FakeScheduler, add_channel, board_client, insert_post

from bot.database import Database
from bot.web import captions, service
from bot.web.errors import WebError
from bot.web.media import media_items
from bot.web.settings import origin_of

KYIV = pytz.timezone("Europe/Kiev")
NOW = KYIV.localize(datetime(2030, 6, 1, 12, 0))
BASE = "http://localhost:8080"
WRITE = {"Origin": origin_of(BASE), "X-Board": "1"}


def _text_post(text="words"):
    return insert_post(file_path=None, media_type="text", description=text)


def _update(post_id, changes):
    return asyncio.run(service.update_post(1, post_id, changes, FakeScheduler(), now=NOW))


def test_limits():
    assert captions.limit_for("text") == 4096
    assert captions.limit_for("photo") == captions.limit_for(None) == 1024
    with pytest.raises(captions.CaptionError, match="caption is 1025"):
        captions.tagged_to_caption("x" * 1025)
    text, _ = captions.tagged_to_caption("x" * 4096, limit=4096)
    assert len(text) == 4096
    with pytest.raises(captions.CaptionError, match="text is 4097 characters long; the limit is 4096"):
        captions.tagged_to_caption("x" * 4097, limit=4096)
    assert captions.signature_fits("x" * 2000, "sig", 4096) is True
    assert captions.signature_fits("x" * 2000, "sig") is False


def test_text_post_text_may_be_long_but_not_blank():
    pid = _text_post()

    detail = _update(pid, {"caption": "<b>Long</b> " + "y" * 3000})

    row = Database.get_post_by_id(pid)
    assert row["description"].startswith("Long ") and len(row["description"]) == 3005
    assert detail["media"] == [] and detail["can"]["media"] is False

    with pytest.raises(WebError) as error:
        _update(pid, {"caption": "   "})
    assert error.value.code == "invalid_request" and "needs its text" in error.value.message
    assert Database.get_post_by_id(pid)["description"].startswith("Long")


def test_caption_of_a_media_post_keeps_the_1024_limit():
    pid = insert_post(media_type="photo", description="old")
    with pytest.raises(WebError):
        _update(pid, {"caption": "z" * 1025})


def test_text_post_media_cannot_be_replaced():
    pid = _text_post()
    with pytest.raises(WebError) as error:
        service.check_media_replaceable(1, pid)
    assert error.value.code == "conflict"


def test_replacing_a_telegram_only_file_forgets_its_id():
    pid = insert_post(file_path=None, media_type="video", file_id="huge", file_unique_id="u-huge")
    assert media_items({"file_path": None, "media_type": "video", "file_id": "huge"})[0]["telegram_only"]
    service.check_media_replaceable(1, pid)  # allowed: the user may upload a smaller file
    conn = Database.get_connection()
    conn.execute("UPDATE posts SET file_path = 'new.jpg', media_type = 'photo' WHERE id = ?", (pid,))
    conn.commit()
    conn.close()
    row = Database.get_post_by_id(pid)
    assert row["file_id"] is None and row["file_unique_id"] is None


def test_album_items_kept_on_telegram_are_listed():
    import json
    bundle = json.dumps([{"file_path": "/u/a.jpg", "media_type": "photo"},
                         {"file_path": None, "media_type": "video", "file_id": "v"},
                         {"media_type": "photo"}])
    items = media_items({"file_path": "/u/a.jpg", "media_type": "album", "media_bundle_json": bundle})
    assert items == [
        {"index": 0, "file_path": "/u/a.jpg", "media_type": "photo"},
        {"index": 1, "file_path": None, "media_type": "video", "telegram_only": True},
    ]


def test_caption_preview_uses_the_text_post_limit():
    add_channel(1, "-1001", "Alpha", signature="s" * 100)

    async def scenario():
        async with board_client() as client:
            async def preview(payload):
                response = await client.post("/api/caption/preview", json=payload, headers=WRITE)
                assert response.status == 200
                return await response.json()

            text = "t" * 2000
            caption = await preview({"caption": text, "channel_id": "-1001"})
            assert caption["ok"] is False and caption["limit"] == 1024
            as_text = await preview({"caption": text, "channel_id": "-1001", "media_type": "text"})
            assert as_text["ok"] is True and as_text["limit"] == 4096 and as_text["signature_fits"] is True

    asyncio.run(scenario())


def test_board_static_files_know_text_posts():
    import os
    static = os.path.join(os.path.dirname(captions.__file__), "static")
    with open(os.path.join(static, "list.js"), encoding="utf-8") as f:
        assert "text: ['file', 'Text post']" in f.read()
    with open(os.path.join(static, "panel.js"), encoding="utf-8") as f:
        panel = f.read()
    assert "TEXT_LIMIT = 4096" in panel and "media_type: panel.detail" in panel and "telegram_only" in panel
