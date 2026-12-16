"""Bug 5: catch-up after downtime is paced to Telegram's flood limits.

- Overdue posts found at startup, and overdue posts the 5-minute monitor re-arms, are
  spread over time by their size: an album of N counts as N messages, about 20 messages
  a minute per channel, while different channels go out side by side.
- Every channel send passes a per-chat pacing gate (20 messages per rolling minute, one
  send a second), so posts that come due together don't trip the limit.
- A RetryAfter is waited out and the send repeated; it doesn't use up the post's retries.
- The monitor sends one summary message per user, not one per post.
"""

import asyncio
import itertools
import json
from collections import deque
from datetime import timedelta
from types import SimpleNamespace

import pytest
from publisher_fakes import USER, FakeBot, album_columns, insert_post, publisher, row
from telegram.error import RetryAfter

from bot import scheduler as scheduler_module
from bot.utils import get_current_kyiv_time

OTHER_CHANNEL = "-1005555555555"


class Clock:
    """A fake monotonic clock that asyncio.sleep advances."""

    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now


@pytest.fixture
def clock(monkeypatch):
    clock = Clock()
    real_sleep = asyncio.sleep

    async def advance(seconds, *args, **kwargs):
        clock.now += max(0.0, seconds)
        await real_sleep(0)

    monkeypatch.setattr(scheduler_module, "time", SimpleNamespace(monotonic=clock.monotonic))
    monkeypatch.setattr(asyncio, "sleep", advance)
    return clock


class FloodLimitedBot(FakeBot):
    """Answers RetryAfter when a chat gets more than 20 messages in 60 s (as Telegram does)."""

    def __init__(self, clock, **kwargs):
        super().__init__(**kwargs)
        self.clock = clock
        self.window = {}
        self.refused = 0
        self.sent_at = []

    async def _channel_send(self, method, chat_id, count=1, **kwargs):
        q = self.window.setdefault(chat_id, deque())
        t = self.clock.now
        while q and t - q[0] >= 60:
            q.popleft()
        if len(q) + count > 20:
            self.refused += 1
            raise RetryAfter(int(60 - (t - q[0])) + 1)
        q.extend([t] * count)
        self.sent_at.append((t, chat_id, count))
        return await super()._channel_send(method, chat_id, count=count, **kwargs)


# --- the pacing gate ------------------------------------------------------------------------


def test_gate_keeps_a_chat_under_twenty_messages_a_minute(clock):
    p = publisher()
    granted = []

    async def scenario():
        for size in [1] * 12 + [4, 4, 10, 1, 1]:
            await p._wait_for_send_slot("-1001", size)
            granted.append((clock.now, size))

    asyncio.run(scenario())

    for i, (t, _) in enumerate(granted):
        in_window = sum(size for t2, size in granted[:i + 1] if t - t2 < 60)
        assert in_window <= 20
        if i:
            assert t - granted[i - 1][0] >= 1.0


def test_gate_lets_other_chats_go_meanwhile(clock):
    p = publisher()

    async def scenario():
        await p._wait_for_send_slot("-1001", 10)
        await p._wait_for_send_slot("-1001", 10)
        start = clock.now
        await p._wait_for_send_slot("-1002", 1)
        return clock.now - start

    assert asyncio.run(scenario()) < 1.0


@pytest.mark.filterwarnings("ignore:.*retry_after")
def test_twenty_five_posts_due_together_go_out_without_a_flood_refusal(clock):
    posts = [insert_post(get_current_kyiv_time()) for _ in range(25)]
    bot = FloodLimitedBot(clock)
    p = publisher(bot)

    async def scenario():
        for post_id in posts:
            await p._post_to_channel(post_id)

    asyncio.run(scenario())

    assert [row(post_id)["status"] for post_id in posts] == ["posted"] * 25
    assert bot.refused == 0


@pytest.mark.filterwarnings("ignore:.*retry_after")
def test_flood_refusals_are_waited_out_not_counted_as_failures(clock):
    post_id = insert_post(get_current_kyiv_time())
    bot = FakeBot(errors={"send_photo": [RetryAfter(30) for _ in range(6)]})

    asyncio.run(publisher(bot)._post_to_channel(post_id))

    assert bot.sends() == ["send_photo"] * 7
    assert row(post_id)["status"] == "posted"


