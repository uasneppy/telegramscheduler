"""Channel options in the publisher: silent, protected, spoiler, caption above media
(Quick win 4) and pin / auto-delete after a set time (Bigger feature 4)."""

import asyncio
import json
from datetime import timedelta

import pytest
from editing_html_check import check_telegram_html
from publisher_fakes import (
    CHANNEL,
    USER,
    FakeBot,
    album_columns,
    insert_post,
    publisher,
    row,
)
from telegram.error import BadRequest, Forbidden, NetworkError, RetryAfter

from bot import channel_options as co
from bot.database import Database, init_database, serialize_dt
from bot.utils import get_current_kyiv_time

ABOVE = co.CAPTION_ABOVE_SUPPORTED


class OptionsBot(FakeBot):
    """FakeBot plus the pin and delete calls."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.no_ids = False

    async def _channel_send(self, method, chat_id, count=1, **kwargs):
        sent = await super()._channel_send(method, chat_id, count=count, **kwargs)
        if self.no_ids:
            return None
        return sent

    async def pin_chat_message(self, chat_id, message_id, **kwargs):
        self.calls.append(("pin_chat_message", chat_id, {"message_id": message_id, **kwargs}))
        self._next_error("pin_chat_message")
        return True

    async def delete_message(self, chat_id, message_id, **kwargs):
        self.calls.append(("delete_message", chat_id, {"message_id": message_id}))
        self._next_error("delete_message")
        return True

    async def delete_messages(self, chat_id, message_ids, **kwargs):
        self.calls.append(("delete_messages", chat_id, {"message_ids": list(message_ids)}))
        self._next_error("delete_messages")
        return True

    def call(self, method):
        return [kw for m, _, kw in self.calls if m == method]


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    """The publisher's 1 s pause and backoffs pass instantly."""
    real_sleep = asyncio.sleep

    async def instant(delay, *args, **kwargs):
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", instant)


def _set(channel_id=CHANNEL, **values):
    Database.add_user_channel(USER, channel_id, "Alpha")
    for key, value in values.items():
        assert co.set_channel_option(USER, channel_id, key, value)


def _publish(post_id, bot=None):
    p = publisher(bot or OptionsBot())
    asyncio.run(p._post_to_channel(post_id))
    return p


def _send_kwargs(bot, method):
    [kwargs] = bot.call(method)
    return kwargs


EXTRA_KEYS = {"disable_notification", "protect_content", "has_spoiler", "show_caption_above_media"}


# --- Quick win 4: send options ---------------------------------------------------------


def test_channel_without_options_sends_no_extra_arguments():
    post_id = insert_post(get_current_kyiv_time())
    bot = OptionsBot()
    _publish(post_id, bot)
    assert not EXTRA_KEYS & set(_send_kwargs(bot, "send_photo"))
    assert bot.call("pin_chat_message") == []
    assert co.pending_deletions() == []


def test_photo_goes_out_silent_protected_blurred_with_caption_above():
    post_id = insert_post(get_current_kyiv_time())
    _set(silent=True, protect=True, spoiler=True, caption_above=True)
    bot = OptionsBot()
    _publish(post_id, bot)
    kwargs = _send_kwargs(bot, "send_photo")
    assert kwargs["disable_notification"] is True
    assert kwargs["protect_content"] is True
    assert kwargs["has_spoiler"] is True
    assert kwargs.get("show_caption_above_media") is (True if ABOVE else None)
    assert row(post_id)["status"] == "posted"


def test_document_gets_silent_and_protect_but_no_spoiler():
    post_id = insert_post(get_current_kyiv_time(), media_type="document")
    _set(silent=True, protect=True, spoiler=True, caption_above=True)
    bot = OptionsBot()
    _publish(post_id, bot)
    kwargs = _send_kwargs(bot, "send_document")
    assert kwargs["disable_notification"] is True and kwargs["protect_content"] is True
    assert "has_spoiler" not in kwargs and "show_caption_above_media" not in kwargs


