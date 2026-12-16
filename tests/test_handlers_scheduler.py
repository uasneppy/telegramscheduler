"""The publisher (PostScheduler._post_to_channel and its jobs) and the per-user update processor.

- A send whose outcome is unknown (the request may have reached Telegram) is never repeated:
  the post is marked failed with a reason that says to check the channel first.
- A send that certainly never left (connect error, pool timeout) and flood control are retried.
- Nothing after a successful send can lead back to sending.
- A job only sends the post at the time it was armed for; a board or Telegram edit that moved
  the post in the meantime wins.
- Moving a post to a past time drops its old job.
- Recurring posts keep their Kyiv wall-clock time across DST changes.
- Updates run concurrently across users and strictly in order per user.
"""

import asyncio
import os
import sqlite3
import sys
from datetime import datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
import pytz
import telegram
from telegram.error import BadRequest, NetworkError, RetryAfter, TimedOut

import config
from bot import scheduler as scheduler_module
from bot.database import Database, serialize_dt
from bot.scheduler import PostScheduler
from bot.update_processor import PerUserUpdateProcessor
from bot.utils import get_current_kyiv_time
from handler_helpers import check_legacy_markdown

KYIV = pytz.timezone("Europe/Kiev")
USER = 1
CHANNEL = "-1001"


# --- fakes ---------------------------------------------------------------------------------


class FakeJobs:
    """The APScheduler calls the publisher makes, recorded instead of run."""

    running = True

    def __init__(self):
        self.jobs = {}

    def get_jobs(self):
        return list(self.jobs.values())

    def get_job(self, job_id):
        return self.jobs.get(job_id)

    def add_job(self, func, trigger=None, args=None, kwargs=None, id=None, **rest):
        run_date = trigger.run_date if hasattr(trigger, "run_date") else rest["run_date"]
        self.jobs[id] = SimpleNamespace(id=id, func=func, run_date=run_date, args=args, kwargs=kwargs or {})

    def remove_job(self, job_id):
        del self.jobs[job_id]


class ChannelBot:
    """send_photo raises the queued errors in turn, then succeeds; every attempt is counted."""

    def __init__(self, errors=()):
        self.errors = list(errors)
        self.attempts = 0
        self.messages = []

    async def send_photo(self, chat_id, photo, **kwargs):
        self.attempts += 1
        if self.errors:
            raise self.errors.pop(0)

    async def send_media_group(self, chat_id, media, **kwargs):
        await self.send_photo(chat_id, media)

    async def send_message(self, chat_id, text, **kwargs):
        if kwargs.get("parse_mode") == "Markdown":
            check_legacy_markdown(text)
        self.messages.append((chat_id, text, kwargs))


def _publisher(bot=None):
    # Skipping __init__ avoids building APScheduler and a real Bot.
    publisher = PostScheduler.__new__(PostScheduler)
    publisher.scheduler = FakeJobs()
    publisher.bot = bot or ChannelBot()
    return publisher


@pytest.fixture
def sleeps(monkeypatch):
    """Record asyncio.sleep calls instead of waiting."""
    waited = []

    async def fake_sleep(seconds, *args, **kwargs):
        waited.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    return waited


def _post(scheduled=None, **cols):
    """A pending photo post in the user's channel, with a real media file."""
    Database.add_user_channel(USER, CHANNEL, "Alpha")
    os.makedirs(config.UPLOADS_DIR, exist_ok=True)
    path = os.path.join(config.UPLOADS_DIR, f"photo_{len(os.listdir(config.UPLOADS_DIR))}.jpg")
    with open(path, "wb") as f:
        f.write(b"jpeg")
    fields = {"user_id": USER, "file_path": path, "media_type": "photo", "mode": 1, "status": "pending",
              "channel_id": CHANNEL, "scheduled_time": serialize_dt(scheduled), **cols}
    conn = Database.get_connection()
    cur = conn.execute(
        f"INSERT INTO posts ({', '.join(fields)}) VALUES ({', '.join('?' * len(fields))})",
        list(fields.values()),
    )
    conn.commit()
    post_id = cur.lastrowid
    conn.close()
    return post_id


def _error(cls, cause, *args):
    err = cls(*args)
    err.__cause__ = cause
    return err


def _row(post_id):
    return Database.get_post_by_id(post_id)


def _retry_buttons(message):
    markup = message[2].get("reply_markup")
    return [b.callback_data for row in markup.inline_keyboard for b in row] if markup else []


# --- finding 1: no second send when the first may have arrived ------------------------------

