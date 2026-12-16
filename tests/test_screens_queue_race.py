"""Bug 2: scheduling must not delete posts that joined the queue while it ran.

After scheduling, the handlers used to call Database.clear_queued_posts for every
channel involved - after awaits - which deleted (with their files) an album that
finished saving meanwhile, or a post unscheduled on the web board meanwhile.
Only the posts that were actually scheduled leave the queue, by getting a time.
"""

import os
import sys
from datetime import datetime

import pytest
import pytz

from handler_helpers import FakeContext, FakeUser, RecordingScheduler, press, run, send_text
from bot.database import Database
from bot.states import BotStates
from config import UPLOADS_DIR

KYIV = pytz.timezone('Europe/Kiev')
CH = "-1001"


def kyiv(*args):
    return KYIV.localize(datetime(*args))


@pytest.fixture
def set_now(monkeypatch):
    def _set(*args):
        now = kyiv(*args)
        for name, mod in list(sys.modules.items()):
            if (name == 'bot' or name.startswith('bot.')) and callable(getattr(mod, 'get_current_kyiv_time', None)):
                monkeypatch.setattr(mod, 'get_current_kyiv_time', lambda: now)
        return now
    return _set


@pytest.fixture
def user():
    u = FakeUser()
    Database.add_user_channel(u.id, CH, "Chan")
    Database.update_scheduling_config(u.id, 10, 20, 2)
    return u


def media(name):
    os.makedirs(UPLOADS_DIR, exist_ok=True)
    path = os.path.join(UPLOADS_DIR, name)
    with open(path, 'wb') as f:
        f.write(b'x')
    return path


def queue(user, n):
    return [Database.add_post(user.id, media(f"q{i}.jpg"), mode=1, channel_id=CH) for i in range(n)]


class RacingScheduler(RecordingScheduler):
    """While the handler awaits the scheduler, something else changes the queue.

    Like PostScheduler.schedule_posts, it returns the ids it scheduled.
    """

    def __init__(self, during):
        super().__init__()
        self.during = during
        self.result = None

    async def schedule_posts(self, post_ids, scheduled_times):
        await super().schedule_posts(post_ids, scheduled_times)
        self.result = self.during(post_ids)
        return list(post_ids)


def unschedule(post_id):
    conn = Database.get_connection()
    conn.execute('UPDATE posts SET scheduled_time = NULL WHERE id = ?', (post_id,))
    conn.commit()
    conn.close()


def run_flow(user, flow, ctx):
    if flow == "custom_date":
        Database.update_user_session(user.id, BotStates.WAITING_DATE_INPUT)
        return run(send_text(user, "2027-01-11 10:00 2", ctx))
    return run(press(user, flow, ctx))


FLOWS = ["schedule_current", "schedule_next_slot", "custom_date"]


@pytest.mark.parametrize("flow", FLOWS)
def test_post_added_while_scheduling_survives(user, set_now, flow):
    set_now(2027, 1, 10, 9, 0)
    ids = queue(user, 2)
    late_file = media("album_first.jpg")

    def album_finishes_saving(_ids):
        return Database.add_post(user.id, late_file, media_type='album', mode=2, channel_id=CH,
                                 media_bundle_json=f'[{{"file_path": "{late_file}", "media_type": "photo"}}]')

    ctx = FakeContext(scheduler=RacingScheduler(album_finishes_saving))
    run_flow(user, flow, ctx)
    late = ctx.scheduler.result
    post = Database.get_post_by_id(late)
    assert post is not None and post['status'] == 'pending' and post['scheduled_time'] is None
    assert os.path.exists(late_file)
    assert all(Database.get_post_by_id(i)['scheduled_time'] is not None for i in ids)


@pytest.mark.parametrize("flow", FLOWS)
def test_post_unscheduled_on_board_while_scheduling_survives(user, set_now, flow):
    set_now(2027, 1, 10, 9, 0)
    ids = queue(user, 2)

    def board_unschedules_first(post_ids):
        unschedule(post_ids[0])
        return post_ids[0]

    ctx = FakeContext(scheduler=RacingScheduler(board_unschedules_first))
    run_flow(user, flow, ctx)
    back = Database.get_post_by_id(ids[0])
    assert back is not None and back['status'] == 'pending' and back['scheduled_time'] is None
    assert os.path.exists(back['file_path'])
    assert Database.get_post_by_id(ids[1])['scheduled_time'] is not None


@pytest.mark.parametrize("flow", FLOWS)
def test_post_deleted_before_scheduling_is_not_counted(user, set_now, flow):
    """The summary counts the posts the scheduler really scheduled."""
    set_now(2027, 1, 10, 9, 0)
    ids = queue(user, 3)

    class SkippingScheduler(RecordingScheduler):
        async def schedule_posts(self, post_ids, scheduled_times):
            # As PostScheduler does for a post deleted meanwhile: skipped, not in the result
            kept = [(p, t) for p, t in zip(post_ids, scheduled_times) if p != ids[2]]
            await super().schedule_posts([p for p, _ in kept], [t for _, t in kept])
            return [p for p, _ in kept]

    ctx = FakeContext(scheduler=SkippingScheduler())
    result = run_flow(user, flow, ctx)
    text = result.last_text() if hasattr(result, 'last_text') else result.texts()[-1]
    assert 'scheduled 2 posts' in text
