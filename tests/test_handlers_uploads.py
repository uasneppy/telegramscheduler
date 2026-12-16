"""Handler tests for uploads, editing, channels and the misc commands.

Each test reproduces a review finding end to end through the real handlers
(button presses, typed text, uploaded media) with the fakes in handler_helpers.
"""

import asyncio
import json
import os
from datetime import timedelta

import pytest

from handler_helpers import (
    FakeChat, FakeContext, FakeMessage, FakeUpdate, FakeUser, RecordingScheduler,
    press, run, run_command, send_text,
)

from bot.database import Database
from bot.utils import get_current_kyiv_time
from config import BotStates, UPLOADS_DIR

CHANNEL = "-1001"


def _channel(user, channel_id=CHANNEL, name="Chan"):
    Database.add_user_channel(user.id, channel_id, name)


def _file(name="a.jpg", data=b"x"):
    os.makedirs(UPLOADS_DIR, exist_ok=True)
    path = os.path.join(UPLOADS_DIR, name)
    with open(path, "wb") as f:
        f.write(data)
    return path


def _mode(user):
    return Database.get_user_session(user.id)[0]


def _all_texts(ctx, *messages):
    """Every text the bot sent: replies to the given messages and direct bot calls."""
    texts = []
    for m in messages:
        texts.extend(t for kind, t, _ in m.sent if kind == 'text')
    texts.extend(kw.get('text') for _, kw in ctx.bot.calls if 'text' in kw)
    return texts


# --- 1. /cancel only leaves the current step --------------------------------------

def test_cancel_keeps_queue_and_jobs():
    from bot.handlers import cancel_handler
    user = FakeUser()
    _channel(user)
    path = _file()
    queued = Database.add_post(user.id, path, mode=1, channel_id=CHANNEL)
    scheduled = Database.add_post(user.id, _file("b.jpg"), mode=1, channel_id=CHANNEL,
                                  scheduled_time=get_current_kyiv_time() + timedelta(hours=3))
    Database.update_user_session(user.id, BotStates.MODE1_PHOTOS, {'selected_channel_id': CHANNEL})
    sched = RecordingScheduler()
    ctx = FakeContext(scheduler=sched)

    msg = run(run_command(cancel_handler, user, ctx))

    assert _mode(user) == BotStates.IDLE
    assert Database.get_post_by_id(queued)['status'] == 'pending'
    assert os.path.exists(path)
    assert Database.get_post_by_id(scheduled)['status'] == 'pending'
    # No job was touched and the queue was not cleared
    assert not any(c[0] in ('cancel', 'cancel_user_posts', 'cancel_post_job') for c in sched.calls)
    reply = msg.texts()[-1]
    assert "cleared" not in reply.lower()
    assert "not touched" in reply or "kept" in reply


def test_cancel_discards_unsaved_guided_uploads_only():
    from bot.handlers import cancel_handler
    user = FakeUser()
    _channel(user)
    saved_path = _file("saved.jpg")
    saved = Database.add_post(user.id, saved_path, mode=3, channel_id=CHANNEL)
    loose_path = _file("loose.jpg")
    Database.update_user_session(user.id, BotStates.MODE3_CAPTIONING, {
        'selected_channel_id': CHANNEL,
        'media_items': [{'file_path': saved_path, 'media_type': 'photo', 'post_id': saved},
                        {'file_path': loose_path, 'media_type': 'photo'}],
    })

    run(run_command(cancel_handler, user, FakeContext(scheduler=RecordingScheduler())))

    assert os.path.exists(saved_path)
    assert Database.get_post_by_id(saved)['status'] == 'pending'
    assert not os.path.exists(loose_path)


# --- 2. picking a channel for an upload mode never deletes the queue ------------------

@pytest.mark.parametrize("mode", [1, 2, 3])
def test_entering_mode_keeps_existing_queue(mode):
    user = FakeUser()
    _channel(user)
    path = _file()
    post_id = Database.add_post(user.id, path, mode=mode, channel_id=CHANNEL)

    query = run(press(user, f"mode{mode}_channel_{CHANNEL}", FakeContext()))

    assert Database.get_post_by_id(post_id)['status'] == 'pending'
    assert os.path.exists(path)
    assert "already has 1 queued post" in query.last_text()


