"""The board's Reuse toggle: POST /api/posts/{id}/reuse and the post detail's `reuse` field."""

import asyncio
import os
import re

import config
from bot import evergreen
from bot.database import Database
from bot.web import queries
from web_helpers import add_channel, board_client, insert_post

BASE = "http://localhost:8080"
WRITE = {"Origin": BASE, "X-Board": "1"}


def _media(name):
    os.makedirs(config.UPLOADS_DIR, exist_ok=True)
    path = os.path.join(config.UPLOADS_DIR, name)
    with open(path, "wb") as f:
        f.write(b"\xff\xd8\xff jpeg")
    return path


def _flag(post_id):
    conn = Database.get_connection()
    try:
        return conn.execute("SELECT evergreen FROM posts WHERE id = ?", (post_id,)).fetchone()[0]
    finally:
        conn.close()


def test_detail_reports_the_reuse_state():
    add_channel(1, "-1001", "Alpha")
    post_id = insert_post(status="posted", channel_id="-1001", file_path=_media("reuse_a.jpg"))
    assert queries.get_post_detail(1, post_id)["reuse"] == {
        "on": False, "allowed": True, "channel_on": False, "media_ok": True,
    }

    evergreen.update_settings(1, "-1001", enabled=True)
    evergreen.set_post_reuse(1, post_id, True)
    os.remove(_media("reuse_a.jpg"))
    assert queries.get_post_detail(1, post_id)["reuse"] == {
        "on": True, "allowed": True, "channel_on": True, "media_ok": False,
    }

    recurring = insert_post(status="posted", channel_id="-1001", is_recurring=1, recurring_interval_hours=24)
    assert queries.get_post_detail(1, recurring)["reuse"]["allowed"] is False


def test_the_route_marks_and_unmarks_the_callers_post():
    add_channel(1, "-1001", "Alpha")
    post_id = insert_post(status="posted", channel_id="-1001", file_path=_media("reuse_b.jpg"))
    theirs = insert_post(user_id=2, status="posted", channel_id="-1001")
    recurring = insert_post(status="posted", channel_id="-1001", is_recurring=1, recurring_interval_hours=24)

    async def scenario():
        async with board_client() as client:
            url = f"/api/posts/{post_id}/reuse"
            response = await client.post(url, json={"on": True}, headers=WRITE)
            body = await response.json()
            assert response.status == 200, body
            assert body["id"] == post_id and body["reuse"]["on"] is True
            assert _flag(post_id) == 1

            response = await client.post(url, json={"on": False}, headers=WRITE)
            assert (await response.json())["reuse"]["on"] is False
            assert _flag(post_id) == 0

            bad = await client.post(url, json={"on": "yes"}, headers=WRITE)
            assert bad.status == 400 and (await bad.json())["error"] == "invalid_request"

            other = await client.post(f"/api/posts/{theirs}/reuse", json={"on": True}, headers=WRITE)
            assert other.status == 404
            assert _flag(theirs) == 0

            refused = await client.post(f"/api/posts/{recurring}/reuse", json={"on": True}, headers=WRITE)
            assert refused.status == 409
            assert _flag(recurring) == 0

            no_header = await client.post(url, json={"on": True}, headers={"Origin": BASE})
            assert no_header.status in (400, 403)
            assert _flag(post_id) == 0

    asyncio.run(scenario())


def test_a_deleted_post_cannot_be_marked():
    post_id = insert_post(status="deleted", deleted_from_status="posted")

    async def scenario():
        async with board_client() as client:
            response = await client.post(f"/api/posts/{post_id}/reuse", json={"on": True}, headers=WRITE)
            assert response.status == 404

    asyncio.run(scenario())
    assert _flag(post_id) in (0, None)


def test_every_element_the_board_script_looks_up_is_in_the_page():
    # main.js maps the page's elements by id (the panel's Reuse checkbox, the calendar, ...);
    # a missing id would only show up as a script error in the browser.

    static = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "bot", "web", "static")
    with open(os.path.join(static, "main.js"), encoding="utf-8") as f:
        wanted = set(re.findall(r"getElementById\('([^']+)'\)", f.read()))
    with open(os.path.join(static, "index.html"), encoding="utf-8") as f:
        present = set(re.findall(r'\bid="([^"]+)"', f.read()))
    assert {"reuse-section", "reuse-input", "reuse-note", "calendar-grid"} <= wanted
    assert wanted - present == set()
