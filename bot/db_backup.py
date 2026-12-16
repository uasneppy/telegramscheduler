"""Nightly off-site backup: a compressed, consistent copy of the database sent to ADMIN_CHAT_ID.

The copy is taken with SQLite's online backup API, which reads one consistent
snapshot (the WAL included) while the bot keeps writing; a plain file copy of a
WAL database can be torn or miss recent commits. The copy is gzipped and sent as
a document. Nothing here ever raises into the bot: a failure is logged, and the
admin is told when Telegram can be reached.
"""

import asyncio
import gzip
import logging
import os
import shutil
import sqlite3
import tempfile

import config

from .utils import get_current_kyiv_time, get_kyiv_timezone

logger = logging.getLogger(__name__)

# Telegram's limit for a file a bot uploads (Bot API: 50 MB)
MAX_UPLOAD_BYTES = 50 * 1000 * 1000

# Work files live next to the database (same disk), in folders with this prefix
TEMP_PREFIX = ".nightly-db-backup-"

JOB_ID = 'nightly_db_backup'


def _size_text(size: int) -> str:
    if size < 1000 * 1000:
        return f"{max(size, 1) / 1000:.0f} KB"
    return f"{size / (1000 * 1000):.1f} MB"


def _read_bytes(path: str) -> bytes:
    with open(path, 'rb') as f:
        return f.read()


def snapshot_database(dest_gz_path: str) -> int:
    """Write a consistent, gzipped copy of the database to dest_gz_path; returns its size in bytes.

    Blocking (runs in a worker thread); uses its own connections.
    """
    workdir = tempfile.mkdtemp(prefix=TEMP_PREFIX, dir=config.DATA_DIR)
    try:
        plain = os.path.join(workdir, "bot_data.db")
        source = sqlite3.connect(config.DATABASE_PATH, timeout=15.0)
        try:
            copy = sqlite3.connect(plain)
            try:
                source.backup(copy)
                # A single self-contained file: no -wal/-shm needed to open it
                copy.execute("PRAGMA journal_mode=DELETE")
            finally:
                copy.close()
        finally:
            source.close()
        with open(plain, 'rb') as f_in, gzip.open(dest_gz_path, 'wb', compresslevel=6) as f_out:
            shutil.copyfileobj(f_in, f_out, 1024 * 1024)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    return os.path.getsize(dest_gz_path)


async def _tell_admin(bot, chat_id, text: str):
    try:
        await bot.send_message(chat_id=chat_id, text=text)
    except Exception as e:
        logger.error(f"Nightly database backup: could not message the admin chat: {e}")


async def send_nightly_db_backup(bot, chat_id) -> str:
    """Send tonight's database backup to chat_id.

    Returns 'sent', 'too_big' (a message said so instead), 'failed' or 'disabled'
    (no chat). Never raises.
    """
    if not chat_id:
        return 'disabled'
    workdir = None
    try:
        workdir = tempfile.mkdtemp(prefix=TEMP_PREFIX, dir=config.DATA_DIR)
        stamp = get_current_kyiv_time().strftime('%Y-%m-%d')
        filename = f"bot_data-{stamp}.db.gz"
        path = os.path.join(workdir, filename)

        try:
            size = await asyncio.to_thread(snapshot_database, path)
        except Exception:
            logger.exception("Nightly database backup: could not copy the database")
            await _tell_admin(bot, chat_id, "⚠️ Tonight's database backup failed: the database could not be "
                                            "copied. See the bot's log.")
            return 'failed'

        if size > MAX_UPLOAD_BYTES:
            logger.warning(f"Nightly database backup not sent: {size} bytes compressed, over the upload limit")
            await _tell_admin(bot, chat_id, (
                f"⚠️ Tonight's database backup is {_size_text(size)} compressed, over Telegram's 50 MB "
                f"limit for bots, so it was not sent. Copy {os.path.basename(config.DATABASE_PATH)} "
                f"from the bot's data folder on the server instead."
            ))
            return 'too_big'

        try:
            # Read off the event loop (the upload library would read the file on it)
            document = await asyncio.to_thread(_read_bytes, path)
            await bot.send_document(
                chat_id=chat_id,
                document=document,
                filename=filename,
                caption=f"🗄️ Nightly database backup, {stamp} ({_size_text(size)} compressed).",
                read_timeout=300,
                write_timeout=300,
            )
        except Exception as e:
            logger.error(f"Nightly database backup: sending failed: {e}")
            await _tell_admin(bot, chat_id, f"⚠️ Tonight's database backup could not be sent ({type(e).__name__}). "
                                            f"The next one runs tomorrow night.")
            return 'failed'

        logger.info(f"Nightly database backup sent ({size} bytes)")
        return 'sent'
    except Exception:
        logger.exception("Nightly database backup failed")
        return 'failed'
    finally:
        if workdir:
            shutil.rmtree(workdir, ignore_errors=True)


async def _nightly_job(bot):
    await send_nightly_db_backup(bot, config.ADMIN_CHAT_ID)


def schedule_nightly_db_backup(scheduler, bot) -> bool:
    """Add the nightly backup job; False when it is off.

    scheduler is the PostScheduler (its APScheduler gets the job) or an APScheduler.

    Off without ADMIN_CHAT_ID or with NIGHTLY_DB_BACKUP=false. Runs at
    NIGHTLY_DB_BACKUP_HOUR:00 Kyiv time; a run missed by up to an hour (busy
    loop, short downtime) still happens.
    """
    if not config.ADMIN_CHAT_ID:
        logger.info("Nightly database backup off: ADMIN_CHAT_ID is not set")
        return False
    if not config.NIGHTLY_DB_BACKUP:
        logger.info("Nightly database backup off: NIGHTLY_DB_BACKUP=false")
        return False
    try:
        jobs = getattr(scheduler, 'scheduler', scheduler)
        jobs.add_job(
            _nightly_job,
            'cron',
            args=[bot],
            hour=config.NIGHTLY_DB_BACKUP_HOUR,
            minute=0,
            timezone=get_kyiv_timezone(),
            id=JOB_ID,
            replace_existing=True,
            misfire_grace_time=3600,
            coalesce=True,
        )
    except Exception:
        logger.exception("Nightly database backup could not be scheduled")
        return False
    logger.info(f"Scheduled the nightly database backup at {config.NIGHTLY_DB_BACKUP_HOUR:02d}:00 Kyiv time")
    return True