def _album_kept_on_telegram(size):
    items = [{"file_path": None, "file_id": f"AgAD{i}", "media_type": "photo"} for i in range(size)]
    return {"media_type": "album", "file_path": None, "media_bundle_json": json.dumps(items)}


@pytest.mark.parametrize("columns", [album_columns, _album_kept_on_telegram], ids=["files", "file_ids"])
def test_album_options_on_the_group_and_on_each_item(columns):
    post_id = insert_post(get_current_kyiv_time(), **columns(3))
    _set(silent=True, protect=True, spoiler=True, caption_above=True)
    bot = OptionsBot()
    p = publisher(bot)
    sent_media = []
    original = bot.send_media_group

    async def capture(chat_id, media, **kwargs):
        sent_media.extend(media)
        return await original(chat_id, media, **kwargs)

    bot.send_media_group = capture
    asyncio.run(p._post_to_channel(post_id))
    kwargs = _send_kwargs(bot, "send_media_group")
    assert kwargs == {"disable_notification": True, "protect_content": True}
    assert [m.has_spoiler for m in sent_media] == [True, True, True]
    if ABOVE:
        assert [m.show_caption_above_media for m in sent_media] == [True, None, None]
    assert sent_media[0].caption == "caption"


def test_post_override_turns_the_channel_spoiler_off_and_on():
    _set(spoiler=True)
    plain = insert_post(get_current_kyiv_time())
    assert co.set_post_override(USER, plain, "spoiler", False)
    bot = OptionsBot()
    _publish(plain, bot)
    assert "has_spoiler" not in _send_kwargs(bot, "send_photo")

    _set(spoiler=False)
    blurred = insert_post(get_current_kyiv_time())
    assert co.set_post_override(USER, blurred, "spoiler", True)
    bot = OptionsBot()
    _publish(blurred, bot)
    assert _send_kwargs(bot, "send_photo")["has_spoiler"] is True


def test_override_only_on_a_pending_post():
    post_id = insert_post(get_current_kyiv_time(), status="posted")
    assert not co.set_post_override(USER, post_id, "pin", "notify")
    assert not co.set_post_override(USER + 1, insert_post(), "pin", "notify")


def test_option_values_are_checked():
    with pytest.raises(ValueError):
        co.set_channel_option(USER, CHANNEL, "pin", "loud")
    with pytest.raises(ValueError):
        co.set_channel_option(USER, CHANNEL, "delete_after", co.DELETE_AFTER_MAX_MINUTES + 1)
    insert_post()
    assert co.set_channel_option(USER, CHANNEL, "delete_after", 0)  # 0 = never
    assert co.get_channel_options(USER, CHANNEL)["delete_after"] is None
    assert not co.set_channel_option(USER, "-100999", "silent", True)  # not the user's channel


def test_kwargs_helpers_pass_only_what_is_on():
    assert co.send_kwargs(None, "photo") == {}
    assert co.send_kwargs(dict(co.CHANNEL_DEFAULTS), "photo") == {}
    assert co.send_kwargs({"spoiler": True}, "audio") == {}
    assert co.album_item_kwargs({"spoiler": True, "caption_above": True}, "document", True) == {}


# --- Bigger feature 4: pin ---------------------------------------------------------------


@pytest.mark.parametrize("mode, silent", [("silent", True), ("notify", False)])
def test_pin_the_published_post(mode, silent):
    post_id = insert_post(get_current_kyiv_time())
    _set(pin=mode)
    bot = OptionsBot()
    _publish(post_id, bot)
    message_id = Database.get_published_message(post_id)["message_id"]
    [pin] = bot.call("pin_chat_message")
    assert pin == {"message_id": message_id, "disable_notification": silent}
    assert "📌 Pinned" in bot.texts()[0]