@pytest.mark.filterwarnings("ignore:.*retry_after")
def test_endless_flood_refusals_fail_after_an_hour_with_a_clear_reason(clock):
    post_id = insert_post(get_current_kyiv_time())
    bot = FakeBot(errors={"send_photo": [RetryAfter(900) for _ in range(10)]})

    asyncio.run(publisher(bot)._post_to_channel(post_id))

    after = row(post_id)
    assert after["status"] == "failed"
    assert "Rate Limit" in bot.texts()[0]
    assert len(bot.sends()) <= 5


# --- spreading catch-up jobs --------------------------------------------------------------


def _run_dates(p, posts):
    return [p.scheduler.get_job(f"post_{post_id}").run_date for post_id in posts]


def test_startup_spreads_overdue_posts_by_their_size():
    past = get_current_kyiv_time() - timedelta(hours=5)
    sizes = [4, 4, 1, 10, 1, 2]
    posts = [insert_post(past + timedelta(minutes=i), **(album_columns(size) if size > 1 else {}))
             for i, size in enumerate(sizes)]
    other = insert_post(past, channel_id=OTHER_CHANNEL)
    p = publisher()

    p._schedule_existing_posts()

    dates = _run_dates(p, posts)
    for i in range(1, len(posts)):
        assert (dates[i] - dates[i - 1]).total_seconds() >= 3 * sizes[i - 1]
    # The other channel doesn't queue behind this one
    assert _run_dates(p, [other])[0] - dates[0] < timedelta(seconds=3)
    # 60 albums of four would need 12 minutes; here 22 messages take about a minute
    assert dates[-1] - dates[0] < timedelta(minutes=2)
    assert [row(post_id)["scheduled_time"] for post_id in posts] == dates


@pytest.mark.filterwarnings("ignore:.*retry_after")
def test_sixty_overdue_albums_at_startup_all_go_out(clock):
    past = get_current_kyiv_time() - timedelta(hours=2)
    posts = [insert_post(past, **album_columns(4)) for _ in range(60)]
    bot = FloodLimitedBot(clock)
    p = publisher(bot)
    p._schedule_existing_posts()
    jobs = sorted((p.scheduler.get_job(f"post_{post_id}") for post_id in posts), key=lambda job: job.run_date)
    start = jobs[0].run_date

    async def scenario():
        for job in jobs:
            # Each job fires at its own time on the fake clock
            clock.now = max(clock.now, 1000.0 + (job.run_date - start).total_seconds())
            await job.func(*job.args, **job.kwargs)

    asyncio.run(scenario())

    assert [row(post_id)["status"] for post_id in posts] == ["posted"] * 60
    assert bot.refused == 0


def test_monitor_spreads_rearmed_posts_and_sends_one_summary():
    past = get_current_kyiv_time() - timedelta(hours=5)
    posts = [insert_post(past - timedelta(minutes=i)) for i in range(30)]
    bot = FakeBot()
    p = publisher(bot)

    asyncio.run(p._monitor_scheduled_posts())

    dates = sorted(_run_dates(p, posts))
    assert len(set(dates)) == 30
    assert all((b - a).total_seconds() >= 3 for a, b in itertools.pairwise(dates))
    [summary] = bot.texts(USER)
    assert "30 posts" in summary
    assert len(bot.messages) == 1


def test_monitor_summary_is_per_user():
    past = get_current_kyiv_time() - timedelta(hours=1)
    for user_id in (USER, USER, 2):
        insert_post(past, user_id=user_id, channel_id="-100200" if user_id == 2 else "-1001234567890")
    bot = FakeBot()

    asyncio.run(publisher(bot)._monitor_scheduled_posts())

    assert sorted(chat for chat, _, _ in bot.messages) == [USER, 2]


def test_album_size_is_read_from_its_bundle():
    bundle = json.dumps([{"file_path": "a", "media_type": "photo"}] * 7)
    assert scheduler_module._message_count({"media_type": "album", "media_bundle_json": bundle}) == 7
    assert scheduler_module._message_count({"media_type": "album", "media_bundle_json": "not json"}) == 1
    assert scheduler_module._message_count({"media_type": "photo"}) == 1