MAYBE_DELIVERED = {
    "read timeout": lambda: _error(TimedOut, httpx.ReadTimeout("timed out")),
    "write timeout": lambda: _error(TimedOut, httpx.WriteTimeout("timed out")),
    "timeout, cause unknown": lambda: TimedOut(),
    "connection dropped": lambda: _error(NetworkError, httpx.ReadError("reset"), "httpx.ReadError: reset"),
    "server hung up": lambda: _error(
        NetworkError, httpx.RemoteProtocolError("closed"), "httpx.RemoteProtocolError: closed"
    ),
    "bad gateway": lambda: NetworkError("Bad Gateway"),
}


@pytest.mark.parametrize("failure", MAYBE_DELIVERED)
def test_send_that_may_have_reached_telegram_is_not_repeated(sleeps, failure):
    post_id = _post(get_current_kyiv_time())
    bot = ChannelBot([MAYBE_DELIVERED[failure]()])

    asyncio.run(_publisher(bot)._post_to_channel(post_id))

    assert bot.attempts == 1
    row = _row(post_id)
    assert row["status"] == "failed"
    assert "may already be in the channel" in row["failure_reason"]
    assert "press Retry" in row["failure_reason"]
    [notice] = bot.messages
    assert "may already be in the channel" in notice[1]
    assert f"retry_post_{post_id}" in _retry_buttons(notice)


NEVER_SENT = {
    "connect timeout": lambda: _error(TimedOut, httpx.ConnectTimeout("timed out")),
    "pool timeout": lambda: _error(
        TimedOut, httpx.PoolTimeout("pool"),
        "Pool timeout: All connections in the connection pool are occupied. Request was *not* sent to Telegram.",
    ),
    "connect error": lambda: _error(NetworkError, httpx.ConnectError("refused"), "httpx.ConnectError: refused"),
    "flood control": lambda: RetryAfter(7),
}


# PTB 22 warns about RetryAfter's int form when the error is built
@pytest.mark.filterwarnings("ignore:.*retry_after")
@pytest.mark.parametrize("failure", NEVER_SENT)
def test_send_that_never_left_is_retried_once_and_published(sleeps, failure):
    post_id = _post(get_current_kyiv_time())
    bot = ChannelBot([NEVER_SENT[failure]()])

    asyncio.run(_publisher(bot)._post_to_channel(post_id))

    assert bot.attempts == 2
    assert _row(post_id)["status"] == "posted"
    if failure == "flood control":
        assert 8 in sleeps


def test_rejected_send_is_not_retried(sleeps):
    post_id = _post(get_current_kyiv_time())
    bot = ChannelBot([BadRequest("Chat not found")])

    asyncio.run(_publisher(bot)._post_to_channel(post_id))

    assert bot.attempts == 1
    assert _row(post_id)["status"] == "failed"


