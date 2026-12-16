"""One upload to several channels: the picker, one post per channel, shared files."""

import asyncio
import json
import os
import shutil

import pytest

from handler_helpers import FakeContext, FakeMessage, FakeUpdate, FakeUser, press, run, send_text

from bot.database import Database
from config import BotStates, UPLOADS_DIR

A, B, C = "-1001", "-1002", "-1003"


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
    def __init__(self, file_id, file_size=None):
        self.file_id = file_id
        self.file_unique_id = f"u-{file_id}"
        self.file_size = file_size
        self.mime_type = None
        self.file_name = None


@pytest.fixture(autouse=True)
def empty_uploads_dir():
    shutil.rmtree(UPLOADS_DIR, ignore_errors=True)
    yield


@pytest.fixture
def fast_albums(monkeypatch):
    import bot.handlers.uploads as uploads
    monkeypatch.setattr(uploads, "ALBUM_DEBOUNCE_SECONDS", 0.02)


def _ctx():
    ctx = FakeContext()
    files = {}

    async def get_file(file_id, *args, **kwargs):
        return files.setdefault(file_id, FakeTgFile())
    ctx.bot.get_file = get_file
    return ctx


async def _send_photo(user, ctx, file_id, **kwargs):
    from bot.handlers import media_handler
    message = FakeMessage(user=user, photo=[FakeMedia(file_id)], **kwargs)
    await media_handler(FakeUpdate(user, message=message), ctx)
    return message


async def _send_album(user, ctx, file_ids, caption=None):
    from bot.handlers import media_handler
    sent = []
    for number, file_id in enumerate(file_ids):
        message = FakeMessage(user=user, photo=[FakeMedia(file_id)], media_group_id="g",
                              caption=caption if number == 0 else None)
        await media_handler(FakeUpdate(user, message=message), ctx)
        sent.append(message)
    for _ in range(200):
        if not ctx.user_data.get("media_groups"):
            break
        await asyncio.sleep(0.01)
    return sent


def _channels(user):
    for channel_id, name in ((A, "Alpha"), (B, "Beta"), (C, "Gamma")):
        Database.add_user_channel(user.id, channel_id, name)
    return {ch["channel_id"]: ch["id"] for ch in Database.get_user_channels(user.id)}


def _pick(user, mode, *channel_ids):
    rows = _channels(user)
    run(press(user, f"mode{mode}_channel_{A}"))  # the single-channel flow still works first
    assert Database.get_user_session(user.id)[0] in (BotStates.MODE1_PHOTOS, BotStates.MODE2_PHOTOS)
    run(press(user, f"mch_start_{mode}"))
    for channel_id in channel_ids:
        run(press(user, f"mch_t_{rows[channel_id]}"))
    return run(press(user, "mch_go"))


def _pending(user, **filters):
    return Database.get_pending_posts(user.id, unscheduled_only=True, **filters)


# --- picker ---------------------------------------------------------------------------------

def test_channel_picker_offers_several_channels_only_with_two_or_more():
    from bot.handlers.content import several_channels_row
    assert several_channels_row([{"channel_id": A}], 1) == []
    assert several_channels_row([{"channel_id": A}, {"channel_id": B}], 3) == []
    (row,) = several_channels_row([{"channel_id": A}, {"channel_id": B}], 2)
    assert row[0].callback_data == "mch_start_2"


def test_picker_toggles_and_confirms():
    user = FakeUser()
    rows = _channels(user)
    query = run(press(user, "mch_start_1"))
    assert "several channels" in query.last_text()
    assert Database.get_user_session(user.id)[0] == BotStates.PICKING_UPLOAD_CHANNELS
    # Continue is offered only once a channel is ticked
    labels = [b.text for kind, _, kw in query.log if kind == "edit" for row in kw["reply_markup"].inline_keyboard for b in row]
    assert not any("Continue" in label for label in labels)
    nothing = run(press(user, "mch_go"))
    assert "Tick at least one" in nothing.alert()

    run(press(user, f"mch_t_{rows[B]}"))
    run(press(user, f"mch_t_{rows[A]}"))
    run(press(user, f"mch_t_{rows[C]}"))
    run(press(user, f"mch_t_{rows[C]}"))  # ticked twice: off again
    done = run(press(user, "mch_go"))

    mode, session = Database.get_user_session(user.id)
    assert mode == BotStates.MODE1_PHOTOS
    assert session["selected_channel_id"] == B and session["extra_channel_ids"] == [A]
    assert "Alpha" in done.last_text() and "one post per channel" in done.last_text()


