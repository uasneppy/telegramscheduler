"""Fakes for the publisher tests (tests/test_publisher_*.py).

PostScheduler is built without __init__, so neither APScheduler's event loop nor a real
Bot is needed: FakeJobs records the jobs it would arm, FakeBot records every Bot API call
and returns objects shaped like Telegram's answers (messages with ids, chat members).
"""

import asyncio
import itertools
import json
import os
from types import SimpleNamespace

from handler_helpers import check_legacy_markdown

import config
from bot.database import Database, serialize_dt
from bot.scheduler import PostScheduler

USER = 1
CHANNEL = "-1001234567890"

_message_ids = itertools.count(500)


class FakeJobs:
    """The APScheduler calls the publisher makes, recorded instead of run."""

    running = True

    def __init__(self):
        self.jobs = {}
        self.added = []

    def get_jobs(self):
        return list(self.jobs.values())

    def get_job(self, job_id):
        return self.jobs.get(job_id)

    def add_job(self, func, trigger=None, args=None, kwargs=None, id=None, **rest):
        run_date = getattr(trigger, "run_date", None) if trigger is not None else rest.get("run_date")
        job = SimpleNamespace(id=id, func=func, run_date=run_date, args=args, kwargs=kwargs or {},
                              trigger=trigger, options=rest)
        self.jobs[id] = job
        self.added.append(job)

    def remove_job(self, job_id):
        del self.jobs[job_id]


def chat_message(chat_id, username=None):
    """A sent message as the Bot API returns it: an id and its chat."""
    numeric = int(chat_id) if str(chat_id).lstrip("-").isdigit() else -1009999999999
    return SimpleNamespace(message_id=next(_message_ids),
                           chat=SimpleNamespace(id=numeric, username=username, type="channel"))


class FakeBot:
    """Records Bot API calls.

    errors: {method: [exception, ...]} raised in turn by that method before it succeeds.
    on_send: called (with the method name) while a channel send is in flight.
    members: {(chat_id, user_id): status or ChatMember-like object} for get_chat_member.
    """

    id = 777

    def __init__(self, errors=None, on_send=None, members=None, username=None):
        self.errors = {k: list(v) for k, v in (errors or {}).items()}
        self.on_send = on_send
        self.members = members or {}
        self.username = username
        self.calls = []
        self.messages = []   # (chat_id, text, kwargs) of send_message

    def _next_error(self, method):
        queue = self.errors.get(method)
        if queue:
            raise queue.pop(0)

    async def _channel_send(self, method, chat_id, count=1, **kwargs):
        self.calls.append((method, chat_id, kwargs))
        if self.on_send:
            result = self.on_send(method)
            if asyncio.iscoroutine(result):
                await result
        self._next_error(method)
        messages = [chat_message(chat_id, self.username) for _ in range(count)]
        return tuple(messages) if method == "send_media_group" else messages[0]

    async def send_photo(self, chat_id, photo, **kwargs):
        return await self._channel_send("send_photo", chat_id, **kwargs)

    async def send_video(self, chat_id, video, **kwargs):
        return await self._channel_send("send_video", chat_id, **kwargs)

    async def send_document(self, chat_id, document, **kwargs):
        return await self._channel_send("send_document", chat_id, **kwargs)

    async def send_media_group(self, chat_id, media, **kwargs):
        return await self._channel_send("send_media_group", chat_id, count=len(media), **kwargs)

    async def send_message(self, chat_id, text, **kwargs):
        if kwargs.get("parse_mode") in ("Markdown", "markdown"):
            check_legacy_markdown(text)
        self.calls.append(("send_message", chat_id, kwargs))
        self._next_error("send_message")
        self.messages.append((chat_id, text, kwargs))
        return chat_message(chat_id)

    async def get_chat_member(self, chat_id, user_id):
        self.calls.append(("get_chat_member", chat_id, {"user_id": user_id}))
        self._next_error("get_chat_member")
        member = self.members.get((str(chat_id), user_id), "administrator")
        if isinstance(member, str):
            member = SimpleNamespace(status=member, can_post_messages=None)
        return member

    def sends(self):
        """The channel sends made (method names), notices to users excluded."""
        return [method for method, _, _ in self.calls if method not in ("send_message", "get_chat_member")]

    def texts(self, chat_id=USER):
        return [text for chat, text, _ in self.messages if chat == chat_id]


def publisher(bot=None):
    """A PostScheduler with recorded jobs and a fake bot (no APScheduler, no network)."""
    p = PostScheduler.__new__(PostScheduler)
    p.scheduler = FakeJobs()
    p.bot = bot or FakeBot()
    return p


def media_file(name=None):
    os.makedirs(config.UPLOADS_DIR, exist_ok=True)
    name = name or f"photo_{len(os.listdir(config.UPLOADS_DIR))}.jpg"
    path = os.path.join(config.UPLOADS_DIR, name)
    with open(path, "wb") as f:
        f.write(b"\xff\xd8\xff jpeg")
    return path


def add_channel(user_id=USER, channel_id=CHANNEL, name="Alpha"):
    Database.add_user_channel(user_id, channel_id, name)


def insert_post(scheduled=None, user_id=USER, channel_id=CHANNEL, **cols):
    """A pending photo post with a real media file; datetimes are stored as Kyiv ISO."""
    add_channel(user_id, channel_id)
    fields = {"user_id": user_id, "file_path": media_file(), "media_type": "photo", "mode": 1,
              "status": "pending", "channel_id": channel_id, "scheduled_time": serialize_dt(scheduled),
              "description": "caption", **cols}
    fields = {k: (serialize_dt(v) if hasattr(v, "tzinfo") else v) for k, v in fields.items()}
    conn = Database.get_connection()
    cur = conn.execute(
        f"INSERT INTO posts ({', '.join(fields)}) VALUES ({', '.join('?' * len(fields))})",
        list(fields.values()),
    )
    conn.commit()
    post_id = cur.lastrowid
    conn.close()
    return post_id


def album_columns(size):
    items = [{"file_path": media_file(), "media_type": "photo"} for _ in range(size)]
    return {"media_type": "album", "file_path": items[0]["file_path"], "media_bundle_json": json.dumps(items)}


def row(post_id):
    return Database.get_post_by_id(post_id)


def raw(post_id, *columns):
    conn = Database.get_connection()
    try:
        return conn.execute(f"SELECT {', '.join(columns)} FROM posts WHERE id = ?", (post_id,)).fetchone()
    finally:
        conn.close()


def fire(job):
    return asyncio.run(job.func(*job.args, **job.kwargs))
