"""Bug 7 (publisher side): recurring series keep their end date and their cadence.

- No run is sent after the series' end date: the next run is not armed past it, and a run
  that comes due after it is not sent.
- Retry, Post now, an edit of one run and the startup/monitor rescue move one run only:
  the next run stays on the series' own grid (anchored on the scheduled slot, not on the
  moment the moved run went out).
- The monitor's rescue counter starts again after each successful send, so a long-lived
  series isn't failed after five rescues spread over its whole life.
"""

import asyncio
from datetime import datetime, timedelta

import pytest
import pytz
from publisher_fakes import USER, FakeBot, fire, insert_post, publisher, raw, row

from bot import scheduler as scheduler_module
from bot.database import Database
from bot.utils import get_current_kyiv_time

KYIV = pytz.timezone("Europe/Kiev")


@pytest.fixture(autouse=True)
def no_waits(monkeypatch):
    async def instant(seconds, *args, **kwargs):
        return None
    monkeypatch.setattr(asyncio, "sleep", instant)


def _at(iso):
    return datetime.fromisoformat(iso).astimezone(KYIV)


def _clock(monkeypatch, when):
    monkeypatch.setattr(scheduler_module, "get_current_kyiv_time", lambda: when)


def _daily(slot, **cols):
    return insert_post(slot, is_recurring=1, recurring_interval_hours=24, mode=3, **cols)


# --- end date ----------------------------------------------------------------------------


def test_next_run_is_not_armed_after_the_end_date(monkeypatch):
    slot = _at("2030-05-10T10:00:00+03:00")
    _clock(monkeypatch, slot + timedelta(seconds=5))
    post_id = _daily(slot, recurring_end_date=slot + timedelta(hours=2))
    p = publisher()

    asyncio.run(p._post_to_channel(post_id, scheduled_for=slot))

    assert row(post_id)["status"] == "posted"
    assert p.scheduler.get_job(f"post_{post_id}") is None


def test_next_run_on_the_end_date_itself_is_still_armed(monkeypatch):
    slot = _at("2030-05-10T10:00:00+03:00")
    _clock(monkeypatch, slot + timedelta(seconds=5))
    post_id = _daily(slot, recurring_end_date=slot + timedelta(days=1))
    p = publisher()

    asyncio.run(p._post_to_channel(post_id, scheduled_for=slot))

    assert row(post_id)["scheduled_time"] == slot + timedelta(days=1)
    assert p.scheduler.get_job(f"post_{post_id}") is not None


def test_run_due_after_the_end_date_is_not_sent(monkeypatch):
    slot = _at("2030-05-10T10:00:00+03:00")
    # The run was rescued late, past the end date
    _clock(monkeypatch, slot + timedelta(hours=3))
    post_id = _daily(slot, recurring_end_date=slot + timedelta(hours=2), recurring_posted_count=4)
    bot = FakeBot()
    p = publisher(bot)

    asyncio.run(p._post_to_channel(post_id))

    assert bot.sends() == []
    assert row(post_id)["status"] == "posted"   # the series is complete
    assert p.scheduler.get_job(f"post_{post_id}") is None


def test_series_that_never_ran_before_its_end_date_fails_with_a_reason(monkeypatch):
    slot = _at("2030-05-10T10:00:00+03:00")
    _clock(monkeypatch, slot + timedelta(hours=3))
    post_id = _daily(slot, recurring_end_date=slot + timedelta(hours=2))
    bot = FakeBot()

    asyncio.run(publisher(bot)._post_to_channel(post_id))

    assert bot.sends() == []
    after = row(post_id)
    assert after["status"] == "failed"
    assert "end date" in after["failure_reason"]
    assert any("end date" in text for text in bot.texts())


# --- cadence -----------------------------------------------------------------------------


def _move(post_id, when):
    """Any write that moves this run only: Retry, Post now, an edit, a rescue."""
    conn = Database.get_connection()
    conn.execute("UPDATE posts SET scheduled_time = ? WHERE id = ?", (when.isoformat(), post_id))
    conn.commit()
    conn.close()


def test_post_now_keeps_the_series_on_its_grid(monkeypatch):
    slot = _at("2030-05-11T10:00:00+03:00")
    post_id = _daily(slot)
    pressed = _at("2030-05-10T15:00:00+03:00")
    _move(post_id, pressed + timedelta(minutes=1))          # Post now: brought forward
    _clock(monkeypatch, pressed + timedelta(minutes=1, seconds=2))

    asyncio.run(publisher()._post_to_channel(post_id, scheduled_for=pressed + timedelta(minutes=1)))

    # This run replaced the 10:00 one; the next keeps 10:00
    assert row(post_id)["scheduled_time"] == _at("2030-05-12T10:00:00+03:00")


def test_retry_hours_later_keeps_the_series_on_its_grid(monkeypatch):
    slot = _at("2030-05-10T10:00:00+03:00")
    post_id = _daily(slot, status="failed", failure_reason="network")
    _clock(monkeypatch, _at("2030-05-10T17:40:00+03:00"))
    assert Database.retry_failed_post(post_id, USER)
    _move(post_id, _at("2030-05-10T17:40:10+03:00"))       # what the monitor's rescue does

    asyncio.run(publisher()._post_to_channel(post_id))

    assert row(post_id)["scheduled_time"] == _at("2030-05-11T10:00:00+03:00")


def test_startup_rescue_keeps_the_series_on_its_grid(monkeypatch):
    now = get_current_kyiv_time().replace(microsecond=0)
    slot = now - timedelta(minutes=90)
    post_id = _daily(slot)
    p = publisher()

    p._schedule_existing_posts()
    job = p.scheduler.get_job(f"post_{post_id}")
    p.scheduler.remove_job(job.id)
    _clock(monkeypatch, job.run_date + timedelta(seconds=1))
    fire(job)

    assert row(post_id)["scheduled_time"] == slot + timedelta(hours=24)


def test_series_runs_on_from_its_new_slot_after_a_normal_send(monkeypatch):
    slot = _at("2030-05-10T10:00:00+03:00")
    post_id = _daily(slot)
    _clock(monkeypatch, slot + timedelta(seconds=3))
    p = publisher()
    asyncio.run(p._post_to_channel(post_id, scheduled_for=slot))
    nxt = _at("2030-05-11T10:00:00+03:00")
    assert row(post_id)["scheduled_time"] == nxt
    assert raw(post_id, "recurring_slot_time")[0] == nxt.isoformat()

    # Post now on the following run, then the next one keeps 10:00
    _move(post_id, _at("2030-05-10T20:00:00+03:00"))
    _clock(monkeypatch, _at("2030-05-10T20:00:02+03:00"))
    asyncio.run(p._post_to_channel(post_id))
    assert row(post_id)["scheduled_time"] == _at("2030-05-12T10:00:00+03:00")


# --- rescue counter --------------------------------------------------------------------------


def test_rescue_counter_starts_again_after_a_successful_send(monkeypatch):
    slot = _at("2030-05-10T10:00:00+03:00")
    post_id = _daily(slot, retry_count=4)
    _clock(monkeypatch, slot + timedelta(seconds=3))

    asyncio.run(publisher()._post_to_channel(post_id, scheduled_for=slot))

    assert row(post_id)["retry_count"] == 0


def test_retry_button_starts_the_rescue_counter_again():
    post_id = insert_post(get_current_kyiv_time() - timedelta(hours=1), status="failed", retry_count=6)

    assert Database.retry_failed_post(post_id, USER)

    assert row(post_id)["retry_count"] == 0