def test_error_after_a_successful_send_never_sends_again(sleeps, monkeypatch):
    post_id = _post(get_current_kyiv_time(), is_recurring=1, recurring_interval_hours=24)

    def locked(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(Database, "increment_recurring_post_count", staticmethod(locked))
    bot = ChannelBot()

    asyncio.run(_publisher(bot)._post_to_channel(post_id))

    assert bot.attempts == 1
    row = _row(post_id)
    assert row["status"] == "failed"
    assert row["failure_reason"].startswith("Published to the channel")


def test_unexpected_error_inside_the_send_is_not_repeated(sleeps):
    post_id = _post(get_current_kyiv_time())
    bot = ChannelBot([ValueError("could not read the reply")])

    asyncio.run(_publisher(bot)._post_to_channel(post_id))

    assert bot.attempts == 1
    assert "may already be in the channel" in _row(post_id)["failure_reason"]


def test_album_that_may_have_reached_telegram_says_to_check_the_channel(sleeps):
    import json
    photo = _row(_post())["file_path"]
    post_id = _post(get_current_kyiv_time(), media_type="album",
                    media_bundle_json=json.dumps([{"file_path": photo, "media_type": "photo"}]))
    bot = ChannelBot([_error(TimedOut, httpx.ReadTimeout("timed out"))])

    asyncio.run(_publisher(bot)._post_to_channel(post_id))

    assert bot.attempts == 1
    assert "may already be in the channel" in _row(post_id)["failure_reason"]


# --- finding 2: a job sends only at the time it was armed for ---------------------------------


def _arm(publisher, post_id, when):
    assert publisher._schedule_single_post(post_id, when) is True
    return publisher.scheduler.get_job(f"post_{post_id}")


def _fire(job):
    return asyncio.run(job.func(*job.args, **job.kwargs))


def test_job_carries_the_time_it_was_armed_for():
    when = get_current_kyiv_time() + timedelta(hours=1)
    post_id = _post(when)
    job = _arm(_publisher(), post_id, when)

    assert job.args == [post_id]
    assert job.kwargs == {"scheduled_for": when}


def test_post_moved_while_its_job_fires_is_left_for_its_new_job(sleeps):
    fired_at = get_current_kyiv_time() - timedelta(seconds=1)
    post_id = _post(fired_at)
    publisher = _publisher()
    old_job = SimpleNamespace(func=publisher._post_to_channel, args=[post_id], kwargs={"scheduled_for": fired_at})

    # The board moves the post to tomorrow in the window between the job firing and its claim
    tomorrow = get_current_kyiv_time() + timedelta(days=1)
    assert Database.update_post_schedule(post_id, tomorrow, user_id=USER)
    _arm(publisher, post_id, tomorrow)

    _fire(old_job)

    assert publisher.bot.attempts == 0
    row = _row(post_id)
    assert (row["status"], row["scheduled_time"]) == ("pending", tomorrow)
    assert publisher.scheduler.get_job(f"post_{post_id}").kwargs == {"scheduled_for": tomorrow}


def test_job_at_its_own_time_publishes(sleeps):
    due = get_current_kyiv_time() - timedelta(seconds=1)
    post_id = _post(due)
    publisher = _publisher()

    _fire(SimpleNamespace(func=publisher._post_to_channel, args=[post_id], kwargs={"scheduled_for": due}))

    assert publisher.bot.attempts == 1
    assert _row(post_id)["status"] == "posted"


def test_claim_checks_the_armed_time():
    now = get_current_kyiv_time()
    later = now + timedelta(hours=2)
    moved = _post(later)
    same = _post(later)
    due = _post(now - timedelta(minutes=5))
    unscheduled = _post(None)

    assert Database.claim_post_for_sending(moved, scheduled_for=now + timedelta(hours=1)) is False
    assert Database.claim_post_for_sending(same, scheduled_for=later.astimezone(pytz.utc)) is True
    # A post that is due anyway (e.g. re-timed into the past) may go out
    assert Database.claim_post_for_sending(due, scheduled_for=now + timedelta(hours=1)) is True
    assert Database.claim_post_for_sending(unscheduled, scheduled_for=now) is False
    assert Database.claim_post_for_sending(unscheduled) is True
    assert [_row(p)["status"] for p in (moved, same, due)] == ["pending", "sending", "sending"]


def test_monitor_rescheduled_overdue_post_still_publishes(sleeps):
    post_id = _post(get_current_kyiv_time() - timedelta(minutes=10))
    publisher = _publisher()

    asyncio.run(publisher._monitor_scheduled_posts())
    job = publisher.scheduler.get_job(f"post_{post_id}")
    assert job.kwargs == {"scheduled_for": job.run_date} and _row(post_id)["scheduled_time"] == job.run_date

    _fire(job)
    assert publisher.bot.attempts == 1
    assert _row(post_id)["status"] == "posted"


def test_post_overdue_at_startup_stores_its_new_time_and_publishes(sleeps):
    post_id = _post(get_current_kyiv_time() - timedelta(hours=3))
    publisher = _publisher()

    publisher._schedule_existing_posts()
    job = publisher.scheduler.get_job(f"post_{post_id}")
    assert _row(post_id)["scheduled_time"] == job.run_date == job.kwargs["scheduled_for"]

    _fire(job)
    assert _row(post_id)["status"] == "posted"


def test_manual_send_without_an_armed_time_still_publishes(sleeps):
    post_id = _post(get_current_kyiv_time() - timedelta(hours=3))
    publisher = _publisher()

    asyncio.run(publisher._post_to_channel(post_id))

    assert _row(post_id)["status"] == "posted"


# --- finding 3: moving a post into the past drops its old job --------------------------------


def test_moving_a_post_to_a_past_time_removes_its_old_job():
    future = get_current_kyiv_time() + timedelta(hours=1)
    post_id = _post(future)
    publisher = _publisher()
    _arm(publisher, post_id, future)

    assert publisher._schedule_single_post(post_id, get_current_kyiv_time() - timedelta(minutes=1)) is False

    assert publisher.scheduler.get_job(f"post_{post_id}") is None


# --- finding 4: recurring posts keep their Kyiv wall-clock time ------------------------------

# 2027-03-28 Kyiv springs forward (03:00 -> 04:00), 2027-10-31 it falls back (04:00 -> 03:00).
DST_CASES = {
    "spring forward": ("2027-03-27T10:00:00+02:00", "2027-03-28T10:00:00+03:00"),
    "fall back": ("2027-10-30T10:00:00+03:00", "2027-10-31T10:00:00+02:00"),
}


def _frozen(monkeypatch, iso):
    now = datetime.fromisoformat(iso).astimezone(KYIV)
    monkeypatch.setattr(scheduler_module, "get_current_kyiv_time", lambda: now)
    return now


@pytest.mark.parametrize("change", DST_CASES)
def test_daily_recurring_post_keeps_its_wall_clock_time_across_dst(monkeypatch, sleeps, change):
    sent_for, expected_next = DST_CASES[change]
    _frozen(monkeypatch, sent_for.replace(":00:00", ":00:40"))  # published 40 s late
    post_id = _post(datetime.fromisoformat(sent_for), is_recurring=1, recurring_interval_hours=24)
    publisher = _publisher()

    _fire(SimpleNamespace(func=publisher._post_to_channel, args=[post_id],
                          kwargs={"scheduled_for": datetime.fromisoformat(sent_for)}))

    row = _row(post_id)
    assert row["status"] == "pending"
    assert row["scheduled_time"].isoformat() == expected_next
    job = publisher.scheduler.get_job(f"post_{post_id}")
    assert job.run_date.isoformat() == expected_next
    assert job.kwargs["scheduled_for"].isoformat() == expected_next


def test_late_recurring_post_moves_to_the_next_slot_on_its_grid(monkeypatch, sleeps):
    _frozen(monkeypatch, "2027-05-10T12:30:00+03:00")
    post_id = _post(datetime.fromisoformat("2027-05-10T10:00:00+03:00"), is_recurring=1,
                    recurring_interval_hours=1)

    asyncio.run(_publisher()._post_to_channel(post_id))

    assert _row(post_id)["scheduled_time"].isoformat() == "2027-05-10T13:00:00+03:00"


# --- finding 5: per-user update processor ----------------------------------------------------


def _update(user_id):
    return SimpleNamespace(effective_user=SimpleNamespace(id=user_id), effective_chat=None)


def test_updates_of_different_users_run_concurrently():
    async def scenario():
        processor = PerUserUpdateProcessor(8)
        other_user_ran = asyncio.Event()

        async def slow_download():
            # Finishes only once the other user's update has run alongside it
            await asyncio.wait_for(other_user_ran.wait(), timeout=2)

        async def button_press():
            other_user_ran.set()

        await asyncio.gather(
            processor.process_update(_update(1), slow_download()),
            processor.process_update(_update(2), button_press()),
        )
        return processor

    processor = asyncio.run(scenario())
    assert processor._locks == {}


def test_updates_of_one_user_run_in_arrival_order():
    async def scenario():
        processor = PerUserUpdateProcessor(8)
        log = []

        async def step(name, delay):
            log.append(f"{name} start")
            await asyncio.sleep(delay)
            log.append(f"{name} end")

        tasks = [
            asyncio.create_task(processor.process_update(_update(1), step("first", 0.05))),
            asyncio.create_task(processor.process_update(_update(1), step("second", 0))),
            asyncio.create_task(processor.process_update(_update(1), step("third", 0))),
        ]
        await asyncio.gather(*tasks)
        return processor, log

    processor, log = asyncio.run(scenario())
    assert log == ["first start", "first end", "second start", "second end", "third start", "third end"]
    assert processor._locks == {}


def test_lock_is_released_when_a_handler_fails():
    async def scenario():
        processor = PerUserUpdateProcessor(8)

        async def boom():
            raise RuntimeError("handler bug")

        async def fine():
            return None

        with pytest.raises(RuntimeError):
            await processor.process_update(_update(1), boom())
        await asyncio.wait_for(processor.process_update(_update(1), fine()), timeout=1)
        return processor

    assert asyncio.run(scenario())._locks == {}


@pytest.mark.skipif(
    telegram.__version__.startswith("20.") and sys.version_info >= (3, 13),
    reason="python-telegram-bot 20.x cannot build an Application on Python 3.13",
)
def test_application_accepts_the_processor():
    from telegram.ext import Application

    processor = PerUserUpdateProcessor(8)
    # No Updater: PTB 20.8 cannot build one on Python 3.13; the processor does not need it
    app = Application.builder().token("123:abc").updater(None).concurrent_updates(processor).build()

    assert app.update_processor is processor