# --- 3. edit states end after a successful edit ---------------------------------------

def _scheduled_mode2_post(user, description="orig"):
    _channel(user)
    return Database.add_post(user.id, _file(), description=description, mode=2, channel_id=CHANNEL,
                             scheduled_time=get_current_kyiv_time() + timedelta(days=1))


def test_caption_edit_from_menu_returns_to_menu():
    user = FakeUser()
    post_id = _scheduled_mode2_post(user)
    ctx = FakeContext(scheduler=RecordingScheduler())
    run(press(user, f"editposts_channel_{CHANNEL}", ctx))
    run(press(user, f"editposts_caption_{post_id}", ctx))

    run(send_text(user, "New caption", ctx))
    assert Database.get_post_by_id(post_id)['description'] == "New caption"
    mode, session = Database.get_user_session(user.id)
    assert mode == BotStates.EDIT_POSTS_MENU
    assert session.get('edit_post_ids') == [post_id]
    assert 'editing_post_id' not in session

    run(send_text(user, "oops this was meant for something else", ctx))
    assert Database.get_post_by_id(post_id)['description'] == "New caption"


def test_caption_edit_without_menu_returns_to_idle():
    user = FakeUser()
    post_id = _scheduled_mode2_post(user)
    ctx = FakeContext(scheduler=RecordingScheduler())
    run(press(user, f"editposts_caption_{post_id}", ctx))
    run(send_text(user, "New caption", ctx))
    assert _mode(user) == BotStates.IDLE
    run(send_text(user, "something else", ctx))
    assert Database.get_post_by_id(post_id)['description'] == "New caption"


def test_custom_schedule_edit_ends_state():
    user = FakeUser()
    post_id = _scheduled_mode2_post(user)
    sched = RecordingScheduler()
    ctx = FakeContext(scheduler=sched)
    run(press(user, f"editposts_channel_{CHANNEL}", ctx))
    run(press(user, f"editposts_schedcustom_{post_id}", ctx))
    when = (get_current_kyiv_time() + timedelta(days=2)).strftime("%Y-%m-%d %H:%M")
    run(send_text(user, when, ctx))
    assert Database.get_post_by_id(post_id)['scheduled_time'].strftime("%Y-%m-%d %H:%M") == when
    assert _mode(user) == BotStates.EDIT_POSTS_MENU


# --- 4. custom time must be in the future ------------------------------------------------

def test_custom_schedule_rejects_past_time():
    user = FakeUser()
    post_id = _scheduled_mode2_post(user)
    before = Database.get_post_by_id(post_id)['scheduled_time']
    sched = RecordingScheduler()
    ctx = FakeContext(scheduler=sched)
    run(press(user, f"editposts_schedcustom_{post_id}", ctx))
    past = (get_current_kyiv_time() - timedelta(hours=2)).strftime("%Y-%m-%d %H:%M")

    msg = run(send_text(user, past, ctx))

    assert Database.get_post_by_id(post_id)['scheduled_time'] == before
    assert not any(c[0] == 'schedule' for c in sched.calls)
    assert "future" in msg.texts()[-1]
    # Still waiting for a valid time
    assert _mode(user) == BotStates.EDIT_POST_SCHEDULE


# --- media upload fakes -------------------------------------------------------------------

class FakeTgFile:
    """What bot.get_file returns: downloads write `data` to disk."""

    def __init__(self, data=b"media", file_size=None, fail=None):
        self.data = data
        self.file_size = len(data) if file_size is None else file_size
        self.fail = fail
        self.bytearray_downloads = 0

    async def download_to_drive(self, path):
        if self.fail:
            raise self.fail
        with open(path, "wb") as f:
            f.write(self.data)

    async def download_as_bytearray(self):
        self.bytearray_downloads += 1
        if self.fail:
            raise self.fail
        return bytearray(self.data)


class FakeMedia:
    """A PhotoSize / Video / Document / Audio attached to a message."""

    def __init__(self, file_id, mime_type=None, file_name=None):
        self.file_id = file_id
        self.file_unique_id = file_id
        self.mime_type = mime_type
        self.file_name = file_name


class Entity:
    def __init__(self, type, offset, length):
        self.type, self.offset, self.length = type, offset, length
        self.url = self.user = self.language = self.custom_emoji_id = None


