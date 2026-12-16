"""Bug 10: edit buttons and edit prompts must not act on posts that are no longer pending.

A card or prompt stays on screen after its post was published, failed, deleted or
started sending. Pressing its buttons (or answering its prompt) must say the post
can't be changed any more (a failed one: use Retry) and change nothing.
"""

import os
from datetime import timedelta

import pytest

from editing_html_check import install
from handler_helpers import FakeContext, FakeUser, RecordingScheduler, press, run, send_text

from bot.database import Database
from bot.utils import get_current_kyiv_time
from bot.states import BotStates
from config import UPLOADS_DIR

CHANNEL = "-1001"
STALE = ["failed", "posted", "deleted", "sending"]


@pytest.fixture(autouse=True)
def html_checked(monkeypatch):
    install(monkeypatch)


@pytest.fixture
def user():
    u = FakeUser()
    Database.add_user_channel(u.id, CHANNEL, "Chan")
    return u


def _file(name):
    os.makedirs(UPLOADS_DIR, exist_ok=True)
    path = os.path.join(UPLOADS_DIR, name)
    with open(path, "wb") as f:
        f.write(b"x")
    return path


_names = iter(range(10_000))


def _post(user, status="pending"):
    when = get_current_kyiv_time() + timedelta(days=1)
    post_id = Database.add_post(user.id, _file(f"p{next(_names)}.jpg"), mode=2, channel_id=CHANNEL,
                                description="old caption", scheduled_time=when)
    _set_status(post_id, status)
    return post_id


def _set_status(post_id, status):
    conn = Database.get_connection()
    conn.execute("UPDATE posts SET status = ? WHERE id = ?", (status, post_id))
    conn.commit()
    conn.close()


def _row(post_id):
    conn = Database.get_connection()
    row = conn.execute("SELECT status, scheduled_time, description, file_path FROM posts WHERE id = ?",
                       (post_id,)).fetchone()
    conn.close()
    return row


def _refusal(query):
    """The text the bot answered a press with: its alert, else the edited message."""
    return query.alert() or query.last_text() or ""


def _assert_refused(text, status):
    assert "can't be changed" in text or "can't be deleted" in text, text
    if status == "failed":
        assert "Retry" in text


def _mode(user):
    return Database.get_user_session(user.id)[0]


# --- buttons ----------------------------------------------------------------------------


@pytest.mark.parametrize("status", STALE)
@pytest.mark.parametrize("data", [
    "editposts_postnext_{}", "editposts_schedquick_{}_1", "editposts_caption_{}", "editposts_media_{}",
    "editposts_schedule_{}", "editposts_schedcustom_{}", "edit_caption_{}", "edit_post_{}",
    "edit_schedule_{}", "edit_description_{}",
])
def test_stale_edit_button_changes_nothing(user, status, data):
    post_id = _post(user, status)
    before = _row(post_id)
    ctx = FakeContext(scheduler=RecordingScheduler())

    query = run(press(user, data.format(post_id), ctx))

    _assert_refused(_refusal(query), status)
    assert _row(post_id) == before
    assert ctx.scheduler.calls == []
    assert _mode(user) == BotStates.IDLE


@pytest.mark.parametrize("data", ["editposts_postnext_{}", "editposts_schedquick_{}_2"])
def test_pending_post_is_still_rescheduled(user, data):
    post_id = _post(user)
    ctx = FakeContext(scheduler=RecordingScheduler())
    query = run(press(user, data.format(post_id), ctx))
    assert "will be published" in query.alert() or "Rescheduled" in query.alert()
    assert ctx.scheduler.jobs[post_id] is not None


@pytest.mark.parametrize("status", ["posted", "deleted", "sending"])
@pytest.mark.parametrize("data", ["editposts_delete_{}", "editposts_confirmdelete_{}", "delete_post_{}"])
def test_stale_delete_button_changes_nothing(user, status, data):
    post_id = _post(user, status)
    before = _row(post_id)
    ctx = FakeContext(scheduler=RecordingScheduler())

    query = run(press(user, data.format(post_id), ctx))

    assert "can't be deleted" in _refusal(query) or "already deleted" in _refusal(query), _refusal(query)
    assert _row(post_id) == before
    assert os.path.exists(before[3])


@pytest.mark.parametrize("data", ["editposts_confirmdelete_{}", "delete_post_{}"])
@pytest.mark.parametrize("status", ["pending", "failed"])
def test_queued_or_failed_post_can_still_be_deleted(user, data, status):
    post_id = _post(user, status)
    run(press(user, data.format(post_id), FakeContext(scheduler=RecordingScheduler())))
    row = _row(post_id)
    assert row is None or row[0] == "deleted"


# --- prompts answered after the post moved on --------------------------------------------


