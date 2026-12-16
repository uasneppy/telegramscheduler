"""Handler tests for uploads, editing, channels and the misc commands.

Each test reproduces a review finding end to end through the real handlers
(button presses, typed text, uploaded media) with the fakes in handler_helpers.
"""

import asyncio
import json
import os
import shutil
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
    # media.get_file() (used by some paths) goes through the same fake bot
    for value in kwargs.values():
        for media in (value if isinstance(value, list) else [value]):
            if isinstance(media, FakeMedia):
                media.get_file = (lambda m: (lambda *a, **k: ctx.bot.get_file(m.file_id)))(media)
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


@pytest.fixture(autouse=True)
def empty_uploads_dir():
    """Uploads are shared by all tests; start each test with none."""
    shutil.rmtree(UPLOADS_DIR, ignore_errors=True)
    yield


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


# --- 5. user text in Markdown messages ------------------------------------------------------

MD_NAME = "my_chan *best"


def test_description_edit_with_markdown_characters():
    user = FakeUser()
    _channel(user, name=MD_NAME)
    post_id = Database.add_post(user.id, _file(), mode=2, channel_id=CHANNEL)
    Database.update_user_session(user.id, BotStates.WAITING_DESCRIPTION_INPUT, {'editing_post_id': post_id})

    msg = run(send_text(user, "snake_case *star", FakeContext()))

    assert Database.get_post_by_id(post_id)['description'] == "snake_case *star"
    assert "Updated Successfully" in msg.texts()[-1]
    assert _mode(user) == BotStates.IDLE


def test_individual_schedule_edit_with_markdown_characters():
    user = FakeUser()
    _channel(user, name=MD_NAME)
    post_id = Database.add_post(user.id, _file(), description="under_score", mode=2, channel_id=CHANNEL,
                                scheduled_time=get_current_kyiv_time() + timedelta(days=1))
    Database.update_user_session(user.id, BotStates.WAITING_DATE_INPUT, {'editing_post_id': post_id})
    when = (get_current_kyiv_time() + timedelta(days=2)).strftime("%Y-%m-%d") + " 12:00"

    msg = run(send_text(user, when, FakeContext(scheduler=RecordingScheduler())))

    assert "Updated Successfully" in msg.texts()[-1]
    assert _mode(user) == BotStates.IDLE


def test_preview_caption_edit_with_markdown_characters():
    user = FakeUser()
    _channel(user)
    post_id = Database.add_post(user.id, _file(), mode=2, channel_id=CHANNEL)
    Database.update_user_session(user.id, BotStates.WAITING_CAPTION_EDIT, {'editing_post_id': post_id})

    msg = run(send_text(user, "a_b", FakeContext()))

    assert "updated successfully" in msg.texts()[-1]
    assert _mode(user) == BotStates.IDLE


@pytest.mark.parametrize("mode", [1, 2, 3])
def test_mode_prompt_with_markdown_channel_name(mode):
    user = FakeUser()
    _channel(user, name=MD_NAME)
    query = run(press(user, f"mode{mode}_channel_{CHANNEL}", FakeContext()))
    assert "Error" not in query.last_text()
    assert "my\\_chan" in query.last_text()


def test_channel_list_with_markdown_channel_name():
    user = FakeUser()
    _channel(user, name=MD_NAME)
    query = run(press(user, "channels_list", FakeContext()))
    assert "my\\_chan" in query.last_text()


def test_backup_names_are_escaped():
    from bot.handlers import handle_backup_name_input
    user = FakeUser()
    _channel(user)
    Database.add_post(user.id, _file(), mode=1, channel_id=CHANNEL,
                      scheduled_time=get_current_kyiv_time() + timedelta(days=1))
    Database.update_user_session(user.id, "waiting_backup_name")
    msg = run(send_text(user, "my_backup", FakeContext()))
    assert "Backup Created" in msg.texts()[-1]
    # Buttons carry the backup's id, not its name (names could be mis-parsed and overflow 64 bytes)
    backup_id = Database.get_user_backups(user.id)[0]['id']
    query = run(press(user, f"backup_open_{backup_id}", FakeContext()))
    assert "my\\_backup" in query.last_text()


# --- 7. caption length is checked when typed ----------------------------------------------

LONG = "x" * 1100


def test_editposts_caption_too_long_is_rejected():
    user = FakeUser()
    post_id = _scheduled_mode2_post(user)
    ctx = FakeContext(scheduler=RecordingScheduler())
    run(press(user, f"editposts_caption_{post_id}", ctx))
    msg = run(send_text(user, LONG, ctx))
    assert Database.get_post_by_id(post_id)['description'] == "orig"
    assert "1100" in msg.texts()[-1] and "1024" in msg.texts()[-1]
    assert _mode(user) == BotStates.EDIT_POST_CAPTION