def test_album_pins_its_first_message():
    post_id = insert_post(get_current_kyiv_time(), **album_columns(2))
    _set(pin="silent")
    bot = OptionsBot()
    _publish(post_id, bot)
    first = Database.get_published_message(post_id)["message_ids"][0]
    assert bot.call("pin_chat_message")[0]["message_id"] == first


def test_post_override_pins_in_a_channel_that_does_not():
    post_id = insert_post(get_current_kyiv_time())
    assert co.set_post_override(USER, post_id, "pin", "notify")
    bot = OptionsBot()
    _publish(post_id, bot)
    assert len(bot.call("pin_chat_message")) == 1


def test_pin_failure_tells_the_owner_and_the_post_stays_published():
    post_id = insert_post(get_current_kyiv_time())
    _set(pin="silent")
    bot = OptionsBot(errors={"pin_chat_message": [BadRequest("Not enough rights to manage pinned messages <x>")]})
    _publish(post_id, bot)
    assert row(post_id)["status"] == "posted"
    warning = next(text for text in bot.texts() if "couldn't be pinned" in text)
    check_telegram_html(warning)
    assert "&lt;x&gt;" in warning


# --- Bigger feature 4: auto-delete ---------------------------------------------------------


def test_auto_delete_records_the_post_and_arms_its_job():
    post_id = insert_post(get_current_kyiv_time())
    _set(delete_after=6 * 60)
    bot = OptionsBot()
    before = get_current_kyiv_time()
    p = _publish(post_id, bot)

    [deletion] = co.pending_deletions()
    published = Database.get_published_message(post_id)
    assert deletion["post_id"] == post_id and deletion["chat_id"] == int(CHANNEL)
    assert deletion["message_ids"] == published["message_ids"]
    assert before + timedelta(hours=6) <= deletion["due_at"] <= get_current_kyiv_time() + timedelta(hours=6)
    job = p.scheduler.jobs[f"autodelete_{deletion['id']}"]
    assert job.run_date == deletion["due_at"]
    assert job.options["misfire_grace_time"] is None
    assert "will be deleted from the channel" in bot.texts()[0]

    asyncio.run(job.func(*job.args))
    assert bot.call("delete_message") == [{"message_id": published["message_id"]}]
    assert co.get_deletion(deletion["id"])["status"] == "done"


def test_album_auto_delete_removes_every_message():
    post_id = insert_post(get_current_kyiv_time(), **album_columns(4))
    _set(delete_after=60)
    bot = OptionsBot()
    p = _publish(post_id, bot)
    [deletion] = co.pending_deletions()
    asyncio.run(p._run_deletion(deletion["id"]))
    [call] = bot.call("delete_messages")
    assert call["message_ids"] == Database.get_published_message(post_id)["message_ids"]
    assert len(call["message_ids"]) == 4


def test_post_override_never_deletes_in_an_auto_delete_channel():
    _set(delete_after=60)
    post_id = insert_post(get_current_kyiv_time())
    assert co.set_post_override(USER, post_id, "delete_after", 0)
    _publish(post_id)
    assert co.pending_deletions() == []


def test_post_override_sets_its_own_delay():
    post_id = insert_post(get_current_kyiv_time())
    assert co.set_post_override(USER, post_id, "delete_after", 90)
    before = get_current_kyiv_time()
    _publish(post_id)
    [deletion] = co.pending_deletions()
    assert deletion["due_at"] - before >= timedelta(minutes=90)
    assert deletion["due_at"] - before < timedelta(minutes=91)


def test_no_message_id_means_no_auto_delete_and_the_owner_is_told():
    post_id = insert_post(get_current_kyiv_time())
    _set(delete_after=60, pin="silent")
    bot = OptionsBot()
    bot.no_ids = True
    _publish(post_id, bot)
    assert co.pending_deletions() == []
    assert bot.call("pin_chat_message") == []
    assert any("can't be pinned or deleted automatically" in text for text in bot.texts())


