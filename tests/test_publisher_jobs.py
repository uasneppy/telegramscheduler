"""Bug 14: the daily jobs survive a busy moment.

APScheduler's default misfire grace is 1 second: a digest or cleanup job that fires a
moment late (the event loop busy with a big write) was skipped until the next day. The
daily and periodic jobs now have a generous grace and coalesce missed runs into one.
"""

import asyncio
import time
from datetime import timedelta

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from publisher_fakes import FakeBot

from bot.scheduler import PostScheduler
from bot.utils import get_current_kyiv_time, get_kyiv_timezone


def _started():
    p = PostScheduler.__new__(PostScheduler)
    p.scheduler = AsyncIOScheduler(timezone=get_kyiv_timezone())
    p.bot = FakeBot()
    return p


def test_daily_jobs_have_an_hour_of_grace_and_coalesce():
    async def scenario():
        p = _started()
        p.start()
        try:
            return {job.id: (job.misfire_grace_time, job.coalesce) for job in p.scheduler.get_jobs()}
        finally:
            p.scheduler.shutdown(wait=False)

    jobs = asyncio.run(scenario())

    for job_id in ("daily_cleanup", "daily_digest", "daily_channel_check"):
        assert jobs[job_id] == (3600, True), job_id
    for job_id in ("reminder_check", "post_monitor"):
        grace, coalesce = jobs[job_id]
        assert grace >= 60 and coalesce, job_id


def test_daily_job_still_runs_when_the_loop_was_busy_at_its_time(monkeypatch):
    ran = []

    async def digest(self):
        ran.append(True)

    monkeypatch.setattr(PostScheduler, "_send_daily_digests", digest)

    async def scenario():
        p = _started()
        p.start()
        try:
            at = (get_current_kyiv_time() + timedelta(seconds=2)).replace(microsecond=0)
            p.scheduler.reschedule_job("daily_digest", trigger="cron", hour=at.hour, minute=at.minute,
                                       second=at.second, timezone=get_kyiv_timezone())
            await asyncio.sleep(1)
            time.sleep(3)  # noqa: ASYNC251 - the event loop is busy across the job's time
            await asyncio.sleep(1)
        finally:
            p.scheduler.shutdown(wait=False)

    asyncio.run(scenario())

    assert ran == [True]