def test_guided_caption_too_long_is_rejected():
    user = FakeUser()
    _channel(user)
    path = _file()
    Database.update_user_session(user.id, BotStates.MODE3_CAPTIONING, {
        'selected_channel_id': CHANNEL, 'current_caption_index': 0,
        'media_items': [{'file_path': path, 'media_type': 'photo'}],
    })
    msg = run(send_text(user, LONG, FakeContext()))
    assert Database.get_unscheduled_posts(user.id) == []
    assert "1100" in msg.texts()[-1]
    mode, session = Database.get_user_session(user.id)
    assert mode == BotStates.MODE3_CAPTIONING and session['current_caption_index'] == 0


@pytest.mark.parametrize("state,session_key", [
    (BotStates.WAITING_CAPTION_EDIT, 'editing_post_id'),
    (BotStates.WAITING_DESCRIPTION_INPUT, 'editing_post_id'),
])
def test_other_caption_inputs_reject_long_text(state, session_key):
    user = FakeUser()
    _channel(user)
    post_id = Database.add_post(user.id, _file(), description="orig", mode=2, channel_id=CHANNEL)
    Database.update_user_session(user.id, state, {session_key: post_id})
    msg = run(send_text(user, LONG, FakeContext()))
    assert Database.get_post_by_id(post_id)['description'] == "orig"
    assert "1100" in msg.texts()[-1]
    assert _mode(user) == state


def test_edit_captions_flow_rejects_long_text():
    user = FakeUser()
    _channel(user)
    post_id = Database.add_post(user.id, _file(), description="orig", mode=2, channel_id=CHANNEL,
                                scheduled_time=get_current_kyiv_time() + timedelta(days=1))
    Database.update_user_session(user.id, "awaiting_caption_input",
                                 {'post_id': post_id, 'channel_id': CHANNEL, 'post_index': 0})
    msg = run(send_text(user, LONG, FakeContext()))
    assert Database.get_post_by_id(post_id)['description'] == "orig"
    assert "1100" in msg.texts()[-1]


def test_mode2_media_caption_too_long_is_rejected():
    user = FakeUser()
    ctx = _media_ctx()
    _start_mode(user, 2, ctx)
    msg = run(_send_media(user, ctx, caption=LONG, **_photo("p1")))
    assert Database.get_unscheduled_posts(user.id) == []
    assert _user_files(user) == []
    assert "1100" in msg.texts()[-1]


def test_album_caption_typed_too_long_is_rejected(fast_albums):
    user = FakeUser()
    ctx = _media_ctx()
    _start_mode(user, 2, ctx)
    run(_send_album(user, ctx, [_photo("p1"), _photo("p2")]))
    msg = run(send_text(user, LONG, ctx))
    assert Database.get_unscheduled_posts(user.id)[0]['description'] is None
    assert "1100" in msg.texts()[-1]


# --- 8. removing a channel ---------------------------------------------------------------------

def test_remove_channel_asks_first_then_deletes_posts_and_jobs():
    user = FakeUser()
    _channel(user, name=MD_NAME)
    scheduled = Database.add_post(user.id, _file("s.jpg"), mode=1, channel_id=CHANNEL,
                                  scheduled_time=get_current_kyiv_time() + timedelta(hours=5))
    queued = Database.add_post(user.id, _file("q.jpg"), mode=1, channel_id=CHANNEL)
    sched = RecordingScheduler()
    ctx = FakeContext(scheduler=sched)

    query = run(press(user, f"remove_channel_{CHANNEL}", ctx))
    assert Database.user_has_channel(user.id, CHANNEL)
    text = query.last_text()
    assert "1 scheduled" in text and "1 queued" in text
    assert Database.get_post_by_id(scheduled)['status'] == 'pending'

    query = run(press(user, f"remove_channel_confirm_{CHANNEL}", ctx))
    assert not Database.user_has_channel(user.id, CHANNEL)
    assert Database.get_post_by_id(scheduled)['status'] == 'deleted'
    assert Database.get_post_by_id(queued)['status'] == 'deleted'
    assert ('cancel', scheduled) in sched.calls
    assert "removed" in query.last_text()


# --- 9. files without a post are cleaned up; quota errors are not retried -----------------------

def test_quota_rejection_is_not_retried_in_memory(monkeypatch):
    import config
    monkeypatch.setattr(config, 'MAX_USER_STORAGE_MB', 1)
    user = FakeUser()
    big = FakeTgFile(file_size=5 * 1024 * 1024)
    ctx = _media_ctx({"p1": big})
    _start_mode(user, 1, ctx)
    msg = run(_send_media(user, ctx, **_photo("p1")))
    assert big.bytearray_downloads == 0
    assert Database.get_unscheduled_posts(user.id) == []
    assert "quota" in msg.texts()[-1].lower()