def _publish(post_id):
    _set_status(post_id, "posted")


def test_editposts_caption_typed_after_publish(user):
    post_id = _post(user)
    ctx = FakeContext(scheduler=RecordingScheduler())
    run(press(user, f"editposts_caption_{post_id}", ctx))
    assert _mode(user) == BotStates.EDIT_POST_CAPTION
    _publish(post_id)

    msg = run(send_text(user, "new caption", ctx))

    assert "can't be changed" in msg.texts()[-1]
    assert _row(post_id)[2] == "old caption"
    assert _mode(user) == BotStates.IDLE


def test_editposts_custom_time_typed_after_delete(user):
    post_id = _post(user)
    ctx = FakeContext(scheduler=RecordingScheduler())
    run(press(user, f"editposts_schedcustom_{post_id}", ctx))
    before = _row(post_id)
    _set_status(post_id, "deleted")
    when = (get_current_kyiv_time() + timedelta(days=3)).strftime("%Y-%m-%d %H:%M")

    msg = run(send_text(user, when, ctx))

    assert "can't be changed" in msg.texts()[-1]
    assert _row(post_id)[1] == before[1]
    assert ctx.scheduler.calls == []
    assert _mode(user) == BotStates.IDLE


def test_editposts_media_sent_after_publish(user):
    from handler_helpers import FakeMessage, FakeUpdate
    from bot.handlers.editing import handle_editposts_media_input
    post_id = _post(user)
    run(press(user, f"editposts_media_{post_id}", FakeContext()))
    _publish(post_id)
    _, session = Database.get_user_session(user.id)
    new_file = _file("replacement.jpg")
    message = FakeMessage(user=user)

    handled = run(handle_editposts_media_input(FakeUpdate(user, message=message), user, new_file, "photo", session))

    assert handled
    assert "can't be changed" in message.texts()[-1]
    assert _row(post_id)[3] != new_file
    assert not os.path.exists(new_file)


def test_preview_caption_typed_after_publish(user):
    post_id = _post(user)
    run(press(user, f"edit_caption_{post_id}", FakeContext()))
    _publish(post_id)
    msg = run(send_text(user, "new caption", FakeContext()))
    assert "can't be changed" in msg.texts()[-1]
    assert _row(post_id)[2] == "old caption"
    assert _mode(user) == BotStates.IDLE


def test_description_typed_after_failure_points_to_retry(user):
    post_id = _post(user)
    run(press(user, f"edit_description_{post_id}", FakeContext()))
    _set_status(post_id, "failed")
    msg = run(send_text(user, "new caption", FakeContext()))
    assert "can't be changed" in msg.texts()[-1] and "Retry" in msg.texts()[-1]
    assert _row(post_id)[2] == "old caption"
    assert _mode(user) == BotStates.IDLE


def test_time_typed_after_publish(user):
    Database.update_scheduling_config(user.id, 0, 24, 1)
    post_id = _post(user)
    run(press(user, f"edit_schedule_{post_id}", FakeContext()))
    before = _row(post_id)
    _publish(post_id)
    when = (get_current_kyiv_time() + timedelta(days=3)).replace(hour=12).strftime("%Y-%m-%d %H:%M")
    ctx = FakeContext(scheduler=RecordingScheduler())
    msg = run(send_text(user, when, ctx))
    assert "can't be changed" in msg.texts()[-1]
    assert _row(post_id)[1] == before[1]
    assert ctx.scheduler.calls == []
    assert _mode(user) == BotStates.IDLE


def test_edit_captions_flow_caption_typed_after_publish(user):
    post_id = _post(user)
    Database.update_user_session(user.id, BotStates.AWAITING_CAPTION_INPUT,
                                 {'channel_id': CHANNEL, 'post_index': 0, 'post_id': post_id})
    _publish(post_id)
    msg = run(send_text(user, "new caption", FakeContext()))
    assert "can't be changed" in msg.texts()[-1]
    assert _row(post_id)[2] == "old caption"


def test_post_claimed_for_sending_after_the_check_is_not_changed(user, monkeypatch):
    """The write itself only touches a pending post, so a post claimed for sending after the check stays as it is."""
    post_id = _post(user)
    before = _row(post_id)
    real = Database.get_post_by_id

    def claimed_meanwhile(pid):
        post = real(pid)
        _set_status(pid, "sending")
        return post
    monkeypatch.setattr(Database, "get_post_by_id", staticmethod(claimed_meanwhile))
    ctx = FakeContext(scheduler=RecordingScheduler())

    query = run(press(user, f"editposts_postnext_{post_id}", ctx))

    assert "can't be changed" in query.alert()
    assert _row(post_id)[1] == before[1]
    assert ctx.scheduler.calls == []
