"""Publishing text posts, posts sent by Telegram file id, and link buttons."""

import asyncio
import json

import pytest
from publisher_fakes import CHANNEL, USER, FakeBot, insert_post, media_file, publisher, row
from telegram import InputMediaPhoto, InputMediaVideo
from telegram.error import BadRequest, NetworkError

from bot.database import Database
from bot.utils import get_current_kyiv_time

BUTTONS = json.dumps([[{"text": "Site", "url": "https://example.com"}],
                      [{"text": "A", "url": "https://a.example"}, {"text": "B", "url": "tg://resolve?domain=b"}]])


@pytest.fixture(autouse=True)
def no_waits(monkeypatch):
    async def instant(seconds, *args, **kwargs):
        return None
    monkeypatch.setattr(asyncio, "sleep", instant)


def _publish(post_id, bot):
    asyncio.run(publisher(bot)._post_to_channel(post_id))


def _channel_calls(bot, method):
    return [(chat, kwargs) for m, chat, kwargs in bot.calls if m == method and str(chat) == CHANNEL]


def _markup_rows(markup):
    return [[(b.text, b.url) for b in r] for r in markup.inline_keyboard]


def test_text_post_is_sent_as_a_message_with_its_formatting():
    entities = json.dumps([{"type": "bold", "offset": 0, "length": 5}])
    post_id = insert_post(get_current_kyiv_time(), file_path=None, media_type="text",
                          description="Hello world", caption_entities=entities)
    bot = FakeBot()

    _publish(post_id, bot)

    [(chat, kwargs)] = _channel_calls(bot, "send_message")
    assert bot.sends() == []  # no media method
    [text] = bot.texts(chat_id=CHANNEL)
    assert text == "Hello world"
    [entity] = kwargs["entities"]
    assert (entity.type, entity.offset, entity.length) == ("bold", 0, 5)
    assert kwargs["reply_markup"] is None
    assert "parse_mode" not in kwargs
    assert row(post_id)["status"] == "posted"
    assert Database.get_published_message(post_id)["message_id"]
    assert "published" in bot.texts()[0]


def test_text_post_signature_fits_within_4096_not_1024():
    Database.add_user_channel(USER, CHANNEL, "Alpha")
    Database.set_channel_signature(USER, CHANNEL, "— Alpha")
    long_text = "x" * 2000
    post_id = insert_post(get_current_kyiv_time(), file_path=None, media_type="text", description=long_text)
    bot = FakeBot()

    _publish(post_id, bot)

    assert bot.texts(chat_id=CHANNEL) == [long_text + "\n\n— Alpha"]


def test_text_post_with_buttons():
    post_id = insert_post(get_current_kyiv_time(), file_path=None, media_type="text", description="Hi",
                          buttons_json=BUTTONS)
    bot = FakeBot()

    _publish(post_id, bot)

    [(_, kwargs)] = _channel_calls(bot, "send_message")
    assert _markup_rows(kwargs["reply_markup"]) == [
        [("Site", "https://example.com")],
        [("A", "https://a.example"), ("B", "tg://resolve?domain=b")],
    ]


def test_empty_text_post_fails_with_a_clear_notice():
    post_id = insert_post(get_current_kyiv_time(), file_path=None, media_type="text", description="")
    bot = FakeBot()

    _publish(post_id, bot)

    assert _channel_calls(bot, "send_message") == []
    assert row(post_id)["status"] == "failed"
    assert "empty" in bot.texts()[0]


def test_photo_post_carries_its_buttons():
    post_id = insert_post(get_current_kyiv_time(), buttons_json=BUTTONS)
    bot = FakeBot()

    _publish(post_id, bot)

    [(method, _, kwargs)] = [c for c in bot.calls if c[0] == "send_photo"]
    assert _markup_rows(kwargs["reply_markup"])[0] == [("Site", "https://example.com")]


def test_album_never_carries_buttons():
    items = [{"file_path": media_file(), "media_type": "photo"} for _ in range(2)]
    post_id = insert_post(get_current_kyiv_time(), media_type="album", file_path=items[0]["file_path"],
                          media_bundle_json=json.dumps(items), buttons_json=BUTTONS)
    bot = FakeBot()

    _publish(post_id, bot)

    [(_, _, kwargs)] = [c for c in bot.calls if c[0] == "send_media_group"]
    assert "reply_markup" not in kwargs
    assert row(post_id)["status"] == "posted"


def test_single_post_is_sent_by_file_id():
    post_id = insert_post(get_current_kyiv_time(), media_type="video", file_id="BAACAg-video")
    sent_media = []
    bot = FakeBot()
    original = bot.send_video

    async def send_video(chat_id, video, **kwargs):
        sent_media.append(video)
        return await original(chat_id, video, **kwargs)

    bot.send_video = send_video
    _publish(post_id, bot)

    assert sent_media == ["BAACAg-video"]
    assert row(post_id)["status"] == "posted"


def test_file_too_big_to_download_is_sent_by_id_without_a_local_file():
    post_id = insert_post(get_current_kyiv_time(), media_type="video", file_path=None, file_id="BAACAg-big")
    sent_media = []
    bot = FakeBot()
    original = bot.send_video

    async def send_video(chat_id, video, **kwargs):
        sent_media.append(video)
        return await original(chat_id, video, **kwargs)

    bot.send_video = send_video
    _publish(post_id, bot)

    assert sent_media == ["BAACAg-big"]
    assert row(post_id)["status"] == "posted"