def test_each_run_of_a_recurring_post_gets_its_own_deletion():
    post_id = insert_post(get_current_kyiv_time(), is_recurring=1, recurring_interval_hours=24)
    _set(delete_after=60)
    _publish(post_id)
    conn = Database.get_connection()
    conn.execute("UPDATE posts SET scheduled_time = ? WHERE id = ?",
                 (serialize_dt(get_current_kyiv_time() - timedelta(seconds=1)), post_id))
    conn.commit()
    conn.close()
    _publish(post_id)
    deletions = co.pending_deletions()
    assert len(deletions) == 2
    assert deletions[0]["message_ids"] != deletions[1]["message_ids"]


def _deletion(minutes_from_now=0, ids=(11,), status="pending"):
    deletion_id = co.add_deletion(7, USER, int(CHANNEL), list(ids),
                                  get_current_kyiv_time() + timedelta(minutes=minutes_from_now))
    if status != "pending":
        co.finish_deletion(deletion_id, status)
    return deletion_id


def test_message_already_gone_counts_as_deleted():
    deletion_id = _deletion()
    bot = OptionsBot(errors={"delete_message": [BadRequest("Message to delete not found")]})
    asyncio.run(publisher(bot)._run_deletion(deletion_id))
    assert co.get_deletion(deletion_id)["status"] == "done"
    assert bot.texts() == []


@pytest.mark.parametrize("error", [
    BadRequest("Message can't be deleted for everyone"),
    Forbidden("Forbidden: bot is not a member of the channel chat"),
    BadRequest("Chat not found"),
])
def test_refused_delete_is_recorded_and_the_owner_told(error):
    Database.add_user_channel(USER, CHANNEL, "Alpha")
    deletion_id = _deletion(ids=(11,))
    bot = OptionsBot(errors={"delete_message": [error]})
    p = publisher(bot)
    asyncio.run(p._run_deletion(deletion_id))
    record = co.get_deletion(deletion_id)
    assert record["status"] == "failed" and record["error"] == str(error)
    [text] = bot.texts()
    check_telegram_html(text)
    assert "Auto-delete failed" in text and "48 hours" in text
    assert "https://t.me/c/1234567890/11" in text
    assert p.scheduler.jobs == {}


def test_flood_control_and_network_trouble_try_again_then_give_up():
    deletion_id = _deletion(ids=(11, 12))
    errors = [RetryAfter(30)] + [NetworkError("Bad Gateway")] * 10
    bot = OptionsBot(errors={"delete_messages": errors})
    p = publisher(bot)
    asyncio.run(p._run_deletion(deletion_id))
    record = co.get_deletion(deletion_id)
    assert record["status"] == "pending" and record["attempts"] == 1
    job = p.scheduler.jobs[f"autodelete_{deletion_id}"]
    assert job.run_date == record["due_at"]
    assert timedelta(seconds=25) < record["due_at"] - get_current_kyiv_time() <= timedelta(seconds=32)
    for _ in range(3):
        asyncio.run(p._run_deletion(deletion_id))
    assert co.get_deletion(deletion_id)["attempts"] == 4
    assert co.get_deletion(deletion_id)["status"] == "pending"
    asyncio.run(p._run_deletion(deletion_id))
    assert co.get_deletion(deletion_id)["status"] == "failed"
    assert len(bot.texts()) == 1


def test_a_finished_deletion_is_not_run_again():
    deletion_id = _deletion(status="done")
    bot = OptionsBot()
    asyncio.run(publisher(bot)._run_deletion(deletion_id))
    assert bot.calls == []


def test_startup_rearms_pending_deletions():
    overdue_a = _deletion(minutes_from_now=-120)
    overdue_b = _deletion(minutes_from_now=-5)
    future = _deletion(minutes_from_now=300)
    _deletion(minutes_from_now=-10, status="done")
    _deletion(minutes_from_now=10, status="failed")
    p = publisher(OptionsBot())
    now = get_current_kyiv_time()
    p._schedule_existing_deletions()
    assert set(p.scheduler.jobs) == {f"autodelete_{i}" for i in (overdue_a, overdue_b, future)}
    first = p.scheduler.jobs[f"autodelete_{overdue_a}"].run_date
    second = p.scheduler.jobs[f"autodelete_{overdue_b}"].run_date
    assert now < first < second <= now + timedelta(seconds=30)
    assert p.scheduler.jobs[f"autodelete_{future}"].run_date == co.get_deletion(future)["due_at"]


