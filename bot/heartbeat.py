"""Liveness heartbeat for the Docker health check.

While the bot runs, a job on its scheduler rewrites DATA_DIR/heartbeat every
INTERVAL_SECONDS with the current time. The job is a coroutine, so APScheduler runs it
on the bot's event loop: a fresh heartbeat means the process is up, the event loop is
not stuck (a blocking call that holds the loop also stops the beats) and the scheduler
still fires its jobs. The web board runs on the same loop, so it is covered too.

The image's HEALTHCHECK runs this file as a script:

    python -I /app/bot/heartbeat.py [max_age_seconds]

It exits 0 while the heartbeat is at most MAX_AGE_SECONDS old and 1 otherwise. It uses
only the standard library and reads DATA_DIR from the environment (as config.py does),
so a check is quick and does not import the bot.
"""

import logging
import os
import sys
import time

logger = logging.getLogger(__name__)

HEARTBEAT_FILENAME = "heartbeat"
INTERVAL_SECONDS = 30
MAX_AGE_SECONDS = 180
JOB_ID = "heartbeat"

_write_failing = False


def heartbeat_path(data_dir=None):
    """Where the heartbeat lives: DATA_DIR/heartbeat (DATA_DIR defaults to /data, as in config.py)."""
    return os.path.join(data_dir or os.environ.get("DATA_DIR", "/data"), HEARTBEAT_FILENAME)


def write_heartbeat(path, now=None):
    """Store `now` (default: the current time) in `path`, atomically. Never raises.

    A failed write is logged once, not every beat, until a write succeeds again.
    """
    global _write_failing
    now = time.time() if now is None else now
    tmp = f"{path}.tmp"
    try:
        with open(tmp, "w", encoding="ascii") as f:
            f.write(f"{now:.3f}\n")
        os.replace(tmp, path)
    except OSError as e:
        if not _write_failing:
            logger.warning(f"Could not write the health-check heartbeat {path}: {e}")
        _write_failing = True
        return False
    if _write_failing:
        logger.info("Health-check heartbeat is being written again")
    _write_failing = False
    return True


def check_heartbeat(path, max_age=MAX_AGE_SECONDS, now=None):
    """Return (healthy, message) for the heartbeat in `path`."""
    now = time.time() if now is None else now
    try:
        with open(path, encoding="ascii") as f:
            beat = float(f.read().strip())
    except FileNotFoundError:
        return False, f"no heartbeat at {path} yet"
    except (OSError, ValueError, UnicodeDecodeError) as e:
        return False, f"unreadable heartbeat {path}: {e}"
    age = now - beat
    if age > max_age:
        return False, f"heartbeat is {age:.0f} s old (limit {max_age} s): the bot is stuck or not running"
    return True, f"heartbeat {max(age, 0):.0f} s old"


async def _beat(path):
    write_heartbeat(path)


def start_heartbeat(scheduler, data_dir=None):
    """Write a first heartbeat now and keep writing it from a job on the bot's scheduler.

    `scheduler` is the PostScheduler (or its APScheduler instance). This never raises:
    a heartbeat that cannot start is logged and the bot carries on (the health check
    then reports the container unhealthy). Returns the heartbeat's path, or None.
    """
    path = heartbeat_path(data_dir)
    try:
        aps = getattr(scheduler, "scheduler", scheduler)
        write_heartbeat(path)
        aps.add_job(
            _beat,
            "interval",
            seconds=INTERVAL_SECONDS,
            args=[path],
            id=JOB_ID,
            replace_existing=True,
            coalesce=True,
            max_instances=1,
            misfire_grace_time=None,  # a late beat still runs (once) when the loop frees up
        )
    except Exception:
        logger.exception("Health-check heartbeat not started; the bot carries on without it")
        return None
    logger.info(f"Health-check heartbeat every {INTERVAL_SECONDS} s in {path}")
    return path


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    max_age = MAX_AGE_SECONDS
    if argv:
        try:
            max_age = float(argv[0])
        except ValueError:
            print(f"usage: heartbeat.py [max_age_seconds], not {argv[0]!r}", file=sys.stderr)
            return 2
    healthy, message = check_heartbeat(heartbeat_path(), max_age)
    print(("healthy: " if healthy else "unhealthy: ") + message)
    return 0 if healthy else 1


if __name__ == "__main__":
    sys.exit(main())