def test_refused_file_id_falls_back_to_the_local_file():
    post_id = insert_post(get_current_kyiv_time(), file_id="AgACAg-expired")
    sent_media = []
    bot = FakeBot(errors={"send_photo": [BadRequest("Wrong file identifier/http url specified")]})
    original = bot.send_photo

    async def send_photo(chat_id, photo, **kwargs):
        sent_media.append(photo if isinstance(photo, str) else "file")
        return await original(chat_id, photo, **kwargs)

    bot.send_photo = send_photo
    _publish(post_id, bot)

    assert sent_media == ["AgACAg-expired", "file"]
    post = row(post_id)
    assert post["status"] == "posted" and post["retry_count"] == 0


def test_refused_file_id_without_a_local_copy_fails_clearly():
    post_id = insert_post(get_current_kyiv_time(), media_type="video", file_path=None, file_id="BAAC-x")
    bot = FakeBot(errors={"send_video": [BadRequest("Wrong remote file identifier specified: wrong padding")]})

    _publish(post_id, bot)

    assert row(post_id)["status"] == "failed"
    [notice] = bot.texts()
    assert "no copy" in notice and "Upload the file again" in notice
    assert len([c for c in bot.calls if c[0] == "send_video"]) == 1


def test_other_errors_while_sending_by_id_are_not_treated_as_a_refused_id():
    post_id = insert_post(get_current_kyiv_time(), file_id="AgAC-ok")
    bot = FakeBot(errors={"send_photo": [BadRequest("Chat not found")]})

    _publish(post_id, bot)

    assert row(post_id)["status"] == "failed"
    assert len([c for c in bot.calls if c[0] == "send_photo"]) == 1


def _album(with_ids, local=True):
    items = []
    for number, kind in enumerate(("photo", "video")):
        item = {"file_path": media_file() if local else None, "media_type": kind}
        if with_ids:
            item["file_id"] = f"id-{kind}-{number}"
        items.append(item)
    return items


def _capture_albums(bot):
    seen = []
    original = bot.send_media_group

    async def send_media_group(chat_id, media, **kwargs):
        seen.append([(type(m).__name__, m.media if isinstance(m.media, str) else "file") for m in media])
        return await original(chat_id, media, **kwargs)

    bot.send_media_group = send_media_group
    return seen


def test_album_items_are_sent_by_file_id():
    items = _album(with_ids=True, local=False)
    post_id = insert_post(get_current_kyiv_time(), media_type="album", file_path=None,
                          media_bundle_json=json.dumps(items), description="Cap")
    bot = FakeBot()
    seen = _capture_albums(bot)

    _publish(post_id, bot)

    assert seen == [[("InputMediaPhoto", "id-photo-0"), ("InputMediaVideo", "id-video-1")]]
    assert row(post_id)["status"] == "posted"


def test_album_falls_back_to_local_files_when_an_id_is_refused():
    items = _album(with_ids=True, local=True)
    post_id = insert_post(get_current_kyiv_time(), media_type="album", file_path=items[0]["file_path"],
                          media_bundle_json=json.dumps(items))
    bot = FakeBot(errors={"send_media_group": [BadRequest("Wrong file identifier/http url specified")]})
    seen = _capture_albums(bot)

    _publish(post_id, bot)

    assert seen == [[("InputMediaPhoto", "id-photo-0"), ("InputMediaVideo", "id-video-1")],
                    [("InputMediaPhoto", "file"), ("InputMediaVideo", "file")]]
    assert row(post_id)["status"] == "posted"


def test_album_document_items_are_never_sent_by_id():
    path = media_file()
    items = [{"file_path": path, "media_type": "document_image", "file_id": "BQAC-doc"},
             {"file_path": media_file(), "media_type": "photo", "file_id": "AgAC-p"}]
    post_id = insert_post(get_current_kyiv_time(), media_type="album", file_path=path,
                          media_bundle_json=json.dumps(items))
    bot = FakeBot()
    seen = _capture_albums(bot)

    _publish(post_id, bot)

    assert seen == [[("InputMediaPhoto", "file"), ("InputMediaPhoto", "AgAC-p")]]


def test_network_error_while_sending_by_id_is_retried_with_the_id():
    post_id = insert_post(get_current_kyiv_time(), file_id="AgAC-ok")
    bot = FakeBot(errors={"send_photo": [NetworkError("Bad Gateway")]})
    sent_media = []
    original = bot.send_photo

    async def send_photo(chat_id, photo, **kwargs):
        sent_media.append(photo)
        return await original(chat_id, photo, **kwargs)

    bot.send_photo = send_photo
    _publish(post_id, bot)

    assert sent_media[0] == "AgAC-ok"
    assert all(m == "AgAC-ok" for m in sent_media)


def test_input_media_classes_take_file_ids():
    # The publisher relies on InputMedia* keeping a str media as the file id
    assert InputMediaPhoto(media="abc").media == "abc"
    assert InputMediaVideo(media="abc").media == "abc"