def test_upload_without_post_row_is_removed():
    user = FakeUser()
    _channel(user)
    ctx = _media_ctx()
    # With-captions mode whose session lost its channel: no post can be created
    Database.update_user_session(user.id, BotStates.MODE2_PHOTOS, {'media_items': []})
    run(_send_media(user, ctx, **_photo("p1")))
    assert Database.get_unscheduled_posts(user.id) == []
    assert _user_files(user) == []


def test_too_big_error_names_20_mb():
    user = FakeUser()
    ctx = _media_ctx({"p1": FakeTgFile(fail=RuntimeError("File is too big"))})
    _start_mode(user, 1, ctx)

    async def get_file(file_id, *a, **k):
        raise RuntimeError("File is too big")
    ctx.bot.get_file = get_file
    msg = run(_send_media(user, ctx, document=FakeMedia("d1", mime_type="application/pdf", file_name="a.pdf")))
    reply = msg.texts()[-1]
    assert "20 MB" in reply and "50MB" not in reply


def _start_media_edit(user, post_id, ctx):
    run(press(user, f"editposts_media_{post_id}", ctx))


def test_replacing_media_deletes_old_file_unless_shared():
    user = FakeUser()
    post_id = _scheduled_mode2_post(user)
    old_path = Database.get_post_by_id(post_id)['file_path']
    other = Database.add_post(user.id, old_path, mode=1, channel_id=CHANNEL)  # shares the file
    ctx = _media_ctx()
    _start_media_edit(user, post_id, ctx)
    run(_send_media(user, ctx, **_photo("new1")))
    new_path = Database.get_post_by_id(post_id)['file_path']
    assert new_path != old_path and os.path.exists(new_path)
    assert os.path.exists(old_path)  # still used by the other post
    assert _mode(user) == BotStates.IDLE

    Database.delete_post(other, user.id)
    conn = Database.get_connection()
    conn.execute("DELETE FROM posts WHERE id = ?", (other,))
    conn.commit()
    conn.close()
    _start_media_edit(user, post_id, ctx)
    run(_send_media(user, ctx, **_photo("new2")))
    assert not os.path.exists(new_path)


def test_replacing_album_media_makes_single_post_and_removes_album_files():
    user = FakeUser()
    _channel(user)
    a, b = _file("a1.jpg"), _file("a2.jpg")
    bundle = json.dumps([{'file_path': a, 'media_type': 'photo'}, {'file_path': b, 'media_type': 'photo'}])
    post_id = Database.add_post(user.id, a, media_type='album', mode=2, channel_id=CHANNEL,
                                media_bundle_json=bundle,
                                scheduled_time=get_current_kyiv_time() + timedelta(days=1))
    ctx = _media_ctx()
    _start_media_edit(user, post_id, ctx)
    run(_send_media(user, ctx, **_photo("new1")))
    post = Database.get_post_by_id(post_id)
    assert post['media_type'] == 'photo' and post['media_bundle_json'] is None
    assert not os.path.exists(a) and not os.path.exists(b)


def test_failed_media_replacement_removes_new_file():
    user = FakeUser()
    post_id = _scheduled_mode2_post(user)
    ctx = _media_ctx()
    _start_media_edit(user, post_id, ctx)
    # The post disappears before the new media arrives
    conn = Database.get_connection()
    conn.execute("DELETE FROM posts WHERE id = ?", (post_id,))
    conn.commit()
    conn.close()
    msg = run(_send_media(user, ctx, **_photo("new1")))
    assert "Failed to replace" in msg.texts()[-1]
    assert _user_files(user) == []


# --- 10. bold that shows literal asterisks ---------------------------------------------------------

def test_retry_menu_uses_legacy_bold():
    from bot.handlers import retry_handler
    user = FakeUser()
    _channel(user)
    post_id = Database.add_post(user.id, _file(), mode=1, channel_id=CHANNEL)
    Database.mark_post_as_failed(post_id, "boom")
    msg = run(run_command(retry_handler, user, FakeContext()))
    assert "**" not in msg.texts()[-1]
    assert "*Failed Posts Recovery*" in msg.texts()[-1]


def test_invalid_time_example_is_formatted():
    user = FakeUser()
    _channel(user)
    post_id = Database.add_post(user.id, _file(), mode=2, channel_id=CHANNEL)
    Database.update_user_session(user.id, BotStates.WAITING_DATE_INPUT, {'editing_post_id': post_id})
    msg = run(send_text(user, "tomorrow", FakeContext()))
    kind, text, kwargs = msg.sent[-1]
    assert "`YYYY-MM-DD HH:MM`" in text and kwargs.get('parse_mode') == 'Markdown'