def _media_ctx(files=None, scheduler=None):
    """A context whose bot serves get_file from `files` (file_id -> FakeTgFile)."""
    ctx = FakeContext(scheduler=scheduler)
    files = files if files is not None else {}

    async def get_file(file_id, *args, **kwargs):
        return files.setdefault(file_id, FakeTgFile())
    ctx.bot.get_file = get_file
    ctx.files = files
    return ctx


async def _send_media(user, ctx, **kwargs):
    from bot.handlers import media_handler
    message = FakeMessage(user=user, **kwargs)
    await media_handler(FakeUpdate(user, message=message), ctx)
    return message


def _photo(file_id):
    return {'photo': [FakeMedia(file_id)]}


def _user_files(user):
    found = []
    for root, _dirs, files in os.walk(UPLOADS_DIR):
        if str(user.id) in root.split(os.sep):
            found.extend(os.path.join(root, f) for f in files)
    return found


def _start_mode(user, mode, ctx=None):
    _channel(user)
    run(press(user, f"mode{mode}_channel_{CHANNEL}", ctx or FakeContext()))


async def _send_album(user, ctx, items, group_id="g1"):
    """Send album messages and wait until the album has been processed."""
    sent = []
    for kwargs in items:
        sent.append(await _send_media(user, ctx, media_group_id=group_id, **kwargs))
    for _ in range(200):
        if not ctx.user_data.get('media_groups'):
            break
        await asyncio.sleep(0.01)
    return sent


@pytest.fixture
def fast_albums(monkeypatch):
    import bot.handlers.uploads as uploads
    monkeypatch.setattr(uploads, 'ALBUM_DEBOUNCE_SECONDS', 0.02)


def _album_reply(sent):
    return sent[0].texts()[-1]


# --- 6. albums ----------------------------------------------------------------------------

def test_album_caption_and_entities_become_post_caption(fast_albums):
    user = FakeUser()
    ctx = _media_ctx()
    _start_mode(user, 2, ctx)
    bold = Entity('bold', 0, 4)
    sent = run(_send_album(user, ctx, [
        dict(caption="Bold album *text*", caption_entities=[bold], **_photo("p1")),
        _photo("p2"),
    ]))
    posts = Database.get_unscheduled_posts(user.id)
    assert len(posts) == 1
    post = Database.get_post_by_id(posts[0]['id'])
    assert post['media_type'] == 'album'
    assert post['description'] == "Bold album *text*"
    assert json.loads(Database.get_connection().execute(
        'SELECT caption_entities FROM posts WHERE id = ?', (post['id'],)).fetchone()[0])[0]['type'] == 'bold'
    assert "Bold album" in _album_reply(sent)


def test_typed_album_caption_replaces_album_caption_and_entities(fast_albums):
    user = FakeUser()
    ctx = _media_ctx()
    _start_mode(user, 2, ctx)
    run(_send_album(user, ctx, [
        dict(caption="first", caption_entities=[Entity('bold', 0, 5)], **_photo("p1")),
        _photo("p2"),
    ]))
    run(send_text(user, "second", ctx))
    post_id = Database.get_unscheduled_posts(user.id)[0]['id']
    row = Database.get_connection().execute(
        'SELECT description, caption_entities FROM posts WHERE id = ?', (post_id,)).fetchone()
    assert row == ("second", None)


def test_album_documents_saved_as_separate_posts(fast_albums):
    user = FakeUser()
    ctx = _media_ctx()
    _start_mode(user, 2, ctx)
    sent = run(_send_album(user, ctx, [
        _photo("p1"), _photo("p2"),
        {'document': FakeMedia("d1", mime_type="application/pdf", file_name="a.pdf"), 'caption': "the pdf"},
    ]))
    posts = sorted(Database.get_unscheduled_posts(user.id), key=lambda p: p['id'])
    assert [p['media_type'] for p in posts] == ['album', 'document']
    assert posts[1]['description'] == "the pdf"
    reply = _album_reply(sent)
    assert "separate post" in reply


