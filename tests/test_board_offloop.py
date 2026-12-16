"""Heavy database work runs in a worker thread, not on the event loop.

A bulk change or a big query on the loop holds up every other update and every
publish while it runs. These tests replace the Database call with a recorder
and check that it ran on a thread other than the loop's.
"""

import asyncio
import threading

import pytest

from editing_html_check import install
from handler_helpers import FakeUpdate, FakeUser, FakeMessage, FakeContext, press, run

from bot import utils
from bot.database import Database
from bot.handlers import menu
import bot.scheduler as scheduler_module
from publisher_fakes import FakeBot, publisher

USER_ID = 42


@pytest.fixture(autouse=True)
def html_checked(monkeypatch):
    install(monkeypatch)


class Recorder:
    """Stands in for a blocking call; remembers whether it ran on the loop's thread."""

    def __init__(self, result):
        self.result = result
        self.threads = []
        self.loop_thread = None

    def __call__(self, *args, **kwargs):
        self.threads.append(threading.get_ident())
        return self.result

    def ran_off_the_loop(self):
        return bool(self.threads) and all(t != self.loop_thread for t in self.threads)


def _patch(monkeypatch, owner, name, result):
    recorder = Recorder(result)
    monkeypatch.setattr(owner, name, staticmethod(recorder) if owner is Database else recorder)
    return recorder


def _on_loop(coro_factory, *recorders):
    async def main():
        for recorder in recorders:
            recorder.loop_thread = threading.get_ident()
        await coro_factory()
    asyncio.run(main())


# --- the scheduler's periodic jobs ------------------------------------------------------


def test_daily_cleanup_runs_the_file_cleanup_and_the_purge_in_a_thread(monkeypatch):
    files = _patch(monkeypatch, scheduler_module, "cleanup_old_media_files", 0)
    purge = _patch(monkeypatch, Database, "purge_deleted_posts", 0)
    _on_loop(lambda: publisher(FakeBot())._daily_cleanup(), files, purge)
    assert files.ran_off_the_loop() and purge.ran_off_the_loop()


def test_digest_query_runs_in_a_thread(monkeypatch):
    digest = _patch(monkeypatch, Database, "get_digest_data", {})
    _on_loop(lambda: publisher(FakeBot())._send_daily_digests(), digest)
    assert digest.ran_off_the_loop()


def test_channel_rights_check_reads_the_channels_in_a_thread(monkeypatch):
    channels = _patch(monkeypatch, Database, "get_channels_with_pending_posts", [])
    _on_loop(lambda: publisher(FakeBot())._check_channel_rights(), channels)
    assert channels.ran_off_the_loop()


def test_reminder_check_runs_its_queries_in_a_thread(monkeypatch):
    users = _patch(monkeypatch, Database, "get_users_for_reminders", [(USER_ID, 1)])
    settings = _patch(monkeypatch, Database, "get_reminder_settings", (True, 3, None))
    sent = _patch(monkeypatch, Database, "update_last_reminder_sent", None)
    bot = FakeBot()
    _on_loop(lambda: publisher(bot)._check_and_send_reminders(), users, settings, sent)
    assert users.ran_off_the_loop() and settings.ran_off_the_loop() and sent.ran_off_the_loop()
    assert any("Low Post Alert" in text for _chat, text, _kwargs in bot.messages)


# --- handlers ---------------------------------------------------------------------------


def test_stats_screens_compute_the_stats_in_a_thread(monkeypatch):
    real_stats = Database.get_user_stats(USER_ID)
    stats = _patch(monkeypatch, Database, "get_user_stats", real_stats)
    _on_loop(lambda: press(FakeUser(USER_ID), "main_stats"), stats)
    assert stats.ran_off_the_loop()

    stats.threads.clear()
    message = FakeMessage(user=FakeUser(USER_ID), text="/stats")

    _on_loop(lambda: menu.stats_handler(FakeUpdate(FakeUser(USER_ID), message=message), FakeContext()), stats)
    assert stats.ran_off_the_loop()
    assert message.texts()


def test_status_screen_computes_the_dashboard_in_a_thread(monkeypatch):
    real = Database.get_dashboard_stats(USER_ID)
    dashboard = _patch(monkeypatch, Database, "get_dashboard_stats", real)
    message = FakeMessage(user=FakeUser(USER_ID), text="/status")
    _on_loop(lambda: menu.status_handler(FakeUpdate(FakeUser(USER_ID), message=message), FakeContext()), dashboard)
    # /status computes it once itself (the menu builder it may call is synchronous)
    assert dashboard.threads and dashboard.threads[0] != dashboard.loop_thread


@pytest.mark.parametrize("button, name, result", [
    ("clearqueue_confirm", "clear_queued_posts", 2),
    ("reset_confirm", "clear_all_user_data", None),
    ("queue_shuffle", "shuffle_queued_posts", 3),
    ("delete_captions_confirm", "delete_all_captions", 1),
])
def test_bulk_changes_from_buttons_run_in_a_thread(monkeypatch, button, name, result):
    recorder = _patch(monkeypatch, Database, name, result)
    _on_loop(lambda: press(FakeUser(USER_ID), button), recorder)
    assert recorder.ran_off_the_loop(), name


def test_the_real_cleanup_still_works_from_the_job():
    # The job calls the real functions through the thread without error on an empty database.
    run(publisher(FakeBot())._daily_cleanup())
    assert utils.cleanup_old_media_files() == 0