def test_start_arms_deletions_after_posts(monkeypatch):
    from bot.scheduler import PostScheduler
    order = []
    p = publisher()
    p.scheduler.start = lambda: None
    monkeypatch.setattr(PostScheduler, "_schedule_existing_posts", lambda self: order.append("posts"))
    monkeypatch.setattr(PostScheduler, "_schedule_existing_deletions", lambda self: order.append("deletions"))
    p.start()
    assert order == ["posts", "deletions"]


# --- storage --------------------------------------------------------------------------------


def test_migration_is_repeatable_and_adds_the_columns():
    init_database()
    init_database()
    conn = Database.get_connection()
    try:
        channel_cols = {r[1] for r in conn.execute("PRAGMA table_info(user_channels)")}
        post_cols = {r[1] for r in conn.execute("PRAGMA table_info(posts)")}
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        conn.close()
    assert {"opt_silent", "opt_protect", "opt_spoiler", "opt_caption_above", "opt_pin",
            "opt_delete_after_minutes"} <= channel_cols
    assert {"opt_spoiler", "opt_pin", "opt_delete_after_minutes"} <= post_cols
    assert "scheduled_deletions" in tables


def test_backups_keep_post_overrides():
    post_id = insert_post(get_current_kyiv_time() + timedelta(days=1))
    co.set_post_override(USER, post_id, "pin", "notify")
    co.set_post_override(USER, post_id, "delete_after", 0)
    co.set_post_override(USER, post_id, "spoiler", True)
    assert Database.save_backup(USER, "opts")
    data = json.loads(raw_backup(USER, "opts"))
    [entry] = data["posts"] if isinstance(data, dict) else data
    assert (entry["opt_pin"], entry["opt_delete_after_minutes"], entry["opt_spoiler"]) == ("notify", 0, 1)


def raw_backup(user_id, name):
    conn = Database.get_connection()
    try:
        return conn.execute("SELECT backup_data FROM post_backups WHERE user_id = ? AND backup_name = ?",
                            (user_id, name)).fetchone()[0]
    finally:
        conn.close()


def test_duration_parsing_and_wording():
    assert co.parse_duration_minutes("90m") == 90
    assert co.parse_duration_minutes("3h") == 180
    assert co.parse_duration_minutes("2") == 120
    assert co.parse_duration_minutes("1d 6h") == 30 * 60
    assert co.parse_duration_minutes("1h30m") == 90
    assert co.parse_duration_minutes("2 days") == 2880
    for bad in ("", "soon", "3x", "h", "1h soon", "9" * 50):
        assert co.parse_duration_minutes(bad) is None
    assert co.describe_minutes(None) == "never"
    assert co.describe_minutes(45) == "45 min"
    assert co.describe_minutes(360) == "6 h"
    assert co.describe_minutes(10080) == "7 d"
    assert co.describe_minutes(1530) == "1 d 1 h 30 min"



def test_published_notice_offers_to_edit_the_caption():
    post_id = insert_post(get_current_kyiv_time())
    bot = OptionsBot()
    _publish(post_id, bot)
    [(_chat, _text, kwargs)] = bot.messages
    [[button]] = kwargs["reply_markup"].inline_keyboard
    assert button.callback_data == f"pubedit_{post_id}"


def test_recurring_notice_has_no_edit_button():
    post_id = insert_post(get_current_kyiv_time(), is_recurring=1, recurring_interval_hours=24)
    bot = OptionsBot()
    _publish(post_id, bot)
    [(_chat, _text, kwargs)] = bot.messages
    assert "reply_markup" not in kwargs