def test_album_left_with_one_item_is_a_single_post(fast_albums):
    user = FakeUser()
    ctx = _media_ctx()
    _start_mode(user, 2, ctx)
    run(_send_album(user, ctx, [
        dict(caption="solo", **_photo("p1")),
        {'document': FakeMedia("d1", mime_type="application/zip", file_name="a.zip")},
    ]))
    posts = sorted(Database.get_unscheduled_posts(user.id), key=lambda p: p['id'])
    assert [p['media_type'] for p in posts] == ['photo', 'document']
    assert posts[0]['description'] == "solo"
    assert Database.get_post_by_id(posts[0]['id'])['media_bundle_json'] is None


def test_album_item_download_failure_is_reported(fast_albums):
    user = FakeUser()
    ctx = _media_ctx({"p3": FakeTgFile(fail=RuntimeError("network down"))})
    _start_mode(user, 2, ctx)
    sent = run(_send_album(user, ctx, [_photo("p1"), _photo("p2"), _photo("p3")]))
    post = Database.get_unscheduled_posts(user.id)[0]
    assert len(json.loads(Database.get_post_by_id(post['id'])['media_bundle_json'])) == 2
    reply = _album_reply(sent)
    assert "Item 3" in reply and "network down" in reply


def test_album_quota_rejection_is_reported_not_retried(fast_albums, monkeypatch):
    import config
    monkeypatch.setattr(config, 'MAX_USER_STORAGE_MB', 1)
    user = FakeUser()
    big = FakeTgFile(file_size=5 * 1024 * 1024)
    ctx = _media_ctx({"p2": big})
    _start_mode(user, 2, ctx)
    sent = run(_send_album(user, ctx, [_photo("p1"), _photo("p2"), _photo("p3")]))
    assert big.bytearray_downloads == 0
    assert "quota" in _album_reply(sent).lower()


def test_album_does_not_revive_mode_after_cancel(fast_albums, monkeypatch):
    from bot.handlers import cancel_handler
    import bot.handlers.uploads as uploads
    monkeypatch.setattr(uploads, 'ALBUM_DEBOUNCE_SECONDS', 0.2)
    user = FakeUser()
    ctx = _media_ctx()
    _start_mode(user, 2, ctx)

    async def scenario():
        await _send_media(user, ctx, media_group_id="g", **_photo("p1"))
        await _send_media(user, ctx, media_group_id="g", **_photo("p2"))
        await run_command(cancel_handler, user, ctx)
        for _ in range(200):
            if not ctx.user_data.get('media_groups'):
                break
            await asyncio.sleep(0.01)
    run(scenario())
    assert _mode(user) == BotStates.IDLE
    # The album the user sent is still saved
    assert [p['media_type'] for p in Database.get_unscheduled_posts(user.id)] == ['album']


def test_overlapping_albums_both_recorded_in_session(fast_albums, monkeypatch):
    user = FakeUser()
    ctx = _media_ctx()
    _start_mode(user, 2, ctx)

    async def scenario():
        for gid, ids in (("a", ("p1", "p2")), ("b", ("p3", "p4"))):
            for fid in ids:
                await _send_media(user, ctx, media_group_id=gid, **_photo(fid))
        for _ in range(200):
            if not ctx.user_data.get('media_groups'):
                break
            await asyncio.sleep(0.01)
    run(scenario())
    mode, session = Database.get_user_session(user.id)
    assert mode == BotStates.MODE2_PHOTOS
    album_ids = sorted(p['id'] for p in Database.get_unscheduled_posts(user.id))
    assert len(album_ids) == 2
    assert sorted(i['post_id'] for i in session['media_items']) == album_ids
    assert session['pending_album_post_id'] in album_ids


def test_caption_typed_while_album_downloads_is_used(fast_albums, monkeypatch):
    import bot.handlers.uploads as uploads
    monkeypatch.setattr(uploads, 'ALBUM_DEBOUNCE_SECONDS', 0.2)
    user = FakeUser()
    ctx = _media_ctx()
    _start_mode(user, 2, ctx)

    async def scenario():
        await _send_media(user, ctx, media_group_id="g", **_photo("p1"))
        await _send_media(user, ctx, media_group_id="g", **_photo("p2"))
        msg = await send_text(user, "late caption", ctx)
        for _ in range(200):
            if not ctx.user_data.get('media_groups'):
                break
            await asyncio.sleep(0.01)
        return msg
    msg = run(scenario())
    assert "not sure" not in msg.texts()[-1]
    post = Database.get_unscheduled_posts(user.id)[0]
    assert post['description'] == "late caption"
