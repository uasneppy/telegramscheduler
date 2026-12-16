"""The board's calendar (week and month views): GET /api/calendar, and rescheduling by drag and drop.

A drop sends the same PATCH /api/posts/{id} {"scheduled_time"} as the edit
panel's time field, so these tests pin what a drop relies on: owner only, no
past times, the job follows the post, a recurring post moves one run.
"""

import asyncio
from datetime import datetime, timedelta

from bot.database import Database, parse_dt
from bot.web import queries
from web_helpers import KYIV, FakeScheduler, add_channel, board_client, future_noon, insert_post

BASE = "http://localhost:8080"
WRITE = {"Origin": BASE, "X-Board": "1"}
FUTURE = future_noon()
DAY = FUTURE.date().isoformat()


def _kyiv(*args) -> datetime:
    return KYIV.localize(datetime(*args))


def _ids(page) -> list[int]:
    return [item["id"] for item in page["items"]]


def _calendar(user_id=1, start=DAY, end=DAY, **kwargs) -> dict:
    return queries.calendar_posts(user_id, start, end, **kwargs)


# --- the query ------------------------------------------------------------------------


def test_calendar_returns_scheduled_posts_of_the_days_in_time_order():
    add_channel(1, "-1001", "Alpha")
    late = insert_post(scheduled=FUTURE + timedelta(hours=5), channel_id="-1001", description="late")
    early = insert_post(scheduled=FUTURE - timedelta(hours=11), channel_id="-1001", description="early")
    next_day = insert_post(scheduled=FUTURE + timedelta(days=1), channel_id="-1001")
    insert_post(scheduled=FUTURE - timedelta(days=1), channel_id="-1001")  # the day before

    page = _calendar(end=(FUTURE.date() + timedelta(days=1)).isoformat())

    assert _ids(page) == [early, late, next_day]
    assert page["from"] == DAY and page["truncated"] is False
    item = page["items"][0]
    assert item["status"] == "scheduled" and item["channel_name"] == "Alpha"
    assert item["scheduled_time"].startswith(f"{DAY}T01:00")
    assert item["caption_text"] == "early"


def test_calendar_shows_only_the_scheduled_tab_and_only_the_callers_posts():
    sending = insert_post(status="sending", scheduled=FUTURE)
    scheduled = insert_post(scheduled=FUTURE + timedelta(minutes=1))
    insert_post()  # queued: no time
    insert_post(status="failed", scheduled=FUTURE)
    insert_post(status="posted", scheduled=FUTURE)
    insert_post(status="deleted", scheduled=FUTURE, deleted_from_status="pending")
    insert_post(user_id=2, scheduled=FUTURE)

    assert _ids(_calendar()) == [sending, scheduled]
    assert _ids(_calendar(user_id=2))  # user 2 sees only their own
    assert sending not in _ids(_calendar(user_id=2))


def test_calendar_days_are_kyiv_days_across_a_dst_change():
    # Clocks go back on 2030-10-27 in Kyiv: the day has 25 hours, all of them on it.
    just_after_midnight = insert_post(scheduled=_kyiv(2030, 10, 27, 0, 0))
    last_minute = insert_post(scheduled=_kyiv(2030, 10, 27, 23, 59))
    insert_post(scheduled=_kyiv(2030, 10, 28, 0, 0))
    insert_post(scheduled=_kyiv(2030, 10, 26, 23, 59))

    assert _ids(_calendar(start="2030-10-27", end="2030-10-27")) == [just_after_midnight, last_minute]


def test_calendar_filters_by_channel_and_caption():
    coffee = insert_post(scheduled=FUTURE, channel_id="-1001", description="Morning Coffee")
    insert_post(scheduled=FUTURE, channel_id="-1002", description="Coffee too")
    insert_post(scheduled=FUTURE, channel_id="-1001", description="Tea")

    assert _ids(_calendar(channel_id="-1001", q="coffee")) == [coffee]
    assert _ids(_calendar(q="100%")) == []  # % taken literally


def test_calendar_validates_its_range():
    for start, end in (("2030-1-1", "2030-01-02"), ("2030-02-30", "2030-03-01"), (None, DAY),
                       ("2030-01-10", "2030-01-09"), ("2030-01-01", "2030-02-12")):
        try:
            _calendar(start=start, end=end)
        except Exception as error:
            assert getattr(error, "status", None) == 400, (start, end, error)
        else:
            raise AssertionError(f"{start}..{end} was accepted")
    # 42 days (a six-week month grid) is the most.
    assert _calendar(start="2030-01-01", end="2030-02-11")["items"] == []
    # The last day of the calendar is not an overflow.
    assert _calendar(start="9999-12-31", end="9999-12-31")["items"] == []


