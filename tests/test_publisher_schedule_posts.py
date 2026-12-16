"""Bug 1: schedule_posts must not hold a write transaction while it awaits.

Schedule all, batches and recurring setup hand schedule_posts a list of posts. It used to
run one UPDATE per post inside a single transaction and await between them, so every other
writer (the web board's worker threads, a post's own job claiming it) waited on the lock
or failed with "database is locked".
"""

import asyncio
import sqlite3
import threading
from datetime import timedelta

from publisher_fakes import insert_post, publisher, row

import config
from bot import scheduler as scheduler_module
from bot.utils import get_current_kyiv_time


def _write_from_another_connection(post_id, results):
    """A board-style write on its own connection, with a short lock wait."""
    conn = sqlite3.connect(config.DATABASE_PATH, timeout=0.5)
    try:
        conn.execute("UPDATE posts SET description = 'edited on the board' WHERE id = ?", (post_id,))
        conn.commit()
        results.append("ok")
    except sqlite3.OperationalError as e:
        results.append(str(e))
    finally:
        conn.close()


def test_other_writers_are_not_locked_out_while_scheduling():
    now = get_current_kyiv_time()
    queued = [insert_post() for _ in range(20)]
    board_post = insert_post(now + timedelta(days=3))
    results = []
    done = threading.Event()

    def board_writer():
        # The web board writes from worker threads on its own connections
        while True:
            _write_from_another_connection(board_post, results)
            if done.wait(0.05):
                break

    times = [now + timedelta(days=1, hours=i) for i in range(len(queued))]
    p = publisher()

    async def scenario():
        writer = threading.Thread(target=board_writer)
        writer.start()
        try:
            await asyncio.sleep(0.1)
            await p.schedule_posts(queued, times)
        finally:
            done.set()
            await asyncio.to_thread(writer.join)

    asyncio.run(scenario())

    assert results and set(results) == {"ok"}
    assert row(board_post)["description"] == "edited on the board"
    assert [row(post_id)["scheduled_time"] for post_id in queued] == times
    assert all(p.scheduler.get_job(f"post_{post_id}") for post_id in queued)


def test_post_whose_time_passes_while_scheduling_still_gets_its_job(monkeypatch):
    now = get_current_kyiv_time()
    post_id = insert_post()
    soon = now + timedelta(seconds=1)
    # By the time the job is armed the slot is a few seconds in the past
    monkeypatch.setattr(scheduler_module, "get_current_kyiv_time", lambda: now + timedelta(seconds=3))
    p = publisher()

    asyncio.run(p.schedule_posts([post_id], [soon]))

    job = p.scheduler.get_job(f"post_{post_id}")
    assert job is not None
    assert job.run_date >= now + timedelta(seconds=3)
    assert row(post_id)["scheduled_time"] == soon


def test_a_post_deleted_before_scheduling_gets_no_time_and_no_job():
    now = get_current_kyiv_time()
    kept, deleted = insert_post(), insert_post(status="deleted")
    p = publisher()

    scheduled = asyncio.run(p.schedule_posts([kept, deleted], [now + timedelta(hours=1), now + timedelta(hours=2)]))

    assert scheduled == [kept]
    assert row(deleted)["scheduled_time"] is None
    assert p.scheduler.get_job(f"post_{deleted}") is None