def test_back_from_picker_returns_to_single_channel_list():
    user = FakeUser()
    _channels(user)
    run(press(user, "mch_start_2"))
    back = run(press(user, "mch_back_2"))
    assert Database.get_user_session(user.id)[0] == BotStates.IDLE
    assert any(b.callback_data == f"mode2_channel_{A}"
               for kind, _, kw in back.log if kind == "edit" for row in kw["reply_markup"].inline_keyboard for b in row)


def test_stale_toggle_is_refused():
    user = FakeUser()
    rows = _channels(user)
    query = run(press(user, f"mch_t_{rows[A]}"))
    assert "out of date" in query.alert()


# --- one post per channel -------------------------------------------------------------------

def test_bulk_photo_goes_to_each_picked_channel_sharing_one_file():
    user = FakeUser()
    _pick(user, 1, A, B)
    ctx = _ctx()

    message = run(_send_photo(user, ctx, "p1"))

    posts = _pending(user)
    assert sorted(p["channel_id"] for p in posts) == [A, B]
    assert len({p["file_path"] for p in posts}) == 1 and os.path.exists(posts[0]["file_path"])
    status = message.sent[-1][1]
    assert "Queued for 2 channels" in status and "Alpha" in status and "Beta" in status
    item = Database.get_user_session(user.id)[1]["media_items"][-1]
    assert len(item["copy_ids"]) == 1

    # The shared file stays until no post uses it
    first, second = posts
    assert Database.delete_post(first["id"], user.id)
    Database.purge_deleted_posts()
    assert os.path.exists(second["file_path"])
    assert Database.delete_post(second["id"], user.id)
    Database.purge_deleted_posts()
    assert not os.path.exists(second["file_path"])


def test_with_captions_photo_and_caption_go_to_three_channels():
    user = FakeUser()
    _pick(user, 2, A, B, C)
    message = run(_send_photo(user, _ctx(), "p1", caption="Hi <all>"))

    posts = _pending(user)
    assert sorted(p["channel_id"] for p in posts) == [A, B, C]
    assert {p["description"] for p in posts} == {"Hi <all>"}
    assert "Queued for 3 channels" in message.sent[-1][1]


def test_text_post_goes_to_each_picked_channel():
    user = FakeUser()
    _pick(user, 1, A, C)
    message = run(send_text(user, "Same words"))
    (save, _drop), = message.sent[-1][2]["reply_markup"].inline_keyboard
    query = run(press(user, save.callback_data))

    posts = _pending(user)
    assert sorted(p["channel_id"] for p in posts) == [A, C]
    assert all(p["media_type"] == "text" and p["description"] == "Same words" for p in posts)
    assert "Queued for 2 channels" in query.last_text()


def test_album_goes_to_each_channel_and_a_typed_caption_reaches_every_copy(fast_albums):
    user = FakeUser()
    _pick(user, 2, A, B)
    ctx = _ctx()

    sent = run(_send_album(user, ctx, ["a1", "a2"]))

    albums = [p for p in _pending(user) if p["media_type"] == "album"]
    assert sorted(p["channel_id"] for p in albums) == [A, B]
    bundles = [json.loads(Database.get_post_by_id(p["id"])["media_bundle_json"]) for p in albums]
    assert bundles[0] == bundles[1]
    assert "Queued for 2 channels" in sent[0].texts()[-1]

    run(send_text(user, "Album words"))

    assert {Database.get_post_by_id(p["id"])["description"] for p in albums} == {"Album words"}
    assert "pending_album_copy_ids" not in Database.get_user_session(user.id)[1]


def test_single_channel_flow_is_unchanged():
    user = FakeUser()
    _channels(user)
    run(press(user, f"mode1_channel_{A}"))
    message = run(_send_photo(user, _ctx(), "p1"))

    posts = _pending(user)
    assert [p["channel_id"] for p in posts] == [A]
    assert "channels" not in message.sent[-1][1].split("Keep sending")[0].lower().replace("this channel", "")
    assert "copy_ids" not in Database.get_user_session(user.id)[1]["media_items"][-1]


def test_a_channel_removed_after_picking_is_skipped():
    user = FakeUser()
    _pick(user, 1, A, B)
    Database.remove_user_channel(user.id, B)

    message = run(_send_photo(user, _ctx(), "p1"))

    assert [p["channel_id"] for p in _pending(user)] == [A]
    assert "Queued for" not in message.sent[-1][1]
