"""One bot process per data folder.

Two processes on the same DATA_DIR (a native run next to the container, an
overlapping deploy) would each see the other's in-flight posts as stuck, mark
them failed, and both send digests. The bot holds an exclusive fcntl lock on
DATA_DIR/bot.lock for its whole life. The kernel drops the lock when the process
ends, however it ends, so a crashed process never blocks the next start.
"""

import fcntl
import os
import time

LOCK_FILE_NAME = "bot.lock"


class InstanceLockError(RuntimeError):
    """Another process holds the data folder's lock."""


class InstanceLock:
    """A held lock; keep a reference for as long as the process runs."""

    def __init__(self, fd: int, path: str):
        self._fd = fd
        self.path = path

    def release(self):
        if self._fd is None:
            return
        try:
            fcntl.flock(self._fd, fcntl.LOCK_UN)
        finally:
            os.close(self._fd)
            self._fd = None


def _holder_pid(fd: int) -> str:
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        return os.read(fd, 32).decode("ascii", "replace").strip() or "unknown"
    except OSError:
        return "unknown"


def acquire_instance_lock(data_dir: str, wait_seconds: float = 15) -> InstanceLock:
    """Take DATA_DIR's lock, waiting up to wait_seconds for a previous process to exit.

    The short wait covers a restart where the old container is still shutting
    down. Raises InstanceLockError (naming the folder and the holder's pid) if the
    lock is still held after that.
    """
    os.makedirs(data_dir, exist_ok=True)
    path = os.path.join(data_dir, LOCK_FILE_NAME)
    # No O_TRUNC: the holder's pid stays readable until we own the lock
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    deadline = time.monotonic() + max(0.0, wait_seconds)
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except BlockingIOError:
            if time.monotonic() >= deadline:
                holder = _holder_pid(fd)
                os.close(fd)
                raise InstanceLockError(
                    f"Another bot process (pid {holder}) is already using the data folder {data_dir}. "
                    f"Stop it first: two bots on one database would post twice and fail each other's posts."
                )
            time.sleep(0.2)
        except BaseException:
            os.close(fd)
            raise
    os.ftruncate(fd, 0)
    os.write(fd, str(os.getpid()).encode("ascii"))
    os.fsync(fd)
    return InstanceLock(fd, path)