def test_calendar_says_when_it_holds_back_posts(monkeypatch):
    monkeypatch.setattr(queries, "CALENDAR_MAX_ITEMS", 2)
    first = insert_post(scheduled=FUTURE)
    second = insert_post(scheduled=FUTURE + timedelta(minutes=1))
    insert_post(scheduled=FUTURE + timedelta(minutes=2))

    page = _calendar()
    assert _ids(page) == [first, second] and page["truncated"] is True


# --- the route ------------------------------------------------------------------------


def test_calendar_route_answers_json_for_the_signed_in_user():
    add_channel(1, "-1001", "Alpha")
    mine = insert_post(scheduled=FUTURE, channel_id="-1001")
    insert_post(user_id=2, scheduled=FUTURE, channel_id="-1001")

    async def scenario():
        async with board_client() as client:
            response = await client.get(f"/api/calendar?from={DAY}&to={DAY}&channel=-1001")
            body = await response.json()
            assert response.status == 200, body
            assert _ids(body) == [mine]
            assert response.headers["Cache-Control"] == "no-store"

            bad = await client.get(f"/api/calendar?from={DAY}")
            assert bad.status == 400
            assert (await bad.json())["error"] == "invalid_request"

    asyncio.run(scenario())


def test_calendar_route_needs_a_session():
    from web_helpers import app_client
    from bot.web.server import create_app

    async def scenario():
        async with app_client(create_app(FakeScheduler(), BASE, {1})) as client:
            response = await client.get(f"/api/calendar?from={DAY}&to={DAY}")
            assert response.status == 401

    asyncio.run(scenario())


# --- a drop: PATCH scheduled_time ------------------------------------------------------


def _patch(client, post_id, value):
    return client.patch(f"/api/posts/{post_id}", json={"scheduled_time": value}, headers=WRITE)


def test_drop_on_another_day_moves_the_post_and_its_job():
    post_id = insert_post(scheduled=FUTURE)
    target = FUTURE + timedelta(days=2, hours=3)
    scheduler = FakeScheduler()

    async def scenario():
        async with board_client(scheduler=scheduler) as client:
            response = await _patch(client, post_id, target.strftime("%Y-%m-%dT%H:%M"))
            body = await response.json()
            assert response.status == 200, body
            assert body["scheduled_time"] == target.isoformat()

    asyncio.run(scenario())
    assert scheduler.calls == [("schedule", post_id, target)]
    assert _ids(_calendar(start=target.date().isoformat(), end=target.date().isoformat())) == [post_id]


def test_drop_in_the_past_is_refused_and_changes_nothing():
    post_id = insert_post(scheduled=FUTURE)
    scheduler = FakeScheduler()
    yesterday = datetime.now(KYIV) - timedelta(days=1)

    async def scenario():
        async with board_client(scheduler=scheduler) as client:
            response = await _patch(client, post_id, yesterday.strftime("%Y-%m-%dT%H:%M"))
            assert response.status == 400
            assert "future" in (await response.json())["message"]

    asyncio.run(scenario())
    assert scheduler.calls == []
    assert _ids(_calendar()) == [post_id]


def test_drop_of_another_users_post_is_not_found():
    theirs = insert_post(user_id=2, scheduled=FUTURE)
    scheduler = FakeScheduler()

    async def scenario():
        async with board_client(scheduler=scheduler) as client:
            response = await _patch(client, theirs, (FUTURE + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M"))
            assert response.status == 404

    asyncio.run(scenario())
    assert scheduler.calls == []
    assert _ids(_calendar(user_id=2)) == [theirs]


def test_drop_of_a_post_being_sent_is_a_conflict():
    post_id = insert_post(status="sending", scheduled=FUTURE)

    async def scenario():
        async with board_client() as client:
            response = await _patch(client, post_id, (FUTURE + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M"))
            assert response.status == 409
            assert (await response.json())["status"] == "sending"

    asyncio.run(scenario())


def test_drop_of_a_recurring_post_moves_this_run_and_keeps_the_series_slot():
    post_id = insert_post(scheduled=FUTURE, is_recurring=1, recurring_interval_hours=24)
    target = FUTURE + timedelta(days=1, hours=2)

    async def scenario():
        async with board_client() as client:
            response = await _patch(client, post_id, target.strftime("%Y-%m-%dT%H:%M"))
            assert response.status == 200, await response.json()

    asyncio.run(scenario())
    conn = Database.get_connection()
    try:
        scheduled, slot = conn.execute(
            "SELECT scheduled_time, recurring_slot_time FROM posts WHERE id = ?", (post_id,)
        ).fetchone()
    finally:
        conn.close()
    # The run moves; the series keeps its grid (the publisher computes later runs from the slot).
    assert parse_dt(scheduled) == target
    assert parse_dt(slot) == FUTURE


def test_future_noon_is_a_day_the_calendar_can_show():
    # Guards the module constants above: FUTURE's day is DAY, ahead of the real clock.
    assert future_noon().date().isoformat() == DAY
