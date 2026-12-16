"""Bug 13: shutting down never turns an unsent post into "may already be in the channel".

A post still in the pause before its send, or waiting out a RetryAfter, never reached
Telegram: on shutdown it goes back to pending (the next start sends it). Only a send
that was actually in flight is left for the startup check. The scheduler is stopped
before python-telegram-bot closes its HTTP client (post_stop runs before shutdown).
"""

import asyncio
from types import SimpleNamespace

import pytest
from publisher_fakes import FakeBot, insert_post, publisher, row
from telegram.error import RetryAfter

from bot.utils import get_current_kyiv_time


def _cancel_after(coro_factory, delay):
    async def scenario():
        task = asyncio.create_task(coro_factory())
        await asyncio.sleep(delay)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    asyncio.run(scenario())


def test_post_cancelled_in_the_pause_before_sending_goes_back_to_pending():
    post_id = insert_post(get_current_kyiv_time())
    bot = FakeBot()
    p = publisher(bot)

    _cancel_after(lambda: p._post_to_channel(post_id), 0.2)

    assert bot.sends() == []
    assert row(post_id)["status"] == "pending"


@pytest.mark.filterwarnings("ignore:.*retry_after")
def test_post_cancelled_while_waiting_out_a_flood_wait_goes_back_to_pending():
    post_id = insert_post(get_current_kyiv_time())
    bot = FakeBot(errors={"send_photo": [RetryAfter(30)]})
    p = publisher(bot)

    _cancel_after(lambda: p._post_to_channel(post_id), 1.5)

    assert bot.sends() == ["send_photo"]
    assert row(post_id)["status"] == "pending"


def test_post_cancelled_during_its_upload_is_left_for_the_startup_check():
    post_id = insert_post(get_current_kyiv_time())

    async def slow_upload(method):
        await asyncio.sleep(30)

    p = publisher(FakeBot(on_send=slow_upload))

    _cancel_after(lambda: p._post_to_channel(post_id), 1.5)

    # The upload may have reached Telegram: the next start marks it "check, then Retry"
    assert row(post_id)["status"] == "sending"


def test_graceful_stop_returns_waiting_posts_and_lets_an_upload_finish():
    waiting = insert_post(get_current_kyiv_time())
    uploading = insert_post(get_current_kyiv_time())
    upload_started = asyncio.Event

    async def scenario():
        started = upload_started()

        async def upload(method):
            started.set()
            await asyncio.sleep(0.3)

        p = publisher(FakeBot(on_send=upload))
        stopped = []
        p.scheduler.shutdown = lambda wait=True: stopped.append(wait)
        p.scheduler.pause = lambda: stopped.append("pause")
        sending = asyncio.create_task(p._post_to_channel(uploading))
        await started.wait()
        pausing = asyncio.create_task(p._post_to_channel(waiting))
        await asyncio.sleep(0.1)
        await p.stop_gracefully(upload_grace_seconds=5)
        assert sending.done() and pausing.done()
        return stopped

    stopped = asyncio.run(scenario())

    assert row(uploading)["status"] == "posted"
    assert row(waiting)["status"] == "pending"
    assert stopped[0] == "pause" and stopped[-1] is False


def test_application_stops_the_scheduler_before_closing_its_http_client(monkeypatch):
    import main
    events = []

    class Scheduler:
        async def stop_gracefully(self):
            events.append("scheduler.stop")

        def stop(self):
            events.append("scheduler.stop (sync)")

    application = SimpleNamespace(bot_data={"scheduler": Scheduler(), "web_runner": None})

    asyncio.run(main.post_stop(application))
    asyncio.run(main.post_shutdown(application))  # runs after the HTTP client is closed

    assert events == ["scheduler.stop"]


def test_main_registers_post_stop(monkeypatch):
    import main
    built = {}

    class Builder:
        def __getattr__(self, name):
            return lambda *args, **kwargs: self

        def build(self):
            app = SimpleNamespace(add_handler=lambda *a, **k: None, add_error_handler=lambda *a, **k: None,
                                  run_polling=lambda **k: None)
            built["app"] = app
            return app

    monkeypatch.setattr(main.Application, "builder", staticmethod(lambda: Builder()))
    monkeypatch.setattr(main, "acquire_instance_lock", lambda *a, **k: object())
    main.main()

    assert built["app"].post_stop is main.post_stop
    assert built["app"].post_shutdown is main.post_shutdown
