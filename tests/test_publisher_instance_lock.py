"""Bug 6: only one bot process may use a data folder.

Two processes on one DATA_DIR (a native run next to the container, an overlapping
deploy) marked each other's in-flight posts failed and both sent digests. The bot now
holds an fcntl lock on DATA_DIR/bot.lock for its whole life; a second process waits a
short while (a compose restart overlaps for a moment), then exits with a clear error.
A crashed process's lock dies with it, so a restart is never blocked.
"""

import os
import signal
import subprocess
import sys
import tempfile
import textwrap
import time

import pytest

from bot.instance_lock import InstanceLockError, acquire_instance_lock

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

HOLDER = textwrap.dedent("""
    import sys, time
    sys.path.insert(0, {repo!r})
    from bot.instance_lock import acquire_instance_lock
    lock = acquire_instance_lock(sys.argv[1], wait_seconds=0)
    print("locked", flush=True)
    time.sleep(60)
""")


def _start_holder(data_dir):
    proc = subprocess.Popen([sys.executable, "-c", HOLDER.format(repo=REPO), data_dir],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    assert proc.stdout.readline().strip() == "locked"
    return proc


def test_second_instance_is_refused_while_the_first_runs():
    data_dir = tempfile.mkdtemp()
    holder = _start_holder(data_dir)
    try:
        started = time.monotonic()
        with pytest.raises(InstanceLockError) as refused:
            acquire_instance_lock(data_dir, wait_seconds=0.5)
        assert time.monotonic() - started >= 0.5
        assert data_dir in str(refused.value)
        assert str(holder.pid) in str(refused.value)
    finally:
        holder.kill()
        holder.wait()


def test_lock_of_a_crashed_process_does_not_block_the_next_start():
    data_dir = tempfile.mkdtemp()
    holder = _start_holder(data_dir)
    holder.send_signal(signal.SIGKILL)
    holder.wait()

    lock = acquire_instance_lock(data_dir, wait_seconds=0)
    try:
        assert os.path.exists(os.path.join(data_dir, "bot.lock"))
    finally:
        lock.release()


def test_lock_released_by_the_first_is_taken_while_waiting():
    data_dir = tempfile.mkdtemp()
    holder = _start_holder(data_dir)
    try:
        subprocess.Popen(["sh", "-c", f"sleep 0.5; kill {holder.pid}"])
        lock = acquire_instance_lock(data_dir, wait_seconds=10)
        lock.release()
    finally:
        holder.kill()
        holder.wait()


def test_same_process_can_take_it_again_after_release():
    data_dir = tempfile.mkdtemp()
    acquire_instance_lock(data_dir, wait_seconds=0).release()
    acquire_instance_lock(data_dir, wait_seconds=0).release()


def test_main_exits_with_a_clear_error_when_another_instance_runs(monkeypatch, caplog):
    import main

    def refused(*args, **kwargs):
        raise InstanceLockError("Another bot process (pid 4242) is already using /data")

    initialized = []
    monkeypatch.setattr(main, "acquire_instance_lock", refused)
    monkeypatch.setattr(main, "init_database", lambda: initialized.append(True))

    with pytest.raises(SystemExit) as exited:
        main.main()

    assert exited.value.code == 1
    assert initialized == []
    assert any("Another bot process" in r.getMessage() and r.levelname == "ERROR" for r in caplog.records)
