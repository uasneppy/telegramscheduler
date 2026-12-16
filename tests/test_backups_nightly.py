"""Nightly off-site backup of the database to ADMIN_CHAT_ID.

- A consistent copy (SQLite backup API, safe with WAL and writers) is gzipped and
  sent as a document once a night, at NIGHTLY_DB_BACKUP_HOUR (Kyiv time).
- NIGHTLY_DB_BACKUP=false, or no ADMIN_CHAT_ID, turns it off.
- Over Telegram's 50 MB bot upload limit a message says so instead.
- A failed send never raises (the bot carries on) and leaves no temporary files.
"""

import gzip
import os
import sqlite3

import pytest
from handler_helpers import FakeBot, run
from telegram.error import NetworkError

import config
from bot import db_backup
from bot.database import Database

ADMIN = "777"


def _add_posts(n=3):
    Database.add_user_channel(1, "-1001", "Chan")
    for i in range(n):
        Database.add_post(1, f"/data/uploads/{i}.jpg", mode=1, channel_id="-1001", description=f"post {i}")


def _leftovers():
    return [name for name in os.listdir(config.DATA_DIR) if name.startswith(db_backup.TEMP_PREFIX)]


def test_snapshot_is_a_consistent_gzipped_database(tmp_path):
    _add_posts()
    # A writer holds the WAL open with committed and uncommitted rows: the copy has the committed ones
    writer = Database.get_connection()
    writer.execute("UPDATE posts SET description = 'committed' WHERE id = 1")
    writer.commit()
    writer.execute("BEGIN IMMEDIATE")
    writer.execute("UPDATE posts SET description = 'not committed' WHERE id = 2")
    try:
        target = tmp_path / "copy.db.gz"
        size = db_backup.snapshot_database(str(target))
    finally:
        writer.rollback()
        writer.close()

    assert size == target.stat().st_size
    plain = tmp_path / "copy.db"
    with gzip.open(target, 'rb') as src, open(plain, 'wb') as dst:
        dst.write(src.read())
    conn = sqlite3.connect(plain)
    assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    rows = dict(conn.execute("SELECT id, description FROM posts").fetchall())
    conn.close()
    assert rows == {1: 'committed', 2: 'post 1', 3: 'post 2'}


def test_sends_the_backup_as_a_document():
    _add_posts()
    bot = FakeBot()
    assert run(db_backup.send_nightly_db_backup(bot, ADMIN)) == 'sent'
    docs = bot.sent('send_document')
    assert len(docs) == 1
    assert docs[0]['chat_id'] == ADMIN
    assert docs[0]['filename'].startswith("bot_data-") and docs[0]['filename'].endswith(".db.gz")
    assert "Nightly database backup" in docs[0]['caption']
    assert _leftovers() == []


def test_too_big_for_telegram_sends_a_message_instead(monkeypatch):
    _add_posts()
    monkeypatch.setattr(db_backup, 'MAX_UPLOAD_BYTES', 10)
    bot = FakeBot()
    assert run(db_backup.send_nightly_db_backup(bot, ADMIN)) == 'too_big'
    assert bot.sent('send_document') == []
    texts = [kw['text'] for kw in bot.sent('send_message')]
    assert len(texts) == 1 and "50 MB" in texts[0] and texts[0]
    assert _leftovers() == []


def test_a_failed_send_never_raises():
    _add_posts()
    bot = FakeBot()
    bot.fail_with['send_document'] = NetworkError("connection reset")
    assert run(db_backup.send_nightly_db_backup(bot, ADMIN)) == 'failed'
    # The admin is told, when Telegram can be reached at all
    assert any("could not be sent" in kw['text'] for kw in bot.sent('send_message'))
    assert _leftovers() == []

    bot = FakeBot()
    bot.fail_with['send_document'] = NetworkError("down")
    bot.fail_with['send_message'] = NetworkError("still down")
    assert run(db_backup.send_nightly_db_backup(bot, ADMIN)) == 'failed'


def test_a_failed_snapshot_never_raises(monkeypatch):
    def broken(_path):
        raise sqlite3.OperationalError("disk I/O error")
    monkeypatch.setattr(db_backup, 'snapshot_database', broken)
    bot = FakeBot()
    assert run(db_backup.send_nightly_db_backup(bot, ADMIN)) == 'failed'
    assert bot.sent('send_document') == []


def test_no_admin_chat_sends_nothing():
    bot = FakeBot()
    assert run(db_backup.send_nightly_db_backup(bot, None)) == 'disabled'
    assert bot.calls == []


class FakeAPScheduler:
    def __init__(self):
        self.jobs = {}

    def add_job(self, func, trigger=None, id=None, **kwargs):
        self.jobs[id] = {'func': func, 'trigger': trigger, **kwargs}


def test_scheduled_nightly_at_the_configured_hour(monkeypatch):
    monkeypatch.setattr(config, 'ADMIN_CHAT_ID', ADMIN)
    monkeypatch.setattr(config, 'NIGHTLY_DB_BACKUP', True)
    monkeypatch.setattr(config, 'NIGHTLY_DB_BACKUP_HOUR', 5)
    jobs = FakeAPScheduler()
    bot = FakeBot()
    assert db_backup.schedule_nightly_db_backup(jobs, bot)
    job = jobs.jobs['nightly_db_backup']
    assert job['trigger'] == 'cron' and job['hour'] == 5 and job['minute'] == 0
    assert job['misfire_grace_time'] >= 3600 and job['coalesce']
    # The job sends to the admin chat
    run(job['func'](*job.get('args', [])))
    assert bot.sent('send_document')[0]['chat_id'] == ADMIN


@pytest.mark.parametrize("enabled, admin", [(False, ADMIN), (True, None)])
def test_off_without_admin_chat_or_when_disabled(monkeypatch, enabled, admin):
    monkeypatch.setattr(config, 'ADMIN_CHAT_ID', admin)
    monkeypatch.setattr(config, 'NIGHTLY_DB_BACKUP', enabled)
    jobs = FakeAPScheduler()
    assert not db_backup.schedule_nightly_db_backup(jobs, FakeBot())
    assert jobs.jobs == {}


@pytest.mark.parametrize("raw, expected", [
    (None, True), ("", True), ("true", True), ("1", True), ("yes", True), ("on", True),
    ("false", False), ("False", False), ("0", False), ("no", False), ("off", False),
])
def test_switch_parsing(raw, expected):
    assert config._parse_bool(raw, default=True) is expected


@pytest.mark.parametrize("raw, expected", [(None, 4), ("", 4), ("0", 0), ("23", 23), ("24", 4), ("-1", 4),
                                           ("3am", 4)])
def test_hour_parsing(raw, expected):
    assert config._parse_hour(raw, default=4) == expected


def test_main_schedules_the_nightly_backup_at_startup(monkeypatch):
    from types import SimpleNamespace

    import main

    jobs = FakeAPScheduler()

    class Scheduler:
        def __init__(self, bot=None):
            self.scheduler = jobs

        def start(self):
            pass

    class Bot(FakeBot):
        async def set_my_commands(self, commands):
            pass

    monkeypatch.setattr(main, 'PostScheduler', Scheduler)
    monkeypatch.setattr(config, 'WEB_BASE_URL', None)
    monkeypatch.setattr(config, 'ADMIN_CHAT_ID', ADMIN)
    monkeypatch.setattr(config, 'NIGHTLY_DB_BACKUP', True)
    application = SimpleNamespace(bot=Bot(), bot_data={})
    run(main.post_init(application))
    assert db_backup.JOB_ID in jobs.jobs
