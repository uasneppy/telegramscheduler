"""The Docker health check: a heartbeat written from the bot's event loop.

- start_heartbeat() writes a first beat at once and keeps writing from a scheduler job
  that runs on the event loop (a stuck loop stops the beats).
- `python -I bot/heartbeat.py` (the image's HEALTHCHECK) passes on a fresh heartbeat and
  fails on a stale, missing or garbled one.
- main.post_init starts the heartbeat in DATA_DIR.
"""

import asyncio
import os
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest
from apscheduler.schedulers.asyncio import AsyncIOScheduler

import config
from bot import heartbeat

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "bot", "heartbeat.py")


@pytest.fixture
def data_dir(tmp_path):
    return str(tmp_path)


def test_fresh_heartbeat_is_healthy(data_dir):
    path = heartbeat.heartbeat_path(data_dir)
    assert heartbeat.write_heartbeat(path, now=1000.0)
    assert heartbeat.check_heartbeat(path, max_age=180, now=1100.0)[0] is True


def test_stale_heartbeat_is_unhealthy(data_dir):
    path = heartbeat.heartbeat_path(data_dir)
    heartbeat.write_heartbeat(path, now=1000.0)
    healthy, message = heartbeat.check_heartbeat(path, max_age=180, now=1181.0)
    assert healthy is False
    assert "181 s old" in message


def test_missing_or_garbled_heartbeat_is_unhealthy(data_dir):
    path = heartbeat.heartbeat_path(data_dir)
    assert heartbeat.check_heartbeat(path)[0] is False
    with open(path, "w") as f:
        f.write("not a time")
    assert heartbeat.check_heartbeat(path)[0] is False


def test_heartbeat_path_follows_data_dir(monkeypatch):
    monkeypatch.setenv("DATA_DIR", "/srv/botdata")
    assert heartbeat.heartbeat_path() == "/srv/botdata/heartbeat"
    assert heartbeat.heartbeat_path("/other") == "/other/heartbeat"


def test_write_failure_is_logged_once_and_never_raises(tmp_path, caplog):
    path = str(tmp_path / "no-such-dir" / "heartbeat")
    heartbeat._write_failing = False
    assert heartbeat.write_heartbeat(path) is False
    assert heartbeat.write_heartbeat(path) is False
    warnings = [r for r in caplog.records if "Could not write" in r.getMessage()]
    assert len(warnings) == 1
    assert heartbeat.write_heartbeat(str(tmp_path / "heartbeat")) is True
    assert heartbeat._write_failing is False


def test_scheduler_job_keeps_the_heartbeat_fresh(data_dir, monkeypatch):
    monkeypatch.setattr(heartbeat, "INTERVAL_SECONDS", 0.05)
    beats = []
    real_write = heartbeat.write_heartbeat

    def recording_write(path, now=None):
        beats.append(asyncio.get_running_loop() if _in_loop() else None)
        return real_write(path, now)

    monkeypatch.setattr(heartbeat, "write_heartbeat", recording_write)

    async def run():
        scheduler = AsyncIOScheduler()
        scheduler.start()
        try:
            path = heartbeat.start_heartbeat(scheduler, data_dir)
            assert len(beats) == 1  # the first beat is written at once
            await asyncio.sleep(0.4)
            job = scheduler.get_job(heartbeat.JOB_ID)
            assert job is not None
            return path, asyncio.get_running_loop()
        finally:
            scheduler.shutdown(wait=False)

    path, loop = asyncio.run(run())
    assert path == os.path.join(data_dir, "heartbeat")
    assert len(beats) >= 3
    # Every scheduled beat ran on the bot's event loop, not in a worker thread
    assert all(b is loop for b in beats[1:])
    assert heartbeat.check_heartbeat(path, max_age=5)[0] is True


def _in_loop():
    try:
        asyncio.get_running_loop()
        return True
    except RuntimeError:
        return False


def test_accepts_the_post_scheduler_itself(data_dir):
    async def run():
        aps = AsyncIOScheduler()
        aps.start()
        try:
            assert heartbeat.start_heartbeat(SimpleNamespace(scheduler=aps), data_dir)
            return [j.id for j in aps.get_jobs()]
        finally:
            aps.shutdown(wait=False)

    assert asyncio.run(run()) == [heartbeat.JOB_ID]


def test_a_heartbeat_that_cannot_start_never_stops_the_bot(data_dir, caplog):
    class Broken:
        def add_job(self, *args, **kwargs):
            raise RuntimeError("scheduler is shut down")

    assert heartbeat.start_heartbeat(Broken(), data_dir) is None
    assert "not started" in caplog.text


def test_starting_twice_keeps_one_job(data_dir):
    async def run():
        scheduler = AsyncIOScheduler()
        scheduler.start()
        try:
            heartbeat.start_heartbeat(scheduler, data_dir)
            heartbeat.start_heartbeat(scheduler, data_dir)
            return [j.id for j in scheduler.get_jobs()]
        finally:
            scheduler.shutdown(wait=False)

    assert asyncio.run(run()) == [heartbeat.JOB_ID]


# --- the HEALTHCHECK command itself ----------------------------------------------------------


def _check(data_dir, *args):
    env = {**os.environ, "DATA_DIR": data_dir}
    return subprocess.run([sys.executable, "-I", SCRIPT, *args], env=env,
                          capture_output=True, text=True, timeout=30, check=False)


def test_healthcheck_command_passes_on_a_fresh_heartbeat(data_dir):
    heartbeat.write_heartbeat(heartbeat.heartbeat_path(data_dir))
    result = _check(data_dir)
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.startswith("healthy")


def test_healthcheck_command_fails_on_a_stale_or_missing_heartbeat(data_dir):
    missing = _check(data_dir)
    assert missing.returncode == 1
    assert "no heartbeat" in missing.stdout

    heartbeat.write_heartbeat(heartbeat.heartbeat_path(data_dir), now=time.time() - 600)
    stale = _check(data_dir)
    assert stale.returncode == 1
    assert "unhealthy" in stale.stdout
    assert _check(data_dir, "900").returncode == 0  # a looser limit given as argument


# --- the call site ---------------------------------------------------------------------------


def test_post_init_starts_the_heartbeat(monkeypatch):
    import main

    started = []

    class FakePostScheduler:
        def __init__(self, bot=None):
            self.scheduler = object()

        def start(self):
            pass

    monkeypatch.setattr(main, "PostScheduler", FakePostScheduler)
    monkeypatch.setattr(main, "start_heartbeat", lambda sched, data_dir: started.append((sched, data_dir)))
    monkeypatch.setattr(main.config, "WEB_BASE_URL", None)

    class Bot:
        async def set_my_commands(self, commands):
            pass

    application = SimpleNamespace(bot=Bot(), bot_data={})
    asyncio.run(main.post_init(application))

    scheduler = application.bot_data["scheduler"]
    assert started == [(scheduler, config.DATA_DIR)]
