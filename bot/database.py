"""
Database operations for storing posts and scheduling information
"""

import sqlite3
import json
import logging
import os
import re
from datetime import date, datetime, timedelta
from typing import List, Dict, Optional, Tuple

from config import DATABASE_PATH, UPLOADS_DIR
from .states import BotStates
from .utils import get_kyiv_timezone

logger = logging.getLogger(__name__)


# --- Canonical datetime handling -------------------------------------------
# All timestamps are stored as Kyiv-timezone-aware ISO strings
# ("2025-07-12T10:00:00+03:00"). Legacy rows in other formats (naive
# space-separated strings from the old sqlite adapter / CURRENT_TIMESTAMP)
# are rewritten once by the migration in init_database.

def serialize_dt(dt) -> Optional[str]:
    """Serialize a datetime (or parseable string) to canonical Kyiv ISO."""
    if dt is None:
        return None
    if isinstance(dt, str):
        dt = parse_dt(dt)
        if dt is None:
            return None
    if dt.tzinfo is None:
        dt = get_kyiv_timezone().localize(dt)
    return dt.astimezone(get_kyiv_timezone()).isoformat()


def parse_dt(value, naive_tz: str = 'kyiv') -> Optional[datetime]:
    """Parse a stored timestamp into a Kyiv-aware datetime.

    naive_tz picks the assumed zone for legacy naive values:
    'kyiv' for user-facing schedule fields, 'utc' for values written by
    SQLite's CURRENT_TIMESTAMP (posted_at / created_at).
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        try:
            dt = datetime.fromisoformat(str(value).strip())
        except (ValueError, TypeError):
            return None
    if dt.tzinfo is None:
        if naive_tz == 'utc':
            import pytz
            dt = pytz.utc.localize(dt)
        else:
            dt = get_kyiv_timezone().localize(dt)
    return dt.astimezone(get_kyiv_timezone())


def kyiv_now_iso() -> str:
    """Current time as canonical Kyiv ISO string."""
    return datetime.now(get_kyiv_timezone()).isoformat()


# WHERE condition of the monitor's writes to an overdue post (bound parameter: the
# current Kyiv time): the post is still pending and its stored time is still in the
# past. A post the web board deleted, unscheduled or moved to a new time since the
# monitor read it is left alone. Times are compared as instants: stored strings carry
# +02:00 or +03:00, so comparing them as text is wrong around the DST changes.
_STILL_OVERDUE = (
    "status = 'pending' AND scheduled_time IS NOT NULL "
    "AND CAST(strftime('%s', scheduled_time) AS INTEGER) < CAST(strftime('%s', ?) AS INTEGER)"
)

def init_database():
    """Initialize the SQLite database with required tables"""
    conn = sqlite3.connect(DATABASE_PATH)
    cursor = conn.cursor()
    
    # Create posts table
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS posts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            file_path TEXT,
            description TEXT,
            scheduled_time TIMESTAMP,
            status TEXT DEFAULT 'pending',
            mode INTEGER NOT NULL,
            is_recurring BOOLEAN DEFAULT FALSE,
            recurring_interval_hours INTEGER DEFAULT NULL,
            recurring_end_date TIMESTAMP DEFAULT NULL,
            recurring_count INTEGER DEFAULT NULL,
            recurring_posted_count INTEGER DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            posted_at TIMESTAMP NULL,
            cleanup_date TIMESTAMP NULL
        )
    ''')
    
    # Add channel_id column if it doesn't exist (migration)
    try:
        cursor.execute('ALTER TABLE posts ADD COLUMN channel_id TEXT')
        logger.info("Added channel_id column to posts table")
    except sqlite3.OperationalError:
        # Column already exists, this is fine
        pass
    
    # Add recurring posts columns if they don't exist (migration)
    recurring_columns = [
        ('is_recurring', 'BOOLEAN DEFAULT FALSE'),
        ('recurring_interval_hours', 'INTEGER DEFAULT NULL'),
        ('recurring_end_date', 'TIMESTAMP DEFAULT NULL'),
        ('recurring_count', 'INTEGER DEFAULT NULL'),
        ('recurring_posted_count', 'INTEGER DEFAULT 0')
    ]
    
    for column_name, column_def in recurring_columns:
        try:
            cursor.execute(f'ALTER TABLE posts ADD COLUMN {column_name} {column_def}')
            logger.info(f"Added {column_name} column to posts table")
        except sqlite3.OperationalError:
            # Column already exists, this is fine
            pass
    
    # Add media_type column if it doesn't exist (migration)
    try:
        cursor.execute('ALTER TABLE posts ADD COLUMN media_type TEXT DEFAULT "photo"')
        logger.info("Added media_type column to posts table")
    except sqlite3.OperationalError:
        # Column already exists, this is fine
        pass
    
    # Add cleanup_date column if it doesn't exist (migration)
    try:
        cursor.execute('ALTER TABLE posts ADD COLUMN cleanup_date TIMESTAMP NULL')
        logger.info("Added cleanup_date column to posts table")
    except sqlite3.OperationalError:
        # Column already exists, this is fine
        pass
    
    # Add retry tracking columns if they don't exist (migration)
    retry_columns = [
        ('retry_count', 'INTEGER DEFAULT 0'),
        ('last_retry_at', 'TEXT'),
        ('failure_reason', 'TEXT')
    ]
    
    for column_name, column_def in retry_columns:
        try:
            cursor.execute(f'ALTER TABLE posts ADD COLUMN {column_name} {column_def}')
            logger.info(f"Added {column_name} column to posts table")
        except sqlite3.OperationalError:
            # Column already exists, this is fine
            pass
    
    # Add media_bundle_json column if it doesn't exist (migration for album support)
    try:
        cursor.execute('ALTER TABLE posts ADD COLUMN media_bundle_json TEXT')
        logger.info("Added media_bundle_json column to posts table")
    except sqlite3.OperationalError:
        # Column already exists, this is fine
        pass
    
    # Add caption_entities column if it doesn't exist (migration for native formatting support)
    try:
        cursor.execute('ALTER TABLE posts ADD COLUMN caption_entities TEXT')
        logger.info("Added caption_entities column to posts table")
    except sqlite3.OperationalError:
        # Column already exists, this is fine
        pass
    
    # Create user_sessions table
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS user_sessions (
            user_id INTEGER PRIMARY KEY,
            current_mode TEXT DEFAULT 'idle',
            session_data TEXT,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')
    
    # Create scheduling_config table
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS scheduling_config (
            user_id INTEGER PRIMARY KEY,
            start_hour INTEGER DEFAULT 10,
            end_hour INTEGER DEFAULT 20,
            interval_hours INTEGER DEFAULT 2,
            reminder_enabled BOOLEAN DEFAULT TRUE,
            reminder_threshold INTEGER DEFAULT 5,
            last_reminder_sent TEXT DEFAULT NULL,
            notify_mode TEXT DEFAULT 'all',
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')

    # Add reminder/notification columns if they don't exist (migration)
    reminder_columns = [
        ('reminder_enabled', 'BOOLEAN DEFAULT TRUE'),
        ('reminder_threshold', 'INTEGER DEFAULT 5'),
        ('last_reminder_sent', 'TEXT DEFAULT NULL'),
        ("notify_mode", "TEXT DEFAULT 'all'")
    ]

    for column_name, column_def in reminder_columns:
        try:
            cursor.execute(f'ALTER TABLE scheduling_config ADD COLUMN {column_name} {column_def}')
            logger.info(f"Added {column_name} column to scheduling_config table")
        except sqlite3.OperationalError:
            # Column already exists, this is fine
            pass
    
    # Create user_channels table
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS user_channels (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            channel_id TEXT NOT NULL,
            channel_name TEXT NOT NULL,
            is_default BOOLEAN DEFAULT FALSE,
            is_active BOOLEAN DEFAULT TRUE,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(user_id, channel_id)
        )
    ''')
    
    # Create post_batches table for multi-channel batch management
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS post_batches (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            batch_name TEXT NOT NULL,
            channel_id TEXT NOT NULL,
            status TEXT DEFAULT 'pending',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(user_id, batch_name)
        )
    ''')
    
    # Add batch_id column to posts table if it doesn't exist (migration)
    try:
        cursor.execute('ALTER TABLE posts ADD COLUMN batch_id INTEGER REFERENCES post_batches(id)')
        logger.info("Added batch_id column to posts table")
    except sqlite3.OperationalError:
        # Column already exists, this is fine
        pass

    # Add sort_key column for queue shuffling (migration)
    try:
        cursor.execute('ALTER TABLE posts ADD COLUMN sort_key INTEGER')
        logger.info("Added sort_key column to posts table")
    except sqlite3.OperationalError:
        pass

    # Add per-channel caption signature (migration)
    try:
        cursor.execute('ALTER TABLE user_channels ADD COLUMN signature TEXT')
        logger.info("Added signature column to user_channels table")
    except sqlite3.OperationalError:
        pass
    
    # Add deleted_from_status column so web-board undo can restore a deleted post (migration)
    try:
        cursor.execute('ALTER TABLE posts ADD COLUMN deleted_from_status TEXT')
        logger.info("Added deleted_from_status column to posts table")
    except sqlite3.OperationalError:
        pass

    # --- Publisher (round 2) migrations -------------------------------------------------
    # posted_*: where a published post landed (the latest run of a recurring post);
    # albums list every message id. recurring_slot_time: the grid slot the next run of
    # a recurring post belongs to (see _migrate_publisher_round2).
    publisher_columns = [
        ('posted_chat_id', 'INTEGER'),
        ('posted_message_id', 'INTEGER'),
        ('posted_message_ids_json', 'TEXT'),
        ('recurring_slot_time', 'TIMESTAMP'),
    ]
    for column_name, column_def in publisher_columns:
        try:
            cursor.execute(f'ALTER TABLE posts ADD COLUMN {column_name} {column_def}')
            logger.info(f"Added {column_name} column to posts table")
        except sqlite3.OperationalError:
            pass
    _migrate_publisher_round2(cursor)

    # Web board sign-in: single-use login tokens and browser sessions (hashes only)
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS web_login_tokens (
            token_hash TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL,
            expires_at TEXT NOT NULL,
            used_at TEXT
        )
    ''')
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS web_sessions (
            session_hash TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL,
            created_at TEXT NOT NULL,
            expires_at TEXT NOT NULL
        )
    ''')

    # Create post_backups table for backup functionality
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS post_backups (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            backup_name TEXT NOT NULL,
            backup_data TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(user_id, backup_name)
        )
    ''')

    # --- Backups migration: a stable key per post, so restoring the same backup
    # twice with "Add" finds the posts it already restored (NULL = "post-<id>").
    try:
        cursor.execute('ALTER TABLE posts ADD COLUMN backup_key TEXT')
        logger.info("Added backup_key column to posts table")
    except sqlite3.OperationalError:
        pass
    cursor.execute('CREATE INDEX IF NOT EXISTS idx_posts_user_backup_key ON posts(user_id, backup_key)')

    _migrate_channel_options(cursor)
    # --- Board round 3: evergreen (reuse old posts when a channel's queue runs low) -------
    # posts.evergreen: the owner marked the post for reuse (its files are kept after
    # publishing). user_channels.evergreen_*: the channel's opt-in, the queue size that
    # triggers a refill, and the fewest days between two publications of one post.
    evergreen_columns = [
        ('posts', 'evergreen', 'INTEGER DEFAULT 0'),
        ('user_channels', 'evergreen_enabled', 'INTEGER DEFAULT 0'),
        ('user_channels', 'evergreen_threshold', 'INTEGER DEFAULT 3'),
        ('user_channels', 'evergreen_min_days', 'INTEGER DEFAULT 30'),
    ]
    for table, column_name, column_def in evergreen_columns:
        try:
            cursor.execute(f'ALTER TABLE {table} ADD COLUMN {column_name} {column_def}')
            logger.info(f"Added {column_name} column to {table} table")
        except sqlite3.OperationalError:
            pass

    # Indexes for the hot query patterns (scheduler polling, per-user views)
    cursor.execute('CREATE INDEX IF NOT EXISTS idx_posts_status_sched ON posts(status, scheduled_time)')
    cursor.execute('CREATE INDEX IF NOT EXISTS idx_posts_user_status ON posts(user_id, status)')
    cursor.execute('CREATE INDEX IF NOT EXISTS idx_posts_batch ON posts(batch_id)')
    cursor.execute('CREATE INDEX IF NOT EXISTS idx_posts_channel ON posts(channel_id)')

    # Tiny key/value table to track one-time data migrations
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS schema_meta (
            key TEXT PRIMARY KEY,
            value TEXT
        )
    ''')

    # --- Content (round 3) migrations ---------------------------------------------------
    # file_id/file_unique_id: the Telegram file a single post's media came from, so it is
    # sent by id (a file over 20 MB is never downloaded, so it has no local copy; album
    # items keep theirs in media_bundle_json). buttons_json: link buttons under the post,
    # [[{"text": ..., "url": ...}, ...], ...]. Text posts have no file at all, so
    # posts.file_path may be NULL (_migrate_content_nullable_file_path).
    content_columns = [
        ('file_id', 'TEXT'),
        ('file_unique_id', 'TEXT'),
        ('buttons_json', 'TEXT'),
    ]
    for column_name, column_def in content_columns:
        try:
            cursor.execute(f'ALTER TABLE posts ADD COLUMN {column_name} {column_def}')
            logger.info(f"Added {column_name} column to posts table")
        except sqlite3.OperationalError:
            pass
    # A post whose file is replaced (bot edit, web board, ...) no longer has that file's id;
    # a statement that sets a new file_id along with the file keeps it.
    cursor.execute('''
        CREATE TRIGGER IF NOT EXISTS posts_forget_replaced_file_id
        AFTER UPDATE OF file_path ON posts
        WHEN NEW.file_path IS NOT OLD.file_path
             AND NEW.file_id IS OLD.file_id
             AND OLD.file_id IS NOT NULL
        BEGIN
            UPDATE posts SET file_id = NULL, file_unique_id = NULL WHERE id = NEW.id;
        END
    ''')

    _migrate_datetime_formats(cursor)

    _migrate_posting_slots(cursor)

    conn.commit()
    # Last, so the rebuilt table keeps every column, index and trigger made above
    _migrate_content_nullable_file_path(conn)
    conn.close()
    logger.info("Database initialized successfully")


def _posts_file_path_not_null(conn) -> bool:
    for column in conn.execute("PRAGMA table_info(posts)").fetchall():
        if column[1] == 'file_path':
            return bool(column[3])
    return False


def _migrate_content_nullable_file_path(conn):
    """Drop NOT NULL from posts.file_path (text posts have no file).

    SQLite can't alter a column's constraint, so the table is rebuilt the way the
    SQLite docs describe ("Making Other Kinds Of Table Schema Changes"): its own
    CREATE statement minus the NOT NULL makes a new table with every column in the
    same order, the rows are copied with their ids, the old table is dropped and the
    new one renamed, and the indexes, triggers and views that belong to it are made
    again from their stored SQL. The AUTOINCREMENT counter is kept, so an id is never
    reused (backups key restored posts by id). One transaction: an error leaves the
    old table as it was. Runs once: a nullable file_path is left alone.
    """
    if not _posts_file_path_not_null(conn):
        return
    old_isolation = conn.isolation_level
    conn.isolation_level = None  # explicit BEGIN/COMMIT below
    foreign_keys = conn.execute('PRAGMA foreign_keys').fetchone()[0]
    conn.execute('PRAGMA foreign_keys=OFF')  # can't change inside a transaction
    try:
        conn.execute('BEGIN IMMEDIATE')
        try:
            if not _posts_file_path_not_null(conn):  # another process did it meanwhile
                conn.execute('ROLLBACK')
                return
            table_sql = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'posts'").fetchone()[0]
            new_sql, changed = re.subn(r'(\bfile_path\s+TEXT)\s+NOT\s+NULL', r'\1', table_sql,
                                       count=1, flags=re.IGNORECASE)
            new_sql, named = re.subn(r'^\s*CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?["`\[]?posts["`\]]?',
                                     'CREATE TABLE posts_content_rebuild', new_sql, count=1,
                                     flags=re.IGNORECASE)
            if not (changed and named):
                raise RuntimeError(f"unexpected posts table definition: {table_sql!r}")
            columns = [row[1] for row in conn.execute("PRAGMA table_info(posts)").fetchall()]
            # Everything stored SQL that goes with the table: its indexes and triggers
            # (dropped with it) and any view or other table's trigger that names it
            # (dropped here, so the rename doesn't trip over a reference to a missing table)
            dependents = [
                (kind, name, sql, table)
                for kind, name, table, sql in conn.execute(
                    "SELECT type, name, tbl_name, sql FROM sqlite_master "
                    "WHERE type IN ('index', 'trigger', 'view') AND sql IS NOT NULL").fetchall()
                if table == 'posts' or (kind != 'index' and re.search(r'\bposts\b', sql, re.IGNORECASE))
            ]
            sequence = conn.execute("SELECT seq FROM sqlite_sequence WHERE name = 'posts'").fetchone()

            for kind, name, _sql, table in dependents:
                if table != 'posts':
                    conn.execute(f'DROP {kind.upper()} "{name}"')
            conn.execute(new_sql)
            column_list = ', '.join(f'"{name}"' for name in columns)
            conn.execute(f'INSERT INTO posts_content_rebuild ({column_list}) SELECT {column_list} FROM posts')
            conn.execute('DROP TABLE posts')
            conn.execute('ALTER TABLE posts_content_rebuild RENAME TO posts')
            for _kind, _name, sql, _table in dependents:
                conn.execute(sql)
            if sequence is not None:
                updated = conn.execute("UPDATE sqlite_sequence SET seq = MAX(seq, ?) WHERE name = 'posts'",
                                       (sequence[0],)).rowcount
                if not updated:
                    conn.execute("INSERT INTO sqlite_sequence (name, seq) VALUES ('posts', ?)", (sequence[0],))
            if _posts_file_path_not_null(conn):
                raise RuntimeError("file_path is still NOT NULL after the rebuild")
            conn.execute('COMMIT')
        except BaseException:
            conn.execute('ROLLBACK')
            raise
        # Rows were copied as they were, so this only reports what was already there
        violations = conn.execute('PRAGMA foreign_key_check(posts)').fetchall()
        if violations:
            logger.warning(f"posts has {len(violations)} row(s) pointing at a missing batch (kept as they were)")
        logger.info("Rebuilt the posts table: file_path may now be empty (text posts)")
    finally:
        conn.execute(f'PRAGMA foreign_keys={"ON" if foreign_keys else "OFF"}')
        conn.isolation_level = old_isolation


def _migrate_publisher_round2(cursor):
    """Keep a recurring series on its grid when one run is moved.

    Retry, Post now, an edit of one run and the startup/monitor rescue all move a
    recurring post's scheduled_time. The first such move records the time it
    replaced in recurring_slot_time, so the next run is computed from the series'
    own slot, not from when this run happened to go out. The publisher sets the
    slot itself whenever it arms the next run, so a statement that sets the slot
    is left alone.
    """
    cursor.execute('''
        CREATE TRIGGER IF NOT EXISTS posts_keep_recurring_slot
        AFTER UPDATE OF scheduled_time ON posts
        WHEN NEW.is_recurring
             AND OLD.scheduled_time IS NOT NULL
             AND NEW.scheduled_time IS NOT OLD.scheduled_time
             AND OLD.recurring_slot_time IS NULL
             AND NEW.recurring_slot_time IS NULL
        BEGIN
            UPDATE posts SET recurring_slot_time = OLD.scheduled_time WHERE id = NEW.id;
        END
    ''')


def _migrate_channel_options(cursor):
    """Channel options (round 3): publishing options per channel, overrides per post, auto-delete.

    user_channels.opt_*: the channel's defaults (silent, protected content, spoiler
    blur, caption above media, pin mode, auto-delete delay in minutes).
    posts.opt_*: per-post overrides, NULL = the channel's default.
    scheduled_deletions: published messages waiting to be deleted (one row per
    publish, so every run of a recurring post gets its own); re-armed at startup.
    See bot/channel_options.py.
    """
    channel_columns = [
        ('opt_silent', 'INTEGER DEFAULT 0'),
        ('opt_protect', 'INTEGER DEFAULT 0'),
        ('opt_spoiler', 'INTEGER DEFAULT 0'),
        ('opt_caption_above', 'INTEGER DEFAULT 0'),
        ('opt_pin', 'TEXT'),
        ('opt_delete_after_minutes', 'INTEGER'),
    ]
    for column_name, column_def in channel_columns:
        try:
            cursor.execute(f'ALTER TABLE user_channels ADD COLUMN {column_name} {column_def}')
            logger.info(f"Added {column_name} column to user_channels table")
        except sqlite3.OperationalError:
            pass
    post_columns = [
        ('opt_spoiler', 'INTEGER'),
        ('opt_pin', 'TEXT'),
        ('opt_delete_after_minutes', 'INTEGER'),
    ]
    for column_name, column_def in post_columns:
        try:
            cursor.execute(f'ALTER TABLE posts ADD COLUMN {column_name} {column_def}')
            logger.info(f"Added {column_name} column to posts table")
        except sqlite3.OperationalError:
            pass
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS scheduled_deletions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            post_id INTEGER,
            user_id INTEGER NOT NULL,
            chat_id INTEGER NOT NULL,
            message_ids_json TEXT NOT NULL,
            due_at TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            attempts INTEGER NOT NULL DEFAULT 0,
            error TEXT,
            created_at TEXT
        )
    ''')
    cursor.execute('CREATE INDEX IF NOT EXISTS idx_scheduled_deletions_status ON scheduled_deletions(status, due_at)')


def _migrate_posting_slots(cursor):
    """Posting slots (round 3): minute windows, random spread, per-channel schedules.

    scheduling_config keeps its hour columns; the *_min columns, when set, hold
    the user's window and interval in minutes (NULL: use the hour columns, as
    every existing row does). channel_schedules holds a channel's own rules;
    a NULL column means "use the user's default".
    """
    slot_columns = [
        ('window_start_min', 'INTEGER'),
        ('window_end_min', 'INTEGER'),
        ('interval_min', 'INTEGER'),
        ('jitter_min', 'INTEGER DEFAULT 0'),
    ]
    for column_name, column_def in slot_columns:
        try:
            cursor.execute(f'ALTER TABLE scheduling_config ADD COLUMN {column_name} {column_def}')
            logger.info(f"Added {column_name} column to scheduling_config table")
        except sqlite3.OperationalError:
            pass
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS channel_schedules (
            user_id INTEGER NOT NULL,
            channel_id TEXT NOT NULL,
            window_start_min INTEGER,
            window_end_min INTEGER,
            interval_min INTEGER,
            jitter_min INTEGER,
            weekdays TEXT,
            blackouts_json TEXT,
            updated_at TEXT,
            PRIMARY KEY (user_id, channel_id)
        )
    ''')


def _migrate_datetime_formats(cursor):
    """One-time rewrite of legacy timestamp formats to canonical Kyiv ISO.

    Historical rows hold a mix of: naive space-separated strings from the old
    sqlite datetime adapter (Kyiv wall time), naive UTC from CURRENT_TIMESTAMP
    (posted_at/created_at), and aware ISO strings. Mixed formats break the
    lexicographic comparisons used in scheduled_time queries.
    """
    cursor.execute("SELECT value FROM schema_meta WHERE key = 'dt_normalized_v1'")
    if cursor.fetchone():
        return

    # (table, column, assumed zone for naive legacy values)
    targets = [
        ('posts', 'scheduled_time', 'kyiv'),
        ('posts', 'recurring_end_date', 'kyiv'),
        ('posts', 'cleanup_date', 'kyiv'),
        ('posts', 'last_retry_at', 'kyiv'),
        ('posts', 'posted_at', 'utc'),
        ('posts', 'created_at', 'utc'),
        ('scheduling_config', 'last_reminder_sent', 'kyiv'),
    ]
    rewritten = 0
    for table, column, naive_tz in targets:
        key = 'user_id' if table == 'scheduling_config' else 'id'
        cursor.execute(f"SELECT {key}, {column} FROM {table} WHERE {column} IS NOT NULL")
        for row_id, raw in cursor.fetchall():
            parsed = parse_dt(raw, naive_tz=naive_tz)
            if parsed is None:
                logger.warning(f"dt migration: could not parse {table}.{column}={raw!r} (row {row_id})")
                continue
            canonical = parsed.isoformat()
            if canonical != raw:
                cursor.execute(f"UPDATE {table} SET {column} = ? WHERE {key} = ?", (canonical, row_id))
                rewritten += 1

    cursor.execute("INSERT INTO schema_meta (key, value) VALUES ('dt_normalized_v1', 'done')")
    logger.info(f"Normalized {rewritten} legacy timestamp values to Kyiv ISO format")

class Database:
    # A job may still claim a post whose stored time is this close (or past) even when
    # it was armed for another time: the post is due anyway.
    CLAIM_DUE_TOLERANCE = timedelta(seconds=5)

    @staticmethod
    def get_connection():
        """Get database connection (WAL, busy timeout, enforced foreign keys)"""
        conn = sqlite3.connect(DATABASE_PATH, timeout=15.0)
        conn.execute('PRAGMA journal_mode=WAL')
        conn.execute('PRAGMA busy_timeout=15000')
        conn.execute('PRAGMA foreign_keys=ON')
        return conn
    
    @staticmethod
    def add_post(user_id: int, file_path: Optional[str], media_type: str = 'photo', description: Optional[str] = None,
                 scheduled_time: Optional[datetime] = None, mode: int = 1, channel_id: Optional[str] = None,
                 is_recurring: bool = False, recurring_interval_hours: Optional[int] = None,
                 recurring_end_date: Optional[datetime] = None, recurring_count: Optional[int] = None,
                 media_bundle_json: Optional[str] = None, caption_entities: Optional[str] = None,
                 file_id: Optional[str] = None, file_unique_id: Optional[str] = None,
                 buttons_json: Optional[str] = None) -> int:
        """Add a new post to the database.

        file_path is None for a text post (media_type 'text', the text in description)
        and for a file kept only as a Telegram file_id (too big for the bot to download).
        """
        
        # SECURITY CHECK: Verify user owns the channel before creating the post
        if channel_id and not Database.user_has_channel(user_id, channel_id):
            error_msg = f"Security violation: User {user_id} attempted to create post for channel {channel_id} they don't own"
            logger.error(f"SECURITY ALERT: {error_msg}")
            raise ValueError("Channel access denied - you don't have permission to post to this channel")
        
        conn = Database.get_connection()
        cursor = conn.cursor()
        
        cursor.execute('''
            INSERT INTO posts (user_id, file_path, media_type, description, scheduled_time, mode, channel_id,
                             is_recurring, recurring_interval_hours, recurring_end_date, recurring_count, 
                             media_bundle_json, caption_entities, file_id, file_unique_id, buttons_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ''', (user_id, file_path, media_type, description, serialize_dt(scheduled_time), mode, channel_id,
              is_recurring, recurring_interval_hours, serialize_dt(recurring_end_date), recurring_count,
              media_bundle_json, caption_entities, file_id, file_unique_id, buttons_json))
        
        post_id = cursor.lastrowid
        conn.commit()
        conn.close()
        
        logger.info(f"Added post {post_id} for user {user_id} (recurring: {is_recurring})")
        return post_id
    
    @staticmethod
    def _parse_datetime(value: Optional[str]) -> Optional[datetime]:
        """Parse datetime values stored as ISO strings into timezone-aware datetimes."""
        if not value:
            return None

        if isinstance(value, datetime):
            # Ensure timezone-awareness
            if value.tzinfo is None:
                return get_kyiv_timezone().localize(value)
            return value

        try:
            parsed = datetime.fromisoformat(value)
            if parsed.tzinfo is None:
                parsed = get_kyiv_timezone().localize(parsed)
            return parsed
        except (ValueError, TypeError):
            logger.warning(f"Unable to parse datetime value: {value}")
            return None

    @staticmethod
    def get_post_by_id(post_id: int) -> Optional[Dict]:
        """Get a complete post by ID"""
        conn = Database.get_connection()
        cursor = conn.cursor()

        cursor.execute('''
            SELECT id, user_id, file_path, media_type, description, scheduled_time, mode,
                   channel_id, is_recurring, recurring_interval_hours, recurring_end_date,
                   recurring_count, media_bundle_json, status, created_at, posted_at,
                   batch_id, retry_count, last_retry_at, failure_reason, cleanup_date, caption_entities,
                   file_id, file_unique_id, buttons_json
            FROM posts
            WHERE id = ?
        ''', (post_id,))

        row = cursor.fetchone()
        conn.close()

        if not row:
            return None

        return {
            'id': row[0],
            'user_id': row[1],
            'file_path': row[2],
            'media_type': row[3],
            'description': row[4],
            'scheduled_time': Database._parse_datetime(row[5]),
            'mode': row[6],
            'channel_id': row[7],
            'is_recurring': bool(row[8]) if row[8] is not None else False,
            'recurring_interval_hours': row[9],
            'recurring_end_date': Database._parse_datetime(row[10]),
            'recurring_count': row[11],
            'media_bundle_json': row[12],
            'status': row[13],
            'created_at': Database._parse_datetime(row[14]),
            'posted_at': Database._parse_datetime(row[15]),
            'batch_id': row[16],
            'retry_count': row[17],
            'last_retry_at': Database._parse_datetime(row[18]),
            'failure_reason': row[19],
            'cleanup_date': Database._parse_datetime(row[20]),
            'caption_entities': row[21],
            'file_id': row[22],
            'file_unique_id': row[23],
            'buttons_json': row[24],
        }

    @staticmethod
    def get_pending_posts(user_id: Optional[int] = None, channel_id: Optional[str] = None, unscheduled_only: bool = False) -> List[Dict]:
        """Get all pending posts, optionally filtered by user, channel, or unscheduled status"""
        conn = Database.get_connection()
        cursor = conn.cursor()
        
        # Build query conditions
        conditions = ["status = 'pending'"]
        params = []
        
        if user_id:
            conditions.append("user_id = ?")
            params.append(user_id)
        
        if channel_id:
            conditions.append("channel_id = ?")
            params.append(channel_id)
        
        if unscheduled_only:
            conditions.append("scheduled_time IS NULL")
        
        where_clause = " AND ".join(conditions)
        
        cursor.execute(f'''
            SELECT id, user_id, file_path, media_type, description, scheduled_time, mode, channel_id,
                   is_recurring, recurring_interval_hours, recurring_end_date, recurring_count, recurring_posted_count, media_bundle_json,
                   file_id, buttons_json
            FROM posts
            WHERE {where_clause}
            ORDER BY scheduled_time ASC, COALESCE(sort_key, id) ASC
        ''', params)
        
        posts = []
        for row in cursor.fetchall():
            posts.append({
                'id': row[0],
                'user_id': row[1],
                'file_path': row[2],
                'media_type': row[3] or 'photo',
                'description': row[4],
                'scheduled_time': datetime.fromisoformat(row[5]) if row[5] else None,
                'mode': row[6],
                'channel_id': row[7],
                'is_recurring': bool(row[8]) if row[8] is not None else False,
                'recurring_interval_hours': row[9],
                'recurring_end_date': datetime.fromisoformat(row[10]) if row[10] else None,
                'recurring_count': row[11],
                'recurring_posted_count': row[12] or 0,
                'media_bundle_json': row[13],
                'file_id': row[14],
                'buttons_json': row[15],
            })
        
        conn.close()
        return posts
    
    @staticmethod
    def claim_post_for_sending(post_id: int, scheduled_for: Optional[datetime] = None) -> bool:
        """Atomically move a post from 'pending' to 'sending'.

        Returns False if the post was already claimed/processed - this is what
        prevents the monitor job and a slow in-flight upload from publishing
        the same post twice.

        scheduled_for is the time the firing job was armed for. A post the board
        or a Telegram edit has moved since (to another time, or unscheduled) is
        not claimed: its new job sends it. A post whose stored time is due anyway
        (within CLAIM_DUE_TOLERANCE of now) is still claimed.
        """
        conn = Database.get_connection()
        cursor = conn.cursor()

        condition = "id = ? AND status = 'pending'"
        params = [post_id]
        if scheduled_for is not None:
            cursor.execute("SELECT status, scheduled_time FROM posts WHERE id = ?", (post_id,))
            row = cursor.fetchone()
            stored = parse_dt(row[1]) if row and row[1] else None
            if row is None or row[0] != 'pending' or stored is None:
                conn.close()
                return False
            due_by = datetime.now(get_kyiv_timezone()) + Database.CLAIM_DUE_TOLERANCE
            if stored != parse_dt(scheduled_for) and stored > due_by:
                conn.close()
                logger.info(f"Post {post_id} was moved to {stored} after its job for {scheduled_for} was armed")
                return False
            # Claim only the row as read: a change committed in between wins
            condition += " AND scheduled_time = ?"
            params.append(row[1])

        cursor.execute(f'''
            UPDATE posts
            SET status = 'sending', last_retry_at = ?
            WHERE {condition}
        ''', (kyiv_now_iso(), *params))

        conn.commit()
        claimed = cursor.rowcount > 0
        conn.close()
        return claimed

    # --- Publisher (round 2): writes on a post claimed for sending ------------------------
    # Every outcome write below applies only while the post is still 'sending', so a post
    # the user deleted (or the bot removed) during its send keeps what the user did.

    @staticmethod
    def _update_if_sending(post_id: int, assignments: str, params: tuple) -> bool:
        conn = Database.get_connection()
        try:
            cursor = conn.execute(
                f"UPDATE posts SET {assignments} WHERE id = ? AND status = 'sending'",
                (*params, post_id)
            )
            conn.commit()
            return cursor.rowcount > 0
        finally:
            conn.close()

    @staticmethod
    def mark_sending_post_posted(post_id: int) -> bool:
        """'sending' -> 'posted'. False if the post was deleted or changed during the send."""
        return Database._update_if_sending(post_id, "status = 'posted', posted_at = ?", (kyiv_now_iso(),))

    @staticmethod
    def fail_sending_post(post_id: int, failure_reason: str) -> bool:
        """'sending' -> 'failed' with a reason. False if the post is no longer being sent."""
        changed = Database._update_if_sending(post_id, "status = 'failed', failure_reason = ?", (failure_reason,))
        if changed:
            logger.warning(f"Marked post {post_id} as failed: {failure_reason}")
        return changed

    @staticmethod
    def release_sending_post(post_id: int) -> bool:
        """'sending' -> 'pending' for a send that certainly never reached Telegram."""
        return Database._update_if_sending(post_id, "status = 'pending'", ())

    @staticmethod
    def touch_sending_post(post_id: int) -> bool:
        """Mark the moment a send attempt starts (a long pacing wait is not a stuck send)."""
        return Database._update_if_sending(post_id, "last_retry_at = ?", (kyiv_now_iso(),))

    @staticmethod
    def schedule_next_recurring_run(post_id: int, next_time: datetime) -> bool:
        """Set a recurring post's next run after a successful send and return it to 'pending'.

        The next run is also its grid slot, and the monitor's rescue counter starts
        again. False (nothing changed) if the post was deleted during the send.
        """
        when = serialize_dt(next_time)
        return Database._update_if_sending(
            post_id,
            "scheduled_time = ?, recurring_slot_time = ?, status = 'pending', retry_count = 0",
            (when, when)
        )

    @staticmethod
    def save_published_message(post_id: int, chat_id, message_ids: List[int]):
        """Record where a send landed: the chat id and the message id(s) (albums: all of them).

        Written whatever the post's status, so a post deleted while it was being sent
        still says which message is in the channel.
        """
        if chat_id is None or not message_ids:
            return
        conn = Database.get_connection()
        try:
            conn.execute(
                "UPDATE posts SET posted_chat_id = ?, posted_message_id = ?, posted_message_ids_json = ? WHERE id = ?",
                (int(chat_id), int(message_ids[0]), json.dumps([int(m) for m in message_ids]), post_id)
            )
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def get_published_message(post_id: int) -> Optional[Dict]:
        """Where a published post is: {'chat_id', 'message_id', 'message_ids'}, or None.

        message_id is the first (for an album) message; message_ids lists all of them.
        For a recurring post it is the latest run.
        """
        conn = Database.get_connection()
        try:
            found = conn.execute(
                "SELECT posted_chat_id, posted_message_id, posted_message_ids_json FROM posts WHERE id = ?",
                (post_id,)
            ).fetchone()
        finally:
            conn.close()
        if not found or found[0] is None or found[1] is None:
            return None
        chat_id, message_id, ids_json = found
        try:
            message_ids = [int(m) for m in json.loads(ids_json)] if ids_json else [message_id]
        except (ValueError, TypeError):
            message_ids = [message_id]
        return {'chat_id': chat_id, 'message_id': message_id, 'message_ids': message_ids}

    @staticmethod
    def get_channels_with_pending_posts() -> List[Dict]:
        """Every (owner, channel) that has pending posts, scheduled or queued.

        Returns dicts with user_id, channel_id, channel_name (the owner's name for the
        channel, or the id when none is stored), post_count and next_time (the earliest
        scheduled time, None when all are queued).
        """
        conn = Database.get_connection()
        try:
            rows = conn.execute('''
                SELECT p.user_id, p.channel_id, MAX(uc.channel_name), COUNT(*), MIN(p.scheduled_time)
                FROM posts p
                LEFT JOIN user_channels uc
                       ON uc.user_id = p.user_id AND uc.channel_id = p.channel_id
                WHERE p.status = 'pending' AND p.channel_id IS NOT NULL AND p.channel_id != ''
                GROUP BY p.user_id, p.channel_id
                ORDER BY p.user_id, p.channel_id
            ''').fetchall()
        finally:
            conn.close()
        return [{
            'user_id': user_id,
            'channel_id': channel_id,
            'channel_name': name or str(channel_id),
            'post_count': count,
            'next_time': Database._parse_datetime(next_time),
        } for user_id, channel_id, name, count, next_time in rows]

    @staticmethod
    def fail_stale_sending_posts(reason: str, max_age_minutes: int = 30) -> List[Tuple[int, int]]:
        """Mark posts stuck in 'sending' as failed; returns their (post_id, user_id).

        A post stays in 'sending' when the process died during the upload, or
        when the result of a send could not be saved. Either way it may already
        be in the channel, so it is never sent again on its own: the user checks
        the channel and presses Retry.
        """
        conn = Database.get_connection()
        cursor = conn.cursor()

        cutoff = (datetime.now(get_kyiv_timezone()) - timedelta(minutes=max_age_minutes)).isoformat()
        # last_retry_at doubles as the claim timestamp; fall back to scheduled_time
        condition = "status = 'sending' AND COALESCE(last_retry_at, scheduled_time) < ?"
        # One write transaction, so the posts reported are exactly the posts changed
        cursor.execute('BEGIN IMMEDIATE')
        cursor.execute(f'SELECT id, user_id FROM posts WHERE {condition}', (cutoff,))
        stuck = [(row[0], row[1]) for row in cursor.fetchall()]
        if stuck:
            placeholders = ','.join('?' * len(stuck))
            cursor.execute(f'''
                UPDATE posts SET status = 'failed', failure_reason = ?
                WHERE {condition} AND id IN ({placeholders})
            ''', (reason, cutoff, *[post_id for post_id, _ in stuck]))
        conn.commit()
        conn.close()

        if stuck:
            logger.warning(f"Marked {len(stuck)} posts stuck in 'sending' as failed: {[p for p, _ in stuck]}")
        return stuck

    @staticmethod
    def set_scheduled_times(post_times: List[Tuple[int, datetime]]) -> List[int]:
        """Give each listed post its time while it is still pending; returns the ids changed.

        One short write transaction for the whole list (the scheduler awaits
        nothing inside it), so other writers wait milliseconds, not seconds.
        """
        if not post_times:
            return []
        conn = Database.get_connection()
        try:
            cursor = conn.cursor()
            cursor.execute('BEGIN IMMEDIATE')
            changed = []
            for post_id, scheduled_time in post_times:
                cursor.execute(
                    "UPDATE posts SET scheduled_time = ? WHERE id = ? AND status = 'pending'",
                    (serialize_dt(scheduled_time), post_id)
                )
                if cursor.rowcount > 0:
                    changed.append(post_id)
            conn.commit()
            return changed
        finally:
            conn.close()

    @staticmethod
    def reschedule_recurring_post(post_id: int, next_time: datetime):
        """Set the next occurrence for a recurring post and return it to 'pending'."""
        conn = Database.get_connection()
        cursor = conn.cursor()

        cursor.execute('''
            UPDATE posts
            SET scheduled_time = ?, status = 'pending'
            WHERE id = ?
        ''', (serialize_dt(next_time), post_id))

        conn.commit()
        conn.close()
        logger.info(f"Rescheduled recurring post {post_id} for {next_time}")

    @staticmethod
    def _media_path_on_disk(file_path) -> Optional[str]:
        """Where a stored media path is on disk: legacy rows are relative to DATA_DIR, as the scheduler reads them."""
        from config import DATA_DIR
        if not isinstance(file_path, str) or not file_path:
            return None
        return file_path if os.path.isabs(file_path) else os.path.join(DATA_DIR, file_path)

    @staticmethod
    def _media_path_key(file_path) -> Optional[str]:
        """A stored media path as one comparable real path, so two spellings of a file match."""
        path = Database._media_path_on_disk(file_path)
        try:
            return os.path.realpath(path) if path is not None else None
        except (OSError, ValueError):  # NUL byte or an unreadable component
            return None

    @staticmethod
    def _post_media_paths(file_path, bundle_json) -> List[str]:
        """Every media path one post row references: its file_path and each album item's."""
        paths = [file_path] if isinstance(file_path, str) and file_path else []
        if bundle_json:
            try:
                items = json.loads(bundle_json)
            except (ValueError, TypeError):
                items = []
            for item in items if isinstance(items, list) else []:
                path = item.get('file_path') if isinstance(item, dict) else None
                if isinstance(path, str) and path:
                    paths.append(path)
        return paths

    @staticmethod
    def media_paths_in_use(conn=None, exclude_post_id: Optional[int] = None) -> set:
        """Real paths of every media file a post row references (deleted rows included).

        Rows can share a file (a backup restored without replace_existing copies
        pending posts with the same file_path), so a file may only be removed when
        its path is not in this set. A board-deleted post still counts: it can be
        restored until it is purged. Pass `conn` to read inside that transaction.
        """
        own_conn = conn is None
        if own_conn:
            conn = Database.get_connection()
        try:
            rows = conn.execute(
                "SELECT id, file_path, media_bundle_json FROM posts"
            ).fetchall()
        finally:
            if own_conn:
                conn.close()
        in_use = set()
        for post_id, file_path, bundle_json in rows:
            if post_id == exclude_post_id:
                continue
            for path in Database._post_media_paths(file_path, bundle_json):
                key = Database._media_path_key(path)
                if key is not None:
                    in_use.add(key)
        return in_use

    @staticmethod
    def media_file_in_use(file_path: str, exclude_post_id: Optional[int] = None) -> bool:
        """True when any post row (but `exclude_post_id`) still references this media file."""
        key = Database._media_path_key(file_path)
        return key is not None and key in Database.media_paths_in_use(exclude_post_id=exclude_post_id)

    @staticmethod
    def _delete_unused_media(rows, in_use: set) -> int:
        """Remove the media files of deleted post rows, except those in `in_use`.

        rows are (file_path, media_bundle_json) of rows that are gone; in_use is
        media_paths_in_use() read after they were deleted, so a file another row
        still references (shared after a backup restore) is kept. Returns how
        many files were removed.
        """
        from .utils import delete_media_file
        to_delete = {}  # real path -> path on disk, so a shared file is tried once
        for file_path, bundle_json in rows:
            for path in Database._post_media_paths(file_path, bundle_json):
                key = Database._media_path_key(path)
                if key is not None and key not in in_use:
                    to_delete.setdefault(key, Database._media_path_on_disk(path))
        return sum(1 for path in to_delete.values() if delete_media_file(path))

    @staticmethod
    def purge_deleted_posts() -> int:
        """Hard-delete soft-deleted posts and the media files no other post uses."""
        from .utils import delete_media_file
        conn = Database.get_connection()
        cursor = conn.cursor()

        cursor.execute("SELECT id, file_path, media_bundle_json FROM posts WHERE status = 'deleted'")
        rows = cursor.fetchall()
        if not rows:
            conn.close()
            return 0

        cursor.execute("DELETE FROM posts WHERE status = 'deleted'")
        # Read in the same transaction: every row left is one that still needs its files.
        in_use = Database.media_paths_in_use(conn)
        conn.commit()
        conn.close()

        file_paths = {}  # real path -> path to delete, so a shared file is tried once
        kept = 0
        for _post_id, file_path, bundle_json in rows:
            for path in Database._post_media_paths(file_path, bundle_json):
                key = Database._media_path_key(path)
                if key is None or key in file_paths:
                    continue
                if key in in_use:
                    kept += 1
                    continue
                file_paths[key] = Database._media_path_on_disk(path)

        # Delete files only after the rows are gone so a failure never leaves
        # rows pointing at missing files
        for path in file_paths.values():
            delete_media_file(path)

        logger.info(
            f"Purged {len(rows)} soft-deleted posts and {len(file_paths)} media files"
            f" ({kept} kept: still used by other posts)"
        )
        return len(rows)

    @staticmethod
    def mark_post_as_posted(post_id: int):
        """Mark a post as successfully posted"""
        conn = Database.get_connection()
        cursor = conn.cursor()
        
        cursor.execute('''
            UPDATE posts
            SET status = 'posted', posted_at = ?
            WHERE id = ?
        ''', (kyiv_now_iso(), post_id))
        
        conn.commit()
        conn.close()
        
        logger.info(f"Marked post {post_id} as posted")
    
    @staticmethod
    def mark_post_as_failed(post_id: int, failure_reason: Optional[str] = None):
        """Mark a post as failed"""
        conn = Database.get_connection()
        cursor = conn.cursor()
        
        cursor.execute('''
            UPDATE posts 
            SET status = 'failed', failure_reason = ?
            WHERE id = ?
        ''', (failure_reason, post_id))
        
        conn.commit()
        conn.close()
        
        logger.warning(f"Marked post {post_id} as failed: {failure_reason}")
    
    @staticmethod
    def set_post_cleanup_date(post_id: int, cleanup_date: datetime):
        """Set the cleanup date for a posted file"""
        conn = Database.get_connection()
        cursor = conn.cursor()
        
        cursor.execute('''
            UPDATE posts
            SET cleanup_date = ?
            WHERE id = ?
        ''', (serialize_dt(cleanup_date), post_id))
        
        conn.commit()
        conn.close()
        
        logger.info(f"Set cleanup date for post {post_id} to {cleanup_date}")
    
    @staticmethod
    def get_failed_posts(user_id: int, channel_id: Optional[str] = None) -> List[Dict]:
        """Get all failed posts for a user, optionally filtered by channel"""
        conn = Database.get_connection()
        cursor = conn.cursor()
        
        conditions = ["user_id = ?", "status = 'failed'"]
        params = [user_id]
        
        if channel_id:
            conditions.append("channel_id = ?")
            params.append(channel_id)
        
        where_clause = " AND ".join(conditions)
        
        cursor.execute(f'''
            SELECT id, file_path, media_type, description, scheduled_time, mode, 
                   channel_id, created_at, posted_at
            FROM posts 
            WHERE {where_clause}
            ORDER BY created_at DESC
        ''', params)
        
        posts = []
        for row in cursor.fetchall():
            post_id, file_path, media_type, description, scheduled_time, mode, channel_id, created_at, posted_at = row
            posts.append({
                'id': post_id,
                'file_path': file_path,
                'media_type': media_type or 'photo',
                'description': description,
                'scheduled_time': scheduled_time,
                'mode': mode,
                'channel_id': channel_id,
                'created_at': created_at,
                'posted_at': posted_at
            })
        
        conn.close()
        return posts
    
    @staticmethod
    def increment_retry_count(post_id: int) -> int:
        """Increment the monitor's retry count for a post and return the new count.

        Only a post that is still pending and still overdue is counted. A post
        deleted, unscheduled, moved to a new time or claimed for sending since the
        monitor read it (the web board writes from other threads) is left
        untouched and 0 is returned.
        """
        conn = Database.get_connection()
        cursor = conn.cursor()

        now = kyiv_now_iso()
        cursor.execute(f'''
            UPDATE posts
            SET retry_count = retry_count + 1,
                last_retry_at = ?
            WHERE id = ? AND {_STILL_OVERDUE}
        ''', (now, post_id, now))
        changed = cursor.rowcount > 0

        # Get the new retry count
        cursor.execute('SELECT retry_count FROM posts WHERE id = ?', (post_id,))
        result = cursor.fetchone()
        retry_count = result[0] if changed and result else 0

        conn.commit()
        conn.close()

        if changed:
            logger.info(f"Incremented retry count for post {post_id} to {retry_count}")
        else:
            logger.info(f"Post {post_id} is no longer pending and overdue - retry count left as is")
        return retry_count

    @staticmethod
    def reschedule_overdue_post(post_id: int, scheduled_time: datetime) -> bool:
        """Set a new time for an overdue post while it is still pending and overdue.

        The monitor's reschedule write: unlike update_post_schedule it never undoes
        a delete, an unschedule, a new time or a send claim that committed after
        the monitor read the post. Returns whether the row changed.
        """
        conn = Database.get_connection()
        cursor = conn.cursor()

        cursor.execute(f'''
            UPDATE posts
            SET scheduled_time = ?
            WHERE id = ? AND {_STILL_OVERDUE}
        ''', (serialize_dt(scheduled_time), post_id, kyiv_now_iso()))

        conn.commit()
        changed = cursor.rowcount > 0
        conn.close()

        if changed:
            logger.info(f"Updated scheduled time for post {post_id} to {scheduled_time}")
        return changed

    @staticmethod
    def fail_overdue_post(post_id: int, failure_reason: str) -> bool:
        """Mark an overdue post failed while it is still pending and overdue.

        The monitor's give-up write, conditional for the same reason as
        reschedule_overdue_post. Returns whether the row changed.
        """
        conn = Database.get_connection()
        cursor = conn.cursor()

        cursor.execute(f'''
            UPDATE posts
            SET status = 'failed', failure_reason = ?
            WHERE id = ? AND {_STILL_OVERDUE}
        ''', (failure_reason, post_id, kyiv_now_iso()))

        conn.commit()
        changed = cursor.rowcount > 0
        conn.close()

        if changed:
            logger.warning(f"Marked post {post_id} as failed: {failure_reason}")
        return changed

    @staticmethod
    def get_overdue_posts(user_id: int, channel_id: Optional[str] = None) -> List[Dict]:
        """Get all overdue posts for a user (scheduled time is in the past but status is still pending)"""
        from .utils import get_kyiv_timezone
        conn = Database.get_connection()
        cursor = conn.cursor()
        
        # Get current time in Kyiv timezone (timezone-aware)
        kyiv_tz = get_kyiv_timezone()
        current_time = datetime.now(kyiv_tz)
        
        conditions = [
            "user_id = ?", 
            "status = 'pending'", 
            "scheduled_time IS NOT NULL",
            "scheduled_time < ?"
        ]
        params = [user_id, current_time.isoformat()]
        
        if channel_id:
            conditions.append("channel_id = ?")
            params.append(channel_id)
        
        where_clause = " AND ".join(conditions)
        
        cursor.execute(f'''
            SELECT id, user_id, file_path, media_type, description, scheduled_time, mode, 
                   channel_id, created_at, is_recurring
            FROM posts 
            WHERE {where_clause}
            ORDER BY scheduled_time ASC
        ''', params)
        
        posts = []
        for row in cursor.fetchall():
            post_id, user_id, file_path, media_type, description, scheduled_time, mode, channel_id, created_at, is_recurring = row
            posts.append({
                'id': post_id,
                'user_id': user_id,
                'file_path': file_path,
                'media_type': media_type or 'photo',
                'description': description,
                'scheduled_time': datetime.fromisoformat(scheduled_time) if scheduled_time else None,
                'mode': mode,
                'channel_id': channel_id,
                'created_at': created_at,
                'is_recurring': bool(is_recurring) if is_recurring is not None else False
            })
        
        conn.close()
        return posts
    
    @staticmethod
    def retry_failed_post(post_id: int, user_id: int) -> bool:
        """Reset a failed post back to pending status for retry.

        Requires user_id because post_id can come from forgeable callback data.
        Single conditional UPDATE avoids the check-then-write race.
        """
        conn = Database.get_connection()
        cursor = conn.cursor()

        cursor.execute('''
            UPDATE posts
            SET status = 'pending', posted_at = NULL, retry_count = 0
            WHERE id = ? AND user_id = ? AND status = 'failed'
        ''', (post_id, user_id))

        conn.commit()
        success = cursor.rowcount > 0
        conn.close()

        if success:
            logger.info(f"Reset failed post {post_id} back to pending for retry")
        return success
    
    @staticmethod
    def update_user_session(user_id: int, mode: str, session_data: Optional[Dict] = None):
        """Update user session state"""
        conn = Database.get_connection()
        cursor = conn.cursor()
        
        session_json = json.dumps(session_data) if session_data else None
        
        cursor.execute('''
            INSERT OR REPLACE INTO user_sessions (user_id, current_mode, session_data, updated_at)
            VALUES (?, ?, ?, CURRENT_TIMESTAMP)
        ''', (user_id, mode, session_json))
        
        conn.commit()
        conn.close()
    
    @staticmethod
    def get_user_session(user_id: int) -> Tuple[str, Dict]:
        """Get user session state"""
        conn = Database.get_connection()
        cursor = conn.cursor()
        
        cursor.execute('''
            SELECT current_mode, session_data
            FROM user_sessions
            WHERE user_id = ?
        ''', (user_id,))
        
        row = cursor.fetchone()
        conn.close()
        
        if row:
            mode = row[0]
            session_data = json.loads(row[1]) if row[1] else {}
            return mode, session_data
        
        return BotStates.IDLE, {}
    
    @staticmethod
    def _clear_pending_posts(user_id: int, scheduled: bool, mode: Optional[int] = None,
                             channel_id: Optional[str] = None) -> int:
        """Delete a user's pending posts (scheduled or unscheduled) and their media.

        Rows are deleted and committed BEFORE files are removed, so a failure
        can never leave rows pointing at missing files. Album bundle files are
        removed as well.
        """
        conn = Database.get_connection()
        cursor = conn.cursor()

        conditions = ["user_id = ?", "status = 'pending'",
                      "scheduled_time IS NOT NULL" if scheduled else "scheduled_time IS NULL"]
        params = [user_id]

        if mode:
            conditions.append("mode = ?")
            params.append(mode)
        if channel_id:
            conditions.append("channel_id = ?")
            params.append(channel_id)

        where_clause = " AND ".join(conditions)

        cursor.execute(f'SELECT id, file_path, media_bundle_json FROM posts WHERE {where_clause}', params)
        rows = cursor.fetchall()
        count = len(rows)

        cursor.execute(f'DELETE FROM posts WHERE {where_clause}', params)
        # Read in the same transaction: files other rows still use are kept
        in_use = Database.media_paths_in_use(conn)
        conn.commit()
        conn.close()

        # Now that the rows are gone, remove the files (including album bundles)
        Database._delete_unused_media([(file_path, bundle_json) for _id, file_path, bundle_json in rows], in_use)

        kind = "scheduled" if scheduled else "unscheduled"
        filter_info = [f"mode {mode}"] if mode else []
        if channel_id:
            filter_info.append(f"channel {channel_id}")
        filter_str = f" ({', '.join(filter_info)})" if filter_info else ""
        logger.info(f"Cleared {count} {kind} pending posts for user {user_id}{filter_str}")
        return count


    @staticmethod
    def clear_user_posts(user_id: int, mode: Optional[int] = None, channel_id: Optional[str] = None):
        """Clear a user's unscheduled pending posts (scheduled posts are preserved)."""
        return Database._clear_pending_posts(user_id, scheduled=False, mode=mode, channel_id=channel_id)
    
    @staticmethod
    def get_unscheduled_posts(user_id: int) -> List[Dict]:
        """Get all unscheduled (queued) posts for a user"""
        return Database.get_pending_posts(user_id=user_id, unscheduled_only=True)
    
    @staticmethod
    def clear_queued_posts(user_id: int, channel_id: Optional[str] = None) -> int:
        """Clear all queued (unscheduled pending) posts for a user; returns count."""
        return Database._clear_pending_posts(user_id, scheduled=False, channel_id=channel_id)

    @staticmethod
    def clear_scheduled_posts(user_id: int, channel_id: Optional[str] = None) -> int:
        """Clear all scheduled pending posts for a user; returns count."""
        return Database._clear_pending_posts(user_id, scheduled=True, channel_id=channel_id)

    @staticmethod
    def delete_scheduled_post(user_id: int, post_id: int) -> bool:
        """Delete a single scheduled post for a user"""
        conn = Database.get_connection()
        cursor = conn.cursor()

        cursor.execute('''
            SELECT file_path, media_bundle_json
            FROM posts
            WHERE id = ? AND user_id = ? AND status = 'pending' AND scheduled_time IS NOT NULL
        ''', (post_id, user_id))

        row = cursor.fetchone()

        if not row:
            conn.close()
            logger.warning(f"Attempted to delete nonexistent scheduled post {post_id} for user {user_id}")
            return False

        file_path, media_bundle_json = row

        # Rows go first, files after: a failure never leaves a row pointing at nothing,
        # and a file another post still uses is kept
        cursor.execute('DELETE FROM posts WHERE id = ? AND user_id = ?', (post_id, user_id))
        in_use = Database.media_paths_in_use(conn)
        conn.commit()
        conn.close()
        Database._delete_unused_media([(file_path, media_bundle_json)], in_use)

        logger.info(f"Deleted scheduled post {post_id} for user {user_id}")
        return True

    @staticmethod
    def update_scheduling_config(user_id: int, start_hour: int, end_hour: int, interval_hours: int):
        """Set the user's default window and interval in whole hours.

        An upsert: the user's reminder and notification settings and random
        spread are kept. Any minute-based window is replaced.
        """
        conn = Database.get_connection()
        try:
            conn.execute('''
                INSERT INTO scheduling_config (user_id, start_hour, end_hour, interval_hours, updated_at)
                VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(user_id) DO UPDATE SET
                    start_hour = excluded.start_hour, end_hour = excluded.end_hour,
                    interval_hours = excluded.interval_hours, updated_at = excluded.updated_at,
                    window_start_min = NULL, window_end_min = NULL, interval_min = NULL
            ''', (user_id, start_hour, end_hour, interval_hours))
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def get_scheduling_config(user_id: int) -> Tuple[int, int, int]:
        """The user's default (start_hour, end_hour, interval_hours).

        Whole hours only - get_slot_rules gives the full rules (minutes, spread,
        a channel's own schedule).
        """
        conn = Database.get_connection()
        cursor = conn.cursor()
        
        cursor.execute('''
            SELECT start_hour, end_hour, interval_hours
            FROM scheduling_config
            WHERE user_id = ?
        ''', (user_id,))
        
        row = cursor.fetchone()
        conn.close()
        
        if row:
            return row[0], row[1], row[2]
        
        # Return defaults
        from config import DEFAULT_START_HOUR, DEFAULT_END_HOUR, DEFAULT_INTERVAL_HOURS
        return DEFAULT_START_HOUR, DEFAULT_END_HOUR, DEFAULT_INTERVAL_HOURS

    # --- Posting slots: the user's default rules and each channel's own ------------------

    @staticmethod
    def set_default_slot_rules(user_id: int, start: int, end: int, interval: int,
                               jitter: Optional[int] = None):
        """Set the user's default window and interval in minutes (and the random
        spread, when given). The hour columns get the nearest whole hours, for
        code that still reads get_scheduling_config."""
        start_hour, end_hour = start // 60, min(24, -(-end // 60))
        interval_hours = max(1, interval // 60)
        conn = Database.get_connection()
        try:
            conn.execute('''
                INSERT INTO scheduling_config (user_id, start_hour, end_hour, interval_hours,
                                               window_start_min, window_end_min, interval_min, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(user_id) DO UPDATE SET
                    start_hour = excluded.start_hour, end_hour = excluded.end_hour,
                    interval_hours = excluded.interval_hours, window_start_min = excluded.window_start_min,
                    window_end_min = excluded.window_end_min, interval_min = excluded.interval_min,
                    updated_at = excluded.updated_at
            ''', (user_id, start_hour, end_hour, interval_hours, start, end, interval))
            if jitter is not None:
                conn.execute('UPDATE scheduling_config SET jitter_min = ? WHERE user_id = ?', (jitter, user_id))
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def set_default_jitter(user_id: int, jitter: int):
        """Set the random spread (minutes) of the user's default schedule."""
        start_hour, end_hour, interval_hours = Database.get_scheduling_config(user_id)
        conn = Database.get_connection()
        try:
            conn.execute('''
                INSERT INTO scheduling_config (user_id, start_hour, end_hour, interval_hours, jitter_min)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET jitter_min = excluded.jitter_min
            ''', (user_id, start_hour, end_hour, interval_hours, jitter))
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def _default_slot_rules(conn, user_id: int, hours: Tuple[int, int, int]):
        from .slots import SlotRules
        start_hour, end_hour, interval_hours = hours
        row = conn.execute('''
            SELECT window_start_min, window_end_min, interval_min, jitter_min
            FROM scheduling_config WHERE user_id = ?
        ''', (user_id,)).fetchone()
        start, end, interval, jitter = row if row else (None, None, None, 0)
        if start is None or end is None or interval is None:
            start, end, interval = start_hour * 60, end_hour * 60, interval_hours * 60
        return SlotRules(start=start, end=end, interval=interval, jitter=jitter or 0)

    @staticmethod
    def _apply_channel_schedule(default, row):
        """default rules with a channel_schedules row's overrides applied: (rules, has_own)."""
        if row is None:
            return default, False
        start, end, interval, jitter, weekdays, blackouts_json = row
        rules, own = default, False
        if start is not None and end is not None and interval is not None:
            rules, own = rules.with_window(start, end, interval), True
        if jitter is not None:
            rules, own = rules.with_(jitter=jitter), True
        if rules.jitter >= rules.interval:
            rules = rules.with_(jitter=0)
        if weekdays is not None:
            days = frozenset(int(d) for d in weekdays.split(',') if d.strip().isdigit() and 0 <= int(d) <= 6)
            if days:
                rules, own = rules.with_(weekdays=days), True
        ranges = Database._parse_blackouts_json(blackouts_json)
        if ranges:
            rules, own = rules.with_(blackouts=tuple(ranges)), True
        return rules, own

    @staticmethod
    def _parse_blackouts_json(raw) -> list:
        if not raw:
            return []
        try:
            ranges = []
            for first, last in json.loads(raw):
                ranges.append((date.fromisoformat(first), date.fromisoformat(last)))
            return ranges
        except (ValueError, TypeError):
            logger.warning(f"Ignoring unreadable blackout dates {raw!r}")
            return []

    @staticmethod
    def get_channel_slot_rules(user_id: int, channel_ids) -> Dict:
        """{channel_id: (rules, has_own)} for the given channels: each channel's
        effective rules (its own schedule over the user's default) and whether it
        has any rule of its own. A channel with none follows the default."""
        hours = Database.get_scheduling_config(user_id)
        conn = Database.get_connection()
        try:
            default = Database._default_slot_rules(conn, user_id, hours)
            result = {}
            for channel_id in set(channel_ids):
                row = conn.execute('''
                    SELECT window_start_min, window_end_min, interval_min, jitter_min, weekdays, blackouts_json
                    FROM channel_schedules WHERE user_id = ? AND channel_id = ?
                ''', (user_id, channel_id)).fetchone()
                result[channel_id] = Database._apply_channel_schedule(default, row)
            return result
        finally:
            conn.close()

    @staticmethod
    def get_slot_rules(user_id: int, channel_id: Optional[str] = None):
        """The rules posts follow: the user's default, or the channel's when channel_id is given."""
        if channel_id is None:
            hours = Database.get_scheduling_config(user_id)
            conn = Database.get_connection()
            try:
                return Database._default_slot_rules(conn, user_id, hours)
            finally:
                conn.close()
        return Database.get_channel_slot_rules(user_id, [channel_id])[channel_id][0]

    @staticmethod
    def get_channel_schedule(user_id: int, channel_id: str) -> Dict:
        """A channel's own settings, None where it follows the default:
        {start, end, interval, jitter, weekdays (set or None), blackouts (list)}."""
        conn = Database.get_connection()
        try:
            row = conn.execute('''
                SELECT window_start_min, window_end_min, interval_min, jitter_min, weekdays, blackouts_json
                FROM channel_schedules WHERE user_id = ? AND channel_id = ?
            ''', (user_id, channel_id)).fetchone()
        finally:
            conn.close()
        if row is None:
            return {'start': None, 'end': None, 'interval': None, 'jitter': None,
                    'weekdays': None, 'blackouts': []}
        start, end, interval, jitter, weekdays, blackouts_json = row
        days = None
        if weekdays is not None:
            days = {int(d) for d in weekdays.split(',') if d.strip().isdigit()} or None
        return {'start': start, 'end': end, 'interval': interval, 'jitter': jitter,
                'weekdays': days, 'blackouts': Database._parse_blackouts_json(blackouts_json)}

    _KEEP = object()

    @staticmethod
    def set_channel_schedule(user_id: int, channel_id: str, window=_KEEP, jitter=_KEEP,
                             weekdays=_KEEP, blackouts=_KEEP):
        """Change parts of a channel's own schedule; parts not passed stay as they are.

        window: (start, end, interval) in minutes, or None for the default;
        jitter: minutes or None; weekdays: iterable of 0-6 (Mon-Sun) or None for
        every day; blackouts: [(first_date, last_date), ...] (empty for none).
        """
        keep = Database._KEEP
        changes = {}
        if window is not keep:
            start, end, interval = window if window is not None else (None, None, None)
            changes.update(window_start_min=start, window_end_min=end, interval_min=interval)
        if jitter is not keep:
            changes['jitter_min'] = jitter
        if weekdays is not keep:
            days = sorted(set(weekdays)) if weekdays is not None else None
            changes['weekdays'] = None if days is None or len(days) == 7 else ','.join(map(str, days))
        if blackouts is not keep:
            changes['blackouts_json'] = json.dumps(
                [[first.isoformat(), last.isoformat()] for first, last in blackouts]) if blackouts else None
        conn = Database.get_connection()
        try:
            conn.execute('INSERT OR IGNORE INTO channel_schedules (user_id, channel_id) VALUES (?, ?)',
                         (user_id, channel_id))
            if changes:
                assignments = ', '.join(f'{name} = ?' for name in changes)
                conn.execute(f'UPDATE channel_schedules SET {assignments}, updated_at = ? '
                             f'WHERE user_id = ? AND channel_id = ?',
                             (*changes.values(), kyiv_now_iso(), user_id, channel_id))
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def clear_channel_schedule(user_id: int, channel_id: str):
        """The channel follows the user's default schedule again."""
        conn = Database.get_connection()
        try:
            conn.execute('DELETE FROM channel_schedules WHERE user_id = ? AND channel_id = ?', (user_id, channel_id))
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def move_channel_schedule(conn, user_id: int, old_id: str, new_id: str):
        """Inside the caller's transaction: the schedule of channel old_id now belongs to new_id
        (a schedule new_id already has wins)."""
        conn.execute('INSERT OR IGNORE INTO channel_schedules '
                     '(user_id, channel_id, window_start_min, window_end_min, interval_min, jitter_min, '
                     ' weekdays, blackouts_json, updated_at) '
                     'SELECT user_id, ?, window_start_min, window_end_min, interval_min, jitter_min, '
                     '       weekdays, blackouts_json, updated_at '
                     'FROM channel_schedules WHERE user_id = ? AND channel_id = ?', (new_id, user_id, old_id))
        conn.execute('DELETE FROM channel_schedules WHERE user_id = ? AND channel_id = ?', (user_id, old_id))

    @staticmethod
    def get_latest_scheduled_times(user_id: int) -> Dict:
        """{channel_id: latest scheduled time} over the user's pending posts (instants compared in Python)."""
        conn = Database.get_connection()
        try:
            rows = conn.execute('''
                SELECT channel_id, scheduled_time FROM posts
                WHERE user_id = ? AND status = 'pending' AND scheduled_time IS NOT NULL
            ''', (user_id,)).fetchall()
        finally:
            conn.close()
        latest = {}
        for channel_id, raw in rows:
            when = parse_dt(raw)
            if when is not None and (channel_id not in latest or when > latest[channel_id]):
                latest[channel_id] = when
        return latest
    
    @staticmethod
    def get_reminder_settings(user_id: int) -> Tuple[bool, int, Optional[datetime]]:
        """Get reminder settings for a user"""
        conn = Database.get_connection()
        cursor = conn.cursor()
        
        cursor.execute('''
            SELECT reminder_enabled, reminder_threshold, last_reminder_sent 
            FROM scheduling_config WHERE user_id = ?
        ''', (user_id,))
        
        settings = cursor.fetchone()
        conn.close()
        
        if settings:
            enabled, threshold, last_sent = settings
            last_sent_dt = parse_dt(last_sent) if last_sent else None
            return enabled if enabled is not None else True, threshold if threshold is not None else 5, last_sent_dt
        else:
            # Return default values
            return True, 5, None
    
    @staticmethod
    def update_reminder_settings(user_id: int, enabled: Optional[bool] = None, threshold: Optional[int] = None):
        """Update reminder settings for a user"""
        conn = Database.get_connection()
        cursor = conn.cursor()
        
        # Get current settings
        cursor.execute('SELECT user_id FROM scheduling_config WHERE user_id = ?', (user_id,))
        exists = cursor.fetchone()
        
        if exists:
            # Update existing settings
            updates = []
            params = []
            
            if enabled is not None:
                updates.append("reminder_enabled = ?")
                params.append(enabled)
            if threshold is not None:
                updates.append("reminder_threshold = ?")
                params.append(threshold)
            
            if updates:
                params.append(user_id)
                query = f"UPDATE scheduling_config SET {', '.join(updates)} WHERE user_id = ?"
                cursor.execute(query, params)
        else:
            # Create new settings with defaults
            cursor.execute('''
                INSERT INTO scheduling_config (user_id, reminder_enabled, reminder_threshold)
                VALUES (?, ?, ?)
            ''', (user_id, enabled if enabled is not None else True, 
                  threshold if threshold is not None else 5))
        
        conn.commit()
        conn.close()
    
    @staticmethod
    def get_notify_mode(user_id: int) -> str:
        """Get the user's notification mode: 'all', 'digest', or 'errors'."""
        conn = Database.get_connection()
        cursor = conn.cursor()
        cursor.execute('SELECT notify_mode FROM scheduling_config WHERE user_id = ?', (user_id,))
        row = cursor.fetchone()
        conn.close()
        mode = row[0] if row and row[0] else 'all'
        return mode if mode in ('all', 'digest', 'errors') else 'all'

    @staticmethod
    def set_notify_mode(user_id: int, mode: str):
        """Set the user's notification mode ('all' | 'digest' | 'errors')."""
        if mode not in ('all', 'digest', 'errors'):
            raise ValueError(f"Invalid notify mode: {mode}")
        conn = Database.get_connection()
        cursor = conn.cursor()
        cursor.execute('''
            INSERT INTO scheduling_config (user_id, notify_mode) VALUES (?, ?)
            ON CONFLICT(user_id) DO UPDATE SET notify_mode = excluded.notify_mode
        ''', (user_id, mode))
        conn.commit()
        conn.close()

    @staticmethod
    def get_digest_data(hours: int = 24) -> Dict[int, Dict]:
        """Per-user posted/failed counts for the daily digest.

        Returns {user_id: {'posted': n, 'failed': n}} covering users on
        'digest' notification mode with any activity in the window.
        """
        conn = Database.get_connection()
        cursor = conn.cursor()

        since = (datetime.now(get_kyiv_timezone()) - timedelta(hours=hours)).isoformat()
        cursor.execute('''
            SELECT p.user_id,
                   SUM(CASE WHEN p.status = 'posted' AND p.posted_at >= ? THEN 1 ELSE 0 END),
                   SUM(CASE WHEN p.status = 'failed' THEN 1 ELSE 0 END)
            FROM posts p
            JOIN scheduling_config sc ON sc.user_id = p.user_id
            WHERE sc.notify_mode = 'digest'
            GROUP BY p.user_id
        ''', (since,))

        result = {}
        for user_id, posted, failed in cursor.fetchall():
            if posted or failed:
                result[user_id] = {'posted': posted or 0, 'failed': failed or 0}
        conn.close()
        return result

    @staticmethod
    def get_dashboard_stats(user_id: int) -> Dict:
        """Compact stats for the main-menu dashboard, in one query pass."""
        conn = Database.get_connection()
        cursor = conn.cursor()

        now_iso = datetime.now(get_kyiv_timezone()).isoformat()
        cursor.execute('''
            SELECT
                (SELECT COUNT(*) FROM user_channels WHERE user_id = ? AND is_active = TRUE),
                (SELECT COUNT(*) FROM posts WHERE user_id = ? AND status = 'pending' AND scheduled_time IS NULL),
                (SELECT COUNT(*) FROM posts WHERE user_id = ? AND status IN ('pending','sending') AND scheduled_time IS NOT NULL),
                (SELECT COUNT(*) FROM posts WHERE user_id = ? AND status = 'failed'),
                (SELECT COUNT(*) FROM posts WHERE user_id = ? AND status = 'pending'
                    AND scheduled_time IS NOT NULL AND scheduled_time < ?)
        ''', (user_id, user_id, user_id, user_id, user_id, now_iso))
        channels, queued, scheduled, failed, overdue = cursor.fetchone()

        cursor.execute('''
            SELECT p.scheduled_time, COALESCE(c.channel_name, p.channel_id)
            FROM posts p
            LEFT JOIN user_channels c ON c.channel_id = p.channel_id AND c.user_id = p.user_id
            WHERE p.user_id = ? AND p.status = 'pending' AND p.scheduled_time >= ?
            ORDER BY p.scheduled_time ASC LIMIT 1
        ''', (user_id, now_iso))
        row = cursor.fetchone()
        conn.close()

        next_post = None
        if row:
            next_time = parse_dt(row[0])
            if next_time:
                next_post = {'time': next_time, 'channel_name': row[1]}

        return {
            'channels': channels, 'queued': queued, 'scheduled': scheduled,
            'failed': failed, 'overdue': overdue, 'next_post': next_post,
        }

    @staticmethod
    def update_last_reminder_sent(user_id: int):
        """Update the timestamp of the last reminder sent"""
        conn = Database.get_connection()
        cursor = conn.cursor()
        
        cursor.execute('''
            UPDATE scheduling_config
            SET last_reminder_sent = ?
            WHERE user_id = ?
        ''', (kyiv_now_iso(), user_id))
        
        conn.commit()
        conn.close()
    
    @staticmethod
    def get_all_overdue_posts() -> List[dict]:
        """Get all posts that should have been posted but are still pending (system-wide)"""
        conn = Database.get_connection()
        cursor = conn.cursor()
        
        # Get posts that are overdue by more than 5 minutes (Kyiv-aware, matching stored format)
        cutoff_time = (datetime.now(get_kyiv_timezone()) - timedelta(minutes=5)).isoformat()
        
        cursor.execute('''
            SELECT id, user_id, scheduled_time, channel_id, description
            FROM posts
            WHERE status = 'pending' 
            AND scheduled_time IS NOT NULL
            AND scheduled_time < ?
            AND is_recurring = 0
        ''', (cutoff_time,))
        
        posts = []
        for row in cursor.fetchall():
            posts.append({
                'id': row[0],
                'user_id': row[1],
                'scheduled_time': datetime.fromisoformat(row[2]),
                'channel_id': row[3],
                'description': row[4]
            })
        
        conn.close()
        return posts
    
    @staticmethod
    def get_users_for_reminders() -> List[Tuple[int, int]]:
        """Get all users who have reminder enabled and check their post counts"""
        conn = Database.get_connection()
        cursor = conn.cursor()
        
        # Get users with reminders enabled
        cursor.execute('''
            SELECT sc.user_id, sc.reminder_threshold, sc.last_reminder_sent,
                   COUNT(p.id) as post_count
            FROM scheduling_config sc
            LEFT JOIN posts p ON sc.user_id = p.user_id 
                AND p.status = 'pending' 
                AND p.scheduled_time IS NULL
            WHERE sc.reminder_enabled = 1
            GROUP BY sc.user_id
        ''')
        
        users_to_remind = []
        now = datetime.now(get_kyiv_timezone())

        for row in cursor.fetchall():
            user_id, threshold, last_sent, post_count = row
            # Only remind if post count is below threshold
            if post_count <= threshold:
                # Check if we haven't sent a reminder recently (within 24 hours)
                if last_sent:
                    last_sent_dt = parse_dt(last_sent)
                    if last_sent_dt and (now - last_sent_dt).total_seconds() < 86400:  # 24 hours
                        continue
                users_to_remind.append((user_id, post_count))
        
        conn.close()
        return users_to_remind
    
    @staticmethod
    def add_user_channel(user_id: int, channel_id: str, channel_name: str, is_default: bool = False) -> bool:
        """Add a new channel for a user"""
        conn = Database.get_connection()
        cursor = conn.cursor()
        
        try:
            # Upsert: re-adding an existing channel updates its name without
            # resetting is_default/is_active or changing the row id (which
            # INSERT OR REPLACE would do)
            cursor.execute('''
                INSERT INTO user_channels
                (user_id, channel_id, channel_name, is_default, is_active)
                VALUES (?, ?, ?, ?, TRUE)
                ON CONFLICT(user_id, channel_id) DO UPDATE SET
                    channel_name = excluded.channel_name,
                    is_active = TRUE
            ''', (user_id, channel_id, channel_name, is_default))

            conn.commit()
            conn.close()

            logger.info(f"Added channel {channel_id} for user {user_id}")
            return True
            
        except Exception as e:
            logger.error(f"Failed to add channel: {e}")
            conn.close()
            return False
    
    @staticmethod
    def get_user_channels(user_id: int) -> List[Dict]:
        """Get all channels for a user"""
        conn = Database.get_connection()
        cursor = conn.cursor()
        
        cursor.execute('''
            SELECT id, channel_id, channel_name, is_default, is_active, signature
            FROM user_channels
            WHERE user_id = ? AND is_active = TRUE
            ORDER BY channel_name ASC
        ''', (user_id,))

        channels = []
        for row in cursor.fetchall():
            channels.append({
                'id': row[0],
                'channel_id': row[1],
                'channel_name': row[2],
                'is_default': bool(row[3]),
                'is_active': bool(row[4]),
                'signature': row[5]
            })

        conn.close()
        return channels

    @staticmethod
    def get_channel_signature(user_id: int, channel_id: str) -> Optional[str]:
        """Get the caption signature configured for a channel, if any."""
        conn = Database.get_connection()
        cursor = conn.cursor()
        cursor.execute('''
            SELECT signature FROM user_channels
            WHERE user_id = ? AND channel_id = ? AND is_active = TRUE
        ''', (user_id, channel_id))
        row = cursor.fetchone()
        conn.close()
        return row[0] if row and row[0] else None

    @staticmethod
    def set_channel_signature(user_id: int, channel_id: str, signature: Optional[str]) -> bool:
        """Set (or clear, with None) the caption signature for a channel."""
        conn = Database.get_connection()
        cursor = conn.cursor()
        cursor.execute('''
            UPDATE user_channels SET signature = ?
            WHERE user_id = ? AND channel_id = ?
        ''', (signature, user_id, channel_id))
        conn.commit()
        success = cursor.rowcount > 0
        conn.close()
        return success

    @staticmethod
    def shuffle_queued_posts(user_id: int, channel_id: Optional[str] = None) -> int:
        """Randomize the order of the unscheduled queue.

        Scheduling assigns time slots in queue order, so shuffling the queue
        shuffles which post lands in which slot.
        """
        import random
        conn = Database.get_connection()
        cursor = conn.cursor()

        conditions = ["user_id = ?", "status = 'pending'", "scheduled_time IS NULL"]
        params = [user_id]
        if channel_id:
            conditions.append("channel_id = ?")
            params.append(channel_id)
        where = " AND ".join(conditions)

        cursor.execute(f'SELECT id FROM posts WHERE {where}', params)
        ids = [row[0] for row in cursor.fetchall()]
        keys = list(range(len(ids)))
        random.shuffle(keys)
        for post_id, key in zip(ids, keys):
            cursor.execute('UPDATE posts SET sort_key = ? WHERE id = ?', (key, post_id))

        conn.commit()
        conn.close()
        logger.info(f"Shuffled {len(ids)} queued posts for user {user_id}")
        return len(ids)

    @staticmethod
    def user_has_channel(user_id: int, channel_id: str) -> bool:
        """Verify that a user owns/has access to a specific channel"""
        if not channel_id:  # None or empty string
            return False
            
        conn = Database.get_connection()
        cursor = conn.cursor()
        
        try:
            cursor.execute('''
                SELECT COUNT(*) FROM user_channels 
                WHERE user_id = ? AND channel_id = ? AND is_active = TRUE
            ''', (user_id, channel_id))
            
            result = cursor.fetchone()
            conn.close()
            
            has_channel = bool(result and result[0] > 0)
            if not has_channel:
                logger.warning(f"Security check failed: User {user_id} does not have access to channel {channel_id}")
            
            return has_channel
            
        except Exception as e:
            logger.error(f"Error checking channel ownership: {e}")
            conn.close()
            return False
    
    @staticmethod
    def count_channel_pending_posts(user_id: int, channel_id: str) -> Dict[str, int]:
        """Counts of a user's pending posts for one channel: scheduled, queued and recurring.

        recurring is a subset of scheduled + queued. Shown before the channel is removed.
        """
        conn = Database.get_connection()
        cursor = conn.cursor()
        cursor.execute('''
            SELECT
                COALESCE(SUM(CASE WHEN scheduled_time IS NOT NULL THEN 1 ELSE 0 END), 0),
                COALESCE(SUM(CASE WHEN scheduled_time IS NULL THEN 1 ELSE 0 END), 0),
                COALESCE(SUM(CASE WHEN is_recurring THEN 1 ELSE 0 END), 0)
            FROM posts
            WHERE user_id = ? AND channel_id = ? AND status = 'pending'
        ''', (user_id, channel_id))
        scheduled, queued, recurring = cursor.fetchone()
        conn.close()
        return {'scheduled': scheduled, 'queued': queued, 'recurring': recurring}

    @staticmethod
    def delete_channel_pending_posts(user_id: int, channel_id: str) -> List[int]:
        """Soft-delete a user's pending (scheduled and queued) posts for one channel.

        Used when the channel is removed, so its posts are not published (and
        do not fail) later; like the bot's other deletes they cannot be restored
        from the web board, since the channel is gone. Returns the ids of the deleted posts so their jobs
        can be cancelled; purge_deleted_posts removes rows and files later.
        """
        conn = Database.get_connection()
        cursor = conn.cursor()
        cursor.execute('''
            SELECT id FROM posts WHERE user_id = ? AND channel_id = ? AND status = 'pending'
        ''', (user_id, channel_id))
        post_ids = [row[0] for row in cursor.fetchall()]
        if post_ids:
            placeholders = ','.join('?' * len(post_ids))
            cursor.execute(f'''
                UPDATE posts SET status = 'deleted', deleted_from_status = NULL
                WHERE user_id = ? AND status = 'pending' AND id IN ({placeholders})
            ''', [user_id] + post_ids)
            conn.commit()
        conn.close()
        logger.info(f"Deleted {len(post_ids)} pending posts of channel {channel_id} for user {user_id}")
        return post_ids

    @staticmethod
    def remove_user_channel(user_id: int, channel_id: str) -> bool:
        """Remove a channel for a user"""
        # Security check: verify user owns the channel before removal
        if not Database.user_has_channel(user_id, channel_id):
            logger.error(f"Security violation: User {user_id} attempted to remove channel {channel_id} they don't own")
            return False
            
        conn = Database.get_connection()
        cursor = conn.cursor()
        
        try:
            cursor.execute('''
                UPDATE user_channels 
                SET is_active = FALSE 
                WHERE user_id = ? AND channel_id = ?
            ''', (user_id, channel_id))
            
            conn.commit()
            conn.close()
            
            logger.info(f"Removed channel {channel_id} for user {user_id}")
            return True
            
        except Exception as e:
            logger.error(f"Failed to remove channel: {e}")
            conn.close()
            return False

    @staticmethod
    def clear_all_user_data(user_id: int):
        """Clear all data for a specific user (posts, sessions, channels, config)"""
        conn = Database.get_connection()
        cursor = conn.cursor()
        
        # Clear all user posts
        cursor.execute('DELETE FROM posts WHERE user_id = ?', (user_id,))
        
        # Clear user session
        cursor.execute('DELETE FROM user_sessions WHERE user_id = ?', (user_id,))
        
        # Clear user scheduling config
        cursor.execute('DELETE FROM scheduling_config WHERE user_id = ?', (user_id,))
        cursor.execute('DELETE FROM channel_schedules WHERE user_id = ?', (user_id,))
        
        # Clear user channels
        cursor.execute('DELETE FROM user_channels WHERE user_id = ?', (user_id,))
        
        conn.commit()
        conn.close()
        
        logger.info(f"Cleared all data for user {user_id}")

    @staticmethod
    def get_user_stats(user_id: int) -> dict:
        """Get comprehensive user statistics"""
        conn = Database.get_connection()
        cursor = conn.cursor()
        
        # Get detailed stats by channel
        cursor.execute('''
            SELECT 
                COALESCE(uc.channel_name, 'Unknown Channel') as channel_name,
                COALESCE(p.channel_id, 'No Channel') as channel_id,
                CASE 
                    WHEN p.status = 'pending' AND p.scheduled_time IS NULL THEN 'queued'
                    WHEN p.status = 'pending' AND p.scheduled_time IS NOT NULL THEN 'scheduled'
                    ELSE p.status
                END as effective_status,
                p.mode,
                COUNT(*) as count
            FROM posts p
            LEFT JOIN user_channels uc ON p.channel_id = uc.channel_id AND p.user_id = uc.user_id
            WHERE p.user_id = ?
            GROUP BY p.channel_id, uc.channel_name, effective_status, p.mode
            ORDER BY uc.channel_name, p.mode, effective_status
        ''', (user_id,))
        
        channel_details = cursor.fetchall()
        
        # Get overall post counts
        cursor.execute('''
            SELECT 
                CASE 
                    WHEN status = 'pending' AND scheduled_time IS NULL THEN 'queued'
                    WHEN status = 'pending' AND scheduled_time IS NOT NULL THEN 'scheduled'
                    ELSE status
                END as effective_status,
                COUNT(*) 
            FROM posts 
            WHERE user_id = ? 
            GROUP BY effective_status
        ''', (user_id,))
        
        post_stats = dict(cursor.fetchall())
        
        # Get active channels
        cursor.execute('''
            SELECT channel_id, channel_name, is_default
            FROM user_channels 
            WHERE user_id = ? AND is_active = TRUE
            ORDER BY is_default DESC, channel_name ASC
        ''', (user_id,))
        
        channels_info = cursor.fetchall()
        
        # Get next scheduled posts
        cursor.execute('''
            SELECT p.scheduled_time, uc.channel_name, p.channel_id, p.media_type
            FROM posts p
            LEFT JOIN user_channels uc ON p.channel_id = uc.channel_id AND p.user_id = uc.user_id
            WHERE p.user_id = ? AND p.status = 'pending' AND p.scheduled_time IS NOT NULL
            ORDER BY p.scheduled_time ASC
            LIMIT 5
        ''', (user_id,))
        
        next_posts = cursor.fetchall()
        
        # Get session info
        cursor.execute('SELECT current_mode, session_data FROM user_sessions WHERE user_id = ?', (user_id,))
        session_row = cursor.fetchone()
        current_mode = session_row[0] if session_row else BotStates.IDLE
        session_data = session_row[1] if session_row else '{}'
        
        # Get recurring posts count
        cursor.execute('''
            SELECT COUNT(*) 
            FROM posts 
            WHERE user_id = ? AND is_recurring = TRUE AND status = 'pending'
        ''', (user_id,))
        recurring_count = cursor.fetchone()[0]
        
        # Get batches count
        cursor.execute('SELECT COUNT(*) FROM post_batches WHERE user_id = ?', (user_id,))
        batches_count = cursor.fetchone()[0]
        
        conn.close()
        
        return {
            'posts': post_stats,
            'channel_details': channel_details,
            'channels_info': channels_info,
            'next_posts': next_posts,
            'current_mode': current_mode,
            'session_data': session_data,
            'recurring_count': recurring_count,
            'batches_count': batches_count,
            'total_posts': sum(post_stats.values()),
            'total_channels': len(channels_info)
        }

    @staticmethod
    def get_all_active_users() -> list:
        """Get list of all users who have any data in the system"""
        conn = Database.get_connection()
        cursor = conn.cursor()
        
        cursor.execute('''
            SELECT DISTINCT user_id FROM (
                SELECT user_id FROM posts
                UNION
                SELECT user_id FROM user_sessions
                UNION
                SELECT user_id FROM user_channels
                UNION
                SELECT user_id FROM scheduling_config
            )
        ''')
        
        users = [row[0] for row in cursor.fetchall()]
        conn.close()
        
        return users

    @staticmethod
    def get_scheduled_posts_by_channel(user_id: int) -> Dict[str, List[Dict]]:
        """Get scheduled posts grouped by channel"""
        conn = Database.get_connection()
        cursor = conn.cursor()
        
        cursor.execute('''
            SELECT p.id, p.file_path, p.media_type, p.description, p.scheduled_time, 
                   p.channel_id, p.is_recurring, p.recurring_interval_hours, 
                   p.recurring_count, p.recurring_end_date,
                   uc.channel_name
            FROM posts p
            LEFT JOIN user_channels uc ON p.channel_id = uc.channel_id AND p.user_id = uc.user_id
            WHERE p.user_id = ? AND p.status = 'pending' AND p.scheduled_time IS NOT NULL
            ORDER BY p.scheduled_time ASC
        ''', (user_id,))
        
        posts_by_channel = {}
        for row in cursor.fetchall():
            channel_id = row[5]
            
            if channel_id not in posts_by_channel:
                posts_by_channel[channel_id] = []
            
            posts_by_channel[channel_id].append({
                'id': row[0],
                'file_path': row[1],
                'media_type': row[2],
                'description': row[3],
                'scheduled_time': datetime.fromisoformat(row[4]) if row[4] else None,
                'channel_id': row[5],
                'is_recurring': bool(row[6]),
                'recurring_interval_hours': row[7],
                'recurring_count': row[8],
                'recurring_end_date': datetime.fromisoformat(row[9]) if row[9] else None
            })
        
        conn.close()
        return posts_by_channel

    @staticmethod
    def increment_recurring_post_count(post_id: int):
        """Increment the recurring post count for a post"""
        conn = Database.get_connection()
        cursor = conn.cursor()
        
        cursor.execute('''
            UPDATE posts 
            SET recurring_posted_count = recurring_posted_count + 1
            WHERE id = ?
        ''', (post_id,))
        
        conn.commit()
        conn.close()

    @staticmethod
    def get_recurring_posts() -> List[Dict]:
        """Get all active recurring posts"""
        conn = Database.get_connection()
        cursor = conn.cursor()
        
        cursor.execute('''
            SELECT id, user_id, file_path, description, scheduled_time, mode, channel_id,
                   recurring_interval_hours, recurring_end_date, recurring_count, recurring_posted_count
            FROM posts 
            WHERE is_recurring = TRUE AND status = 'pending'
        ''')
        
        posts = []
        for row in cursor.fetchall():
            posts.append({
                'id': row[0],
                'user_id': row[1],
                'file_path': row[2],
                'description': row[3],
                'scheduled_time': datetime.fromisoformat(row[4]) if row[4] else None,
                'mode': row[5],
                'channel_id': row[6],
                'recurring_interval_hours': row[7],
                'recurring_end_date': datetime.fromisoformat(row[8]) if row[8] else None,
                'recurring_count': row[9],
                'recurring_posted_count': row[10] or 0
            })
        
        conn.close()
        return posts

    @staticmethod
    def get_user_recurring_posts(user_id: int, channel_id: str = None) -> List[Dict]:
        """Get all active recurring posts for a specific user, optionally filtered by channel"""
        conn = Database.get_connection()
        cursor = conn.cursor()
        
        if channel_id:
            cursor.execute('''
                SELECT p.id, p.file_path, p.media_type, p.description, p.scheduled_time, 
                       p.channel_id, p.recurring_interval_hours, p.recurring_end_date, 
                       p.recurring_count, p.recurring_posted_count, c.channel_name,
                       p.caption_entities
                FROM posts p
                LEFT JOIN user_channels c ON p.channel_id = c.channel_id AND p.user_id = c.user_id
                WHERE p.user_id = ? AND p.channel_id = ? AND p.is_recurring = TRUE AND p.status = 'pending'
                ORDER BY p.scheduled_time ASC
            ''', (user_id, channel_id))
        else:
            cursor.execute('''
                SELECT p.id, p.file_path, p.media_type, p.description, p.scheduled_time, 
                       p.channel_id, p.recurring_interval_hours, p.recurring_end_date, 
                       p.recurring_count, p.recurring_posted_count, c.channel_name,
                       p.caption_entities
                FROM posts p
                LEFT JOIN user_channels c ON p.channel_id = c.channel_id AND p.user_id = c.user_id
                WHERE p.user_id = ? AND p.is_recurring = TRUE AND p.status = 'pending'
                ORDER BY p.scheduled_time ASC
            ''', (user_id,))
        
        posts = []
        for row in cursor.fetchall():
            posts.append({
                'id': row[0],
                'file_path': row[1],
                'media_type': row[2],
                'description': row[3],
                'scheduled_time': datetime.fromisoformat(row[4]) if row[4] else None,
                'channel_id': row[5],
                'recurring_interval_hours': row[6],
                'recurring_end_date': datetime.fromisoformat(row[7]) if row[7] else None,
                'recurring_count': row[8],
                'recurring_posted_count': row[9] or 0,
                'channel_name': row[10] or row[5],
                'caption_entities': row[11]
            })
        
        conn.close()
        return posts

    @staticmethod
    def update_recurring_post_interval(post_id: int, interval_hours: int, user_id: int = None) -> bool:
        """Update the recurring interval for a post (with user isolation)"""
        try:
            conn = Database.get_connection()
            cursor = conn.cursor()
            
            if user_id:
                cursor.execute('''
                    UPDATE posts 
                    SET recurring_interval_hours = ?
                    WHERE id = ? AND user_id = ?
                ''', (interval_hours, post_id, user_id))
            else:
                cursor.execute('''
                    UPDATE posts 
                    SET recurring_interval_hours = ?
                    WHERE id = ?
                ''', (interval_hours, post_id))
            
            rows_affected = cursor.rowcount
            conn.commit()
            conn.close()
            return rows_affected > 0
        except Exception as e:
            logger.error(f"Error updating recurring interval: {e}")
            return False

    @staticmethod
    def update_recurring_post_end_condition(post_id: int, recurring_count: int = None, recurring_end_date = None, user_id: int = None) -> bool:
        """Update the end condition for a recurring post (with user isolation)"""
        try:
            conn = Database.get_connection()
            cursor = conn.cursor()
            
            end_date_str = recurring_end_date.isoformat() if recurring_end_date else None
            
            if user_id:
                cursor.execute('''
                    UPDATE posts 
                    SET recurring_count = ?, recurring_end_date = ?
                    WHERE id = ? AND user_id = ?
                ''', (recurring_count, end_date_str, post_id, user_id))
            else:
                cursor.execute('''
                    UPDATE posts 
                    SET recurring_count = ?, recurring_end_date = ?
                    WHERE id = ?
                ''', (recurring_count, end_date_str, post_id))
            
            rows_affected = cursor.rowcount
            conn.commit()
            conn.close()
            return rows_affected > 0
        except Exception as e:
            logger.error(f"Error updating recurring end condition: {e}")
            return False

    @staticmethod
    def create_batch(user_id: int, batch_name: str, channel_id: str) -> int:
        """Create a new post batch"""
        
        # SECURITY CHECK: Verify user owns the channel before creating the batch
        if not Database.user_has_channel(user_id, channel_id):
            error_msg = f"Security violation: User {user_id} attempted to create batch for channel {channel_id} they don't own"
            logger.error(f"SECURITY ALERT: {error_msg}")
            raise ValueError("Channel access denied - you don't have permission to create batches for this channel")
        
        conn = Database.get_connection()
        cursor = conn.cursor()
        
        cursor.execute('''
            INSERT INTO post_batches (user_id, batch_name, channel_id)
            VALUES (?, ?, ?)
        ''', (user_id, batch_name, channel_id))
        
        batch_id = cursor.lastrowid
        conn.commit()
        conn.close()
        
        logger.info(f"Created batch {batch_id} '{batch_name}' for user {user_id}")
        return batch_id

    @staticmethod
    def get_user_batches(user_id: int) -> List[Dict]:
        """Get all batches for a user"""
        conn = Database.get_connection()
        cursor = conn.cursor()
        
        cursor.execute('''
            SELECT b.id, b.batch_name, b.channel_id, b.status, b.created_at,
                   c.channel_name, COUNT(p.id) as post_count
            FROM post_batches b
            LEFT JOIN user_channels c ON b.channel_id = c.channel_id AND b.user_id = c.user_id
            LEFT JOIN posts p ON b.id = p.batch_id AND p.status = 'pending'
            WHERE b.user_id = ?
            GROUP BY b.id
            ORDER BY b.created_at DESC
        ''', (user_id,))
        
        batches = []
        for row in cursor.fetchall():
            batches.append({
                'id': row[0],
                'batch_name': row[1],
                'channel_id': row[2],
                'status': row[3],
                'created_at': row[4],
                'channel_name': row[5] or row[2],
                'post_count': row[6]
            })
        
        conn.close()
        return batches

    @staticmethod
    def get_batch_posts(batch_id: int, user_id: Optional[int] = None) -> List[Dict]:
        """Get all posts in a specific batch.

        Pass user_id whenever batch_id originates from user input/callback data.
        """
        conn = Database.get_connection()
        cursor = conn.cursor()

        query = '''
            SELECT id, user_id, file_path, media_type, description, scheduled_time, mode, channel_id,
                   is_recurring, recurring_interval_hours, recurring_end_date, recurring_count, recurring_posted_count
            FROM posts
            WHERE batch_id = ? AND status = 'pending'
        '''
        params = [batch_id]
        if user_id is not None:
            query += ' AND user_id = ?'
            params.append(user_id)
        query += ' ORDER BY id ASC'
        cursor.execute(query, params)
        
        posts = []
        for row in cursor.fetchall():
            posts.append({
                'id': row[0],
                'user_id': row[1],
                'file_path': row[2],
                'media_type': row[3] or 'photo',
                'description': row[4],
                'scheduled_time': datetime.fromisoformat(row[5]) if row[5] else None,
                'mode': row[6],
                'channel_id': row[7],
                'is_recurring': bool(row[8]) if row[8] is not None else False,
                'recurring_interval_hours': row[9],
                'recurring_end_date': datetime.fromisoformat(row[10]) if row[10] else None,
                'recurring_count': row[11],
                'recurring_posted_count': row[12] or 0
            })
        
        conn.close()
        return posts

    @staticmethod
    def add_post_to_batch(user_id: int, file_path: str, batch_id: int, media_type: str = 'photo', 
                         description: Optional[str] = None, mode: int = 1) -> int:
        """Add a post to a specific batch"""
        conn = Database.get_connection()
        cursor = conn.cursor()
        
        # Get batch info and verify user owns the batch
        cursor.execute('SELECT channel_id, user_id FROM post_batches WHERE id = ?', (batch_id,))
        batch_info = cursor.fetchone()
        if not batch_info:
            conn.close()
            raise ValueError(f"Batch {batch_id} not found")
        
        channel_id, batch_owner_id = batch_info
        
        # SECURITY CHECK: Verify user owns the batch
        if batch_owner_id != user_id:
            conn.close()
            error_msg = f"Security violation: User {user_id} attempted to add post to batch {batch_id} owned by user {batch_owner_id}"
            logger.error(f"SECURITY ALERT: {error_msg}")
            raise ValueError("Batch access denied - you don't have permission to add posts to this batch")
        
        # Additional security check: Verify user still owns the channel (in case permissions changed)
        if not Database.user_has_channel(user_id, channel_id):
            conn.close()
            error_msg = f"Security violation: User {user_id} attempted to add post to batch {batch_id} for channel {channel_id} they no longer own"
            logger.error(f"SECURITY ALERT: {error_msg}")
            raise ValueError("Channel access denied - you no longer have permission to post to this channel")
        
        cursor.execute('''
            INSERT INTO posts (user_id, file_path, media_type, description, mode, channel_id, batch_id)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        ''', (user_id, file_path, media_type, description, mode, channel_id, batch_id))
        
        post_id = cursor.lastrowid
        conn.commit()
        conn.close()
        
        logger.info(f"Added post {post_id} to batch {batch_id} for user {user_id}")
        return post_id

    @staticmethod
    def schedule_batch(batch_id: int, scheduled_times: List[datetime], user_id: Optional[int] = None) -> bool:
        """Schedule all posts in a batch.

        Pass user_id whenever batch_id originates from user input/callback data;
        the batch's ownership is then verified before any writes.
        """
        conn = Database.get_connection()
        cursor = conn.cursor()

        if user_id is not None:
            cursor.execute('SELECT 1 FROM post_batches WHERE id = ? AND user_id = ?', (batch_id, user_id))
            if cursor.fetchone() is None:
                conn.close()
                logger.warning(f"User {user_id} attempted to schedule batch {batch_id} they don't own")
                return False

        # Get all posts in the batch
        cursor.execute('''
            SELECT id FROM posts
            WHERE batch_id = ? AND status = 'pending'
            ORDER BY id ASC
        ''', (batch_id,))

        post_ids = [row[0] for row in cursor.fetchall()]

        # Schedule each post
        for i, post_id in enumerate(post_ids):
            if i < len(scheduled_times):
                cursor.execute('''
                    UPDATE posts
                    SET scheduled_time = ?
                    WHERE id = ?
                ''', (serialize_dt(scheduled_times[i]), post_id))

        # Mark batch as scheduled
        cursor.execute('''
            UPDATE post_batches
            SET status = 'scheduled'
            WHERE id = ?
        ''', (batch_id,))

        conn.commit()
        conn.close()

        logger.info(f"Scheduled batch {batch_id} with {len(scheduled_times)} times")
        return True

    @staticmethod
    def update_post_schedule(post_id: int, scheduled_time: datetime, user_id: Optional[int] = None):
        """Update the scheduled time for a specific post.

        Pass user_id whenever post_id originates from user input/callback data;
        omit it only for trusted internal calls (scheduler).
        """
        conn = Database.get_connection()
        cursor = conn.cursor()

        try:
            query = 'UPDATE posts SET scheduled_time = ? WHERE id = ?'
            params = [serialize_dt(scheduled_time), post_id]
            if user_id is not None:
                query += ' AND user_id = ?'
                params.append(user_id)
            cursor.execute(query, params)

            conn.commit()
            rows_affected = cursor.rowcount
            conn.close()
            
            if rows_affected > 0:
                logger.info(f"Updated scheduled time for post {post_id} to {scheduled_time}")
                return True
            else:
                logger.warning(f"No rows affected when updating post {post_id}")
                return False
                
        except Exception as e:
            logger.error(f"Error updating post schedule for post {post_id}: {e}")
            conn.close()
            return False

    @staticmethod
    def update_post_description(post_id: int, description: str, caption_entities: Optional[str] = None,
                                user_id: Optional[int] = None):
        """Update the description and caption entities for a specific post.

        Pass user_id whenever post_id originates from user input/callback data.
        """
        conn = Database.get_connection()
        cursor = conn.cursor()

        try:
            query = 'UPDATE posts SET description = ?, caption_entities = ? WHERE id = ?'
            params = [description, caption_entities, post_id]
            if user_id is not None:
                query += ' AND user_id = ?'
                params.append(user_id)
            cursor.execute(query, params)

            conn.commit()
            rows_affected = cursor.rowcount
            conn.close()
            
            if rows_affected > 0:
                logger.info(f"Updated description for post {post_id}")
                return True
            else:
                logger.warning(f"No rows affected when updating description for post {post_id}")
                return False
                
        except Exception as e:
            logger.error(f"Error updating post description for post {post_id}: {e}")
            conn.close()
            return False
    
    @staticmethod
    def update_post_media(post_id: int, file_path: str, media_type: str, user_id: Optional[int] = None):
        """Update the media file for a specific post.

        Pass user_id whenever post_id originates from user input/callback data.
        """
        conn = Database.get_connection()
        cursor = conn.cursor()

        try:
            query = 'UPDATE posts SET file_path = ?, media_type = ? WHERE id = ?'
            params = [file_path, media_type, post_id]
            if user_id is not None:
                query += ' AND user_id = ?'
                params.append(user_id)
            cursor.execute(query, params)

            conn.commit()
            rows_affected = cursor.rowcount
            conn.close()
            
            if rows_affected > 0:
                logger.info(f"Updated media for post {post_id}")
                return True
            else:
                logger.warning(f"No rows affected when updating media for post {post_id}")
                return False
                
        except Exception as e:
            logger.error(f"Error updating post media for post {post_id}: {e}")
            conn.close()
            return False
    
    @staticmethod
    def delete_post(post_id: int, user_id: int):
        """Soft delete a post by marking its status as deleted"""
        conn = Database.get_connection()
        cursor = conn.cursor()
        
        try:
            cursor.execute('''
                UPDATE posts 
                SET status = 'deleted'
                WHERE id = ? AND user_id = ?
            ''', (post_id, user_id))
            
            conn.commit()
            rows_affected = cursor.rowcount
            conn.close()
            
            if rows_affected > 0:
                logger.info(f"Deleted post {post_id} for user {user_id}")
                return True
            else:
                logger.warning(f"No rows affected when deleting post {post_id}")
                return False
                
        except Exception as e:
            logger.error(f"Error deleting post {post_id}: {e}")
            conn.close()
            return False
    
    @staticmethod
    def get_user_mode2_scheduled_posts(user_id: int, channel_id: Optional[str] = None) -> List[Dict]:
        """Get all scheduled Mode 2 posts for a user, optionally filtered by channel"""
        conn = Database.get_connection()
        cursor = conn.cursor()
        
        if channel_id:
            cursor.execute('''
                SELECT id, user_id, file_path, media_type, description, scheduled_time, mode, 
                       channel_id, caption_entities, status
                FROM posts 
                WHERE user_id = ? AND mode = 2 AND status = 'pending' AND channel_id = ?
                ORDER BY scheduled_time ASC
            ''', (user_id, channel_id))
        else:
            cursor.execute('''
                SELECT id, user_id, file_path, media_type, description, scheduled_time, mode, 
                       channel_id, caption_entities, status
                FROM posts 
                WHERE user_id = ? AND mode = 2 AND status = 'pending'
                ORDER BY scheduled_time ASC
            ''', (user_id,))
        
        posts = []
        for row in cursor.fetchall():
            posts.append({
                'id': row[0],
                'user_id': row[1],
                'file_path': row[2],
                'media_type': row[3] or 'photo',
                'description': row[4],
                'scheduled_time': Database._parse_datetime(row[5]),
                'mode': row[6],
                'channel_id': row[7],
                'caption_entities': row[8],
                'status': row[9]
            })
        
        conn.close()
        return posts

    @staticmethod
    def delete_all_captions(user_id: int) -> int:
        """Delete all captions (set description to NULL) for all posts of a user
        
        Returns:
            Number of posts that had their captions deleted
        """
        conn = Database.get_connection()
        cursor = conn.cursor()
        
        try:
            # Count posts with captions first
            cursor.execute('''
                SELECT COUNT(*) FROM posts 
                WHERE user_id = ? AND description IS NOT NULL AND description != ''
                  AND COALESCE(media_type, '') != 'text'  -- a text post's text is its content
            ''', (user_id,))
            
            posts_with_captions = cursor.fetchone()[0]
            
            if posts_with_captions == 0:
                conn.close()
                return 0
            
            # Delete all captions for this user
            cursor.execute('''
                UPDATE posts 
                SET description = NULL
                WHERE user_id = ? AND description IS NOT NULL AND description != ''
                  AND COALESCE(media_type, '') != 'text'  -- a text post's text is its content
            ''', (user_id,))
            
            conn.commit()
            rows_affected = cursor.rowcount
            conn.close()
            
            logger.info(f"Deleted captions from {rows_affected} posts for user {user_id}")
            return rows_affected
                
        except Exception as e:
            logger.error(f"Error deleting captions for user {user_id}: {e}")
            conn.close()
            return 0

    @staticmethod
    def get_channel_posts(user_id: int, channel_id: str) -> List[Dict]:
        """Get all posts for a specific channel with their details"""
        conn = Database.get_connection()
        cursor = conn.cursor()
        
        cursor.execute('''
            SELECT id, file_path, media_type, description, scheduled_time, status, 
                   mode, is_recurring, created_at, posted_at
            FROM posts 
            WHERE user_id = ? AND channel_id = ?
            ORDER BY 
                CASE 
                    WHEN scheduled_time IS NOT NULL THEN scheduled_time 
                    ELSE created_at 
                END ASC
        ''', (user_id, channel_id))
        
        rows = cursor.fetchall()
        conn.close()
        
        posts = []
        for row in rows:
            post_id, file_path, media_type, description, scheduled_time, status, mode, is_recurring, created_at, posted_at = row
            posts.append({
                'id': post_id,
                'file_path': file_path,
                'media_type': media_type or 'photo',
                'description': description,
                'scheduled_time': scheduled_time,
                'status': status,
                'mode': mode,
                'is_recurring': bool(is_recurring),
                'created_at': created_at,
                'posted_at': posted_at
            })
        
        return posts

    @staticmethod
    def delete_batch(batch_id: int, user_id: int) -> bool:
        """Delete a batch and all its posts (only if owned by user_id)"""
        conn = Database.get_connection()
        cursor = conn.cursor()

        # SECURITY: batch_id comes from forgeable callback data - verify ownership first
        cursor.execute('SELECT 1 FROM post_batches WHERE id = ? AND user_id = ?', (batch_id, user_id))
        if cursor.fetchone() is None:
            conn.close()
            logger.warning(f"User {user_id} attempted to delete batch {batch_id} they don't own")
            return False

        # Media of the batch's pending posts (published ones are left to the media cleanup)
        cursor.execute('''
            SELECT file_path, media_bundle_json FROM posts
            WHERE batch_id = ? AND user_id = ? AND status = 'pending'
        ''', (batch_id, user_id))

        rows = cursor.fetchall()

        # Delete posts in the batch
        cursor.execute('DELETE FROM posts WHERE batch_id = ? AND user_id = ?', (batch_id, user_id))

        # Delete the batch itself
        cursor.execute('DELETE FROM post_batches WHERE id = ? AND user_id = ?', (batch_id, user_id))
        
        success = cursor.rowcount > 0
        in_use = Database.media_paths_in_use(conn)
        conn.commit()
        conn.close()

        # Files go after the rows, and only those no other post uses
        Database._delete_unused_media(rows, in_use)
        
        if success:
            logger.info(f"Deleted batch {batch_id}")
        return success

    @staticmethod
    def get_pending_posts_by_batch(user_id: int) -> Dict[str, List[Dict]]:
        """Get pending posts grouped by batch"""
        conn = Database.get_connection()
        cursor = conn.cursor()
        
        cursor.execute('''
            SELECT p.id, p.file_path, p.media_type, p.description, p.mode,
                   b.batch_name, b.channel_id, c.channel_name
            FROM posts p
            LEFT JOIN post_batches b ON p.batch_id = b.id
            LEFT JOIN user_channels c ON b.channel_id = c.channel_id AND b.user_id = c.user_id
            WHERE p.user_id = ? AND p.status = 'pending'
            ORDER BY b.batch_name, p.id
        ''', (user_id,))
        
        posts_by_batch = {}
        for row in cursor.fetchall():
            batch_name = row[5] or "Unassigned"
            channel_name = row[7] or row[6] or "Unknown"
            batch_key = f"{batch_name} → {channel_name}"
            
            if batch_key not in posts_by_batch:
                posts_by_batch[batch_key] = []
            
            posts_by_batch[batch_key].append({
                'id': row[0],
                'file_path': row[1],
                'media_type': row[2] or 'photo',
                'description': row[3],
                'mode': row[4],
                'batch_name': batch_name,
                'channel_id': row[6],
                'channel_name': channel_name
            })
        
        conn.close()
        return posts_by_batch

    @staticmethod
    def get_posts_by_date_range(user_id: int, start_date: datetime, end_date: datetime) -> Dict[str, List[Dict]]:
        """Get scheduled posts grouped by their Kyiv calendar date for the calendar view.

        start_date/end_date are inclusive calendar days. SQLite's DATE() would
        convert offset-bearing ISO strings to UTC and move night posts to the
        previous day, so the day is decided in Python from the Kyiv time; the
        SQL only pre-filters on the stored date text, padded by a day.
        """
        first_day = start_date.date()
        last_day = end_date.date()
        conn = Database.get_connection()
        cursor = conn.cursor()
        
        cursor.execute('''
            SELECT p.id, p.scheduled_time, p.media_type, p.description, p.channel_id, p.is_recurring,
                   uc.channel_name, p.mode
            FROM posts p
            LEFT JOIN user_channels uc ON p.channel_id = uc.channel_id AND p.user_id = uc.user_id
            WHERE p.user_id = ? AND p.status = 'pending' AND p.scheduled_time IS NOT NULL
            AND substr(p.scheduled_time, 1, 10) BETWEEN ? AND ?
        ''', (user_id, (first_day - timedelta(days=1)).isoformat(), (last_day + timedelta(days=1)).isoformat()))
        
        rows = []
        for row in cursor.fetchall():
            scheduled_time = parse_dt(row[1])
            if scheduled_time is not None and first_day <= scheduled_time.date() <= last_day:
                rows.append((scheduled_time, row))
        rows.sort(key=lambda item: item[0])

        posts_by_date = {}
        for scheduled_time, row in rows:
            date_key = scheduled_time.strftime('%Y-%m-%d')
            
            if date_key not in posts_by_date:
                posts_by_date[date_key] = []
            
            posts_by_date[date_key].append({
                'id': row[0],
                'scheduled_time': scheduled_time,
                'media_type': row[2] or 'photo',
                'description': row[3],
                'channel_id': row[4],
                'channel_name': row[6] or row[4],
                'is_recurring': bool(row[5]),
                'mode': row[7]
            })
        
        conn.close()
        return posts_by_date

    @staticmethod
    def get_scheduled_posts_for_channel(user_id: int, channel_id: Optional[str] = None) -> List[Dict]:
        """Get all scheduled posts for a user, optionally filtered by channel"""
        conn = Database.get_connection()
        cursor = conn.cursor()
        
        conditions = ["user_id = ?", "status = 'pending'", "scheduled_time IS NOT NULL"]
        params = [user_id]
        
        if channel_id:
            conditions.append("channel_id = ?")
            params.append(channel_id)
        
        where_clause = " AND ".join(conditions)
        
        cursor.execute(f'''
            SELECT id, file_path, media_type, description, scheduled_time, 
                   channel_id, mode, is_recurring
            FROM posts 
            WHERE {where_clause}
            ORDER BY scheduled_time ASC
        ''', params)
        
        posts = []
        for row in cursor.fetchall():
            posts.append({
                'id': row[0],
                'file_path': row[1],
                'media_type': row[2] or 'photo',
                'description': row[3],
                'scheduled_time': datetime.fromisoformat(row[4]) if row[4] else None,
                'channel_id': row[5],
                'mode': row[6],
                'is_recurring': bool(row[7]) if row[7] is not None else False
            })
        
        conn.close()
        return posts

    @staticmethod
    def get_latest_scheduled_time(user_id: int, channel_id: Optional[str] = None) -> Optional[datetime]:
        """Get the latest scheduled time for a user's posts, optionally filtered by channel"""
        conn = Database.get_connection()
        cursor = conn.cursor()
        
        # Build query conditions
        conditions = ["user_id = ?", "status = 'pending'", "scheduled_time IS NOT NULL"]
        params = [user_id]
        
        if channel_id:
            conditions.append("channel_id = ?")
            params.append(channel_id)
        
        where_clause = " AND ".join(conditions)
        
        # Compared as instants in Python: MAX() over the stored strings misorders
        # times whose UTC offsets differ (inside the autumn DST hour, 03:30+03:00
        # sorts after the later 03:15+02:00)
        cursor.execute(f'''
            SELECT scheduled_time FROM posts 
            WHERE {where_clause}
        ''', params)
        
        times = [parse_dt(row[0]) for row in cursor.fetchall()]
        conn.close()
        
        times = [t for t in times if t is not None]
        return max(times) if times else None

    @staticmethod
    def bulk_update_post_schedules(post_schedules: List[tuple]) -> int:
        """Bulk update scheduled times for multiple posts
        
        Args:
            post_schedules: List of tuples (post_id, scheduled_time)
        
        Returns:
            Number of posts updated
        """
        conn = Database.get_connection()
        cursor = conn.cursor()
        
        updated_count = 0
        
        try:
            for post_id, scheduled_time in post_schedules:
                cursor.execute('''
                    UPDATE posts 
                    SET scheduled_time = ?
                    WHERE id = ? AND status = 'pending'
                ''', (scheduled_time.isoformat(), post_id))
                
                if cursor.rowcount > 0:
                    updated_count += 1
            
            conn.commit()
            logger.info(f"Bulk updated schedules for {updated_count} posts")
            
        except Exception as e:
            logger.error(f"Error in bulk update: {e}")
            conn.rollback()
            updated_count = 0
        finally:
            conn.close()
        
        return updated_count

    # --- Backups of scheduled posts (/backup, /restore) -------------------------------
    # A backup is a JSON list with one entry per pending post. Since format 2 an entry
    # holds every column in BACKUP_POST_FIELDS (albums' media bundle, caption entities,
    # queue order, ...), the post's id and its stable key. Entries written before that
    # carry only some of the fields and no key; they still restore, keyed by their id.
    # Backups reference media files, they do not copy them.

    BACKUP_FORMAT = 2

    # Columns that make up a post's content and schedule. A column added for a new
    # per-post option belongs here too, so backups keep it.
    BACKUP_POST_FIELDS = (
        'file_path', 'media_type', 'description', 'caption_entities', 'media_bundle_json',
        'scheduled_time', 'mode', 'channel_id', 'is_recurring', 'recurring_interval_hours',
        'recurring_end_date', 'recurring_count', 'recurring_posted_count', 'batch_id', 'sort_key',
        # content (round 3)
        'file_id', 'file_unique_id', 'buttons_json',
        # Channel options (round 3): per-post overrides
        'opt_spoiler', 'opt_pin', 'opt_delete_after_minutes',
        'evergreen',
    )

    # A post in one of these states is "in the schedule": restoring it again would duplicate it
    BACKUP_PRESENT_STATUSES = ('pending', 'sending', 'failed')

    MISSING_FILE_ON_RESTORE = "Media file missing when the backup was restored"

    @staticmethod
    def _posts_columns(conn) -> set:
        return {row[1] for row in conn.execute("PRAGMA table_info(posts)").fetchall()}

    @staticmethod
    def _backup_key(post_id, backup_key) -> Optional[str]:
        """A post's stable key: the key it was restored with, else one made from its id."""
        if backup_key:
            return backup_key
        return f"post-{post_id}" if post_id is not None else None

    @staticmethod
    def save_backup(user_id: int, backup_name: str) -> Optional[Dict]:
        """Back up all pending posts of a user under `backup_name` (replacing a backup of that name).

        Returns {'id', 'name', 'post_count'}, or None on error. Opens its own
        connection, so it can run in a worker thread.
        """
        conn = Database.get_connection()
        try:
            fields = [f for f in Database.BACKUP_POST_FIELDS if f in Database._posts_columns(conn)]
            rows = conn.execute(f'''
                SELECT id, backup_key, {', '.join(fields)}
                FROM posts
                WHERE user_id = ? AND status = 'pending'
                ORDER BY scheduled_time ASC, COALESCE(sort_key, id) ASC
            ''', (user_id,)).fetchall()

            posts = []
            for post_id, backup_key, *values in rows:
                entry = dict(zip(fields, values))
                entry['is_recurring'] = bool(entry.get('is_recurring'))
                entry['id'] = post_id
                entry['key'] = Database._backup_key(post_id, backup_key)
                entry['format'] = Database.BACKUP_FORMAT
                posts.append(entry)

            cursor = conn.execute('''
                INSERT OR REPLACE INTO post_backups (user_id, backup_name, backup_data)
                VALUES (?, ?, ?)
            ''', (user_id, backup_name, json.dumps(posts, ensure_ascii=False, default=str)))
            backup_id = cursor.lastrowid
            conn.commit()
            logger.info(f"Created backup {backup_id} for user {user_id} with {len(posts)} posts")
            return {'id': backup_id, 'name': backup_name, 'post_count': len(posts)}
        except Exception as e:
            logger.error(f"Error creating backup: {e}")
            conn.rollback()
            return None
        finally:
            conn.close()

    @staticmethod
    def create_backup(user_id: int, backup_name: str) -> bool:
        """Create a backup of all pending posts for a user; True if it was saved."""
        return Database.save_backup(user_id, backup_name) is not None

    @staticmethod
    def _locate_backup_file(file_path) -> Tuple[Optional[str], bool]:
        """(path to store, exists) for a media path from a backup.

        A legacy relative path is checked under DATA_DIR, as the publisher reads it;
        a file moved into the uploads folder is found there by name.
        """
        if not isinstance(file_path, str) or not file_path:
            return file_path, False
        on_disk = Database._media_path_on_disk(file_path)
        if on_disk and os.path.exists(on_disk):
            return file_path, True
        moved = os.path.join(UPLOADS_DIR, os.path.basename(file_path))
        if os.path.exists(moved):
            logger.info(f"Backup media found at new path: {moved}")
            return moved, True
        return file_path, False

    @staticmethod
    def restore_backup_detailed(user_id: int, backup_id: Optional[int] = None, backup_name: Optional[str] = None,
                                replace_existing: bool = False, restore_missing_files: bool = False) -> Dict:
        """Restore a backup (by id, or by name); returns what happened.

        - Posts already in the schedule (same key, pending/sending/failed) are skipped.
        - replace_existing deletes the user's pending posts first, then their media
          files that no post uses afterwards (the restored posts included).
        - A post whose file (or any album file) is missing is skipped, or restored
          as failed with restore_missing_files.
        - A post for a channel the user no longer has is skipped.
        All rows change in one transaction; files are deleted after it commits.
        Opens its own connection, so it can run in a worker thread.

        Keys: ok, message, backup_id, backup_name, restored_ids, removed_ids, restored,
        already_present, missing_skipped, missing_failed, channel_skipped,
        error_skipped, albums_first_file_only, files_deleted.
        """
        result = {
            'ok': False, 'message': '', 'backup_id': backup_id, 'backup_name': backup_name,
            'restored_ids': [], 'removed_ids': [], 'restored': 0, 'already_present': 0,
            'missing_skipped': 0, 'missing_failed': 0, 'channel_skipped': 0, 'error_skipped': 0,
            'albums_first_file_only': 0, 'files_deleted': 0,
        }
        conn = Database.get_connection()
        removed_rows = []
        try:
            if backup_id is not None:
                row = conn.execute(
                    'SELECT id, backup_name, backup_data FROM post_backups WHERE user_id = ? AND id = ?',
                    (user_id, backup_id)).fetchone()
            else:
                row = conn.execute(
                    'SELECT id, backup_name, backup_data FROM post_backups WHERE user_id = ? AND backup_name = ?',
                    (user_id, backup_name)).fetchone()
            if not row:
                result['message'] = "Backup not found"
                return result
            result['backup_id'], result['backup_name'] = row[0], row[1]
            try:
                entries = json.loads(row[2])
            except (ValueError, TypeError):
                entries = None
            if not isinstance(entries, list):
                result['message'] = "This backup can't be read"
                return result

            columns = Database._posts_columns(conn)
            channels = {r[0] for r in conn.execute(
                'SELECT channel_id FROM user_channels WHERE user_id = ? AND is_active = TRUE', (user_id,))}
            batches = {r[0] for r in conn.execute('SELECT id FROM post_batches WHERE user_id = ?', (user_id,))}

            conn.execute('BEGIN IMMEDIATE')
            if replace_existing:
                removed_rows = conn.execute(
                    "SELECT id, file_path, media_bundle_json FROM posts WHERE user_id = ? AND status = 'pending'",
                    (user_id,)).fetchall()
                conn.execute("DELETE FROM posts WHERE user_id = ? AND status = 'pending'", (user_id,))
                result['removed_ids'] = [r[0] for r in removed_rows]

            placeholders = ','.join('?' * len(Database.BACKUP_PRESENT_STATUSES))
            present = {
                Database._backup_key(r[0], r[1]) for r in conn.execute(
                    f'SELECT id, backup_key FROM posts WHERE user_id = ? AND status IN ({placeholders})',
                    (user_id, *Database.BACKUP_PRESENT_STATUSES))
            }

            for entry in entries:
                try:
                    if not isinstance(entry, dict):
                        raise ValueError(f"not a post: {entry!r}")
                    key = entry.get('key') or Database._backup_key(entry.get('id'), None)
                    if key in present:
                        result['already_present'] += 1
                        continue

                    # SECURITY: re-verify channel ownership at restore time -
                    # the user may have lost the channel since the backup was made
                    channel_id = entry.get('channel_id')
                    if channel_id and channel_id not in channels:
                        result['channel_skipped'] += 1
                        logger.warning(f"Skipping restored post for user {user_id}: no longer owns channel {channel_id}")
                        continue

                    values = Database._restored_post_values(conn, user_id, entry, batches, result,
                                                           restore_missing_files)
                    if values is None:  # a file is missing and missing files are not restored
                        result['missing_skipped'] += 1
                        continue
                    values['backup_key'] = key
                    names = [name for name in values if name in columns]
                    cursor = conn.execute(
                        f"INSERT INTO posts ({', '.join(names)}) VALUES ({', '.join('?' * len(names))})",
                        [values[name] for name in names])
                    result['restored_ids'].append(cursor.lastrowid)
                    if key:
                        present.add(key)
                except Exception as post_error:
                    logger.error(f"Error restoring a post of backup {result['backup_id']}: {post_error}")
                    result['error_skipped'] += 1

            # Read inside the transaction: every row left is one that still needs its files
            in_use = Database.media_paths_in_use(conn) if removed_rows else set()
            conn.commit()
        except Exception as e:
            logger.error(f"Error restoring backup: {e}")
            conn.rollback()
            result['restored_ids'], result['removed_ids'] = [], []
            result['message'] = f"Error restoring backup: {e}"
            return result
        finally:
            conn.close()

        if removed_rows:
            result['files_deleted'] = Database._delete_unused_media(
                [(file_path, bundle) for _id, file_path, bundle in removed_rows], in_use)
        result['restored'] = len(result['restored_ids'])
        result['ok'] = True
        result['message'] = Database._restore_summary(result)
        logger.info(f"Restored backup {result['backup_id']} for user {user_id}: {result['message']}")
        return result

    @staticmethod
    def _restored_post_values(conn, user_id: int, entry: Dict, batches: set, result: Dict,
                              restore_missing_files: bool) -> Optional[Dict]:
        """The posts row for one backup entry, or None to skip it (a file is missing)."""
        media_type = entry.get('media_type') or 'photo'
        bundle_json = entry.get('media_bundle_json')
        caption_entities = entry.get('caption_entities')
        file_path = entry.get('file_path')

        if media_type == 'album' and not bundle_json:
            # Written before backups kept albums: the original post, if it is still in the
            # database, has the album's files; otherwise only the first file is known
            original = None
            if entry.get('id') is not None:
                original = conn.execute(
                    'SELECT media_bundle_json, caption_entities FROM posts WHERE id = ? AND user_id = ? AND file_path = ?',
                    (entry['id'], user_id, file_path)).fetchone()
            if original and original[0]:
                bundle_json = original[0]
                caption_entities = caption_entities or original[1]
            else:
                from .utils import get_media_type_from_extension
                media_type = get_media_type_from_extension(file_path or '')
                result['albums_first_file_only'] += 1

        file_path, all_found = Database._locate_backup_file(file_path)
        if media_type == 'text' or entry.get('file_id'):
            all_found = True  # a text post has no file; a file id is sent without one
        if bundle_json:
            items = json.loads(bundle_json) if isinstance(bundle_json, str) else bundle_json
            if not isinstance(items, list) or not items:
                raise ValueError("unreadable album")
            # An album is sent from its items, so they alone decide whether it can go out;
            # the post's own file_path may be empty when every item has a file id
            all_found = True
            for item in items:
                item['file_path'], found = Database._locate_backup_file(item.get('file_path'))
                all_found = all_found and (found or bool(item.get('file_id')))
            bundle_json = json.dumps(items)
        if isinstance(caption_entities, (list, dict)):
            caption_entities = json.dumps(caption_entities)

        if not all_found and not restore_missing_files:
            return None

        batch_id = entry.get('batch_id')
        values = {
            'user_id': user_id,
            'file_path': file_path,
            'media_type': media_type,
            'description': entry.get('description'),
            'caption_entities': caption_entities,
            'media_bundle_json': bundle_json,
            'scheduled_time': serialize_dt(entry.get('scheduled_time')),
            'mode': entry.get('mode') or 1,
            'channel_id': entry.get('channel_id'),
            'is_recurring': bool(entry.get('is_recurring')),
            'recurring_interval_hours': entry.get('recurring_interval_hours'),
            'recurring_end_date': serialize_dt(entry.get('recurring_end_date')),
            'recurring_count': entry.get('recurring_count'),
            'recurring_posted_count': entry.get('recurring_posted_count') or 0,
            # A batch deleted since the backup is dropped, not left dangling
            'batch_id': batch_id if batch_id in batches else None,
            'sort_key': entry.get('sort_key'),
            'status': 'pending',
        }
        # Fields a newer version added to BACKUP_POST_FIELDS come back as they were
        for name in Database.BACKUP_POST_FIELDS:
            if name not in values and name in entry:
                values[name] = entry[name]
        if not all_found:
            values['status'] = 'failed'
            values['failure_reason'] = Database.MISSING_FILE_ON_RESTORE
            result['missing_failed'] += 1
        return values

    @staticmethod
    def _restore_summary(result: Dict) -> str:
        """One line on what a restore did, for the user."""
        def posts(n):
            return f"{n} post{'' if n == 1 else 's'}"

        parts = [f"Restored {posts(result['restored'])}."]
        if result['already_present']:
            parts.append(f"{result['already_present']} already in your schedule (skipped).")
        if result['missing_failed']:
            parts.append(f"{posts(result['missing_failed'])} with missing files marked as failed.")
        if result['missing_skipped']:
            parts.append(f"{posts(result['missing_skipped'])} skipped: media files missing.")
        if result['channel_skipped']:
            parts.append(f"{posts(result['channel_skipped'])} skipped: channel no longer yours.")
        if result['error_skipped']:
            parts.append(f"{posts(result['error_skipped'])} skipped: unreadable.")
        if result['albums_first_file_only']:
            parts.append(f"{result['albums_first_file_only']} album(s) from an older backup restored "
                         f"with their first file only.")
        if result['removed_ids']:
            removed = f"Removed {posts(len(result['removed_ids']))} that were in your schedule"
            if result['files_deleted']:
                removed += f" and deleted {result['files_deleted']} unused file{'' if result['files_deleted'] == 1 else 's'}"
            parts.append(removed + ".")
        return " ".join(parts)

    @staticmethod
    def restore_backup(user_id: int, backup_name: Optional[str] = None, replace_existing: bool = False,
                       restore_missing_files: bool = False, backup_id: Optional[int] = None) -> tuple:
        """Restore posts from a backup (by name, or by backup_id).

        Returns (success, restored_count, message); restore_backup_detailed has the details.
        """
        result = Database.restore_backup_detailed(
            user_id, backup_id=backup_id, backup_name=backup_name,
            replace_existing=replace_existing, restore_missing_files=restore_missing_files)
        return result['ok'], result['restored'], result['message']

    @staticmethod
    def _backup_info(row) -> Dict:
        backup_id, name, created_at, post_count = row
        created = parse_dt(created_at, naive_tz='utc')  # CURRENT_TIMESTAMP is UTC
        return {
            'id': backup_id,
            'name': name,
            'created_at': created.strftime('%Y-%m-%d %H:%M') if created else str(created_at or ''),
            'post_count': post_count,
        }

    @staticmethod
    def _backup_post_count(backup_data) -> int:
        try:
            entries = json.loads(backup_data)
        except (ValueError, TypeError):
            return 0
        return len(entries) if isinstance(entries, list) else 0

    @staticmethod
    def get_user_backups(user_id: int) -> List[Dict]:
        """A user's backups, newest first: {'id', 'name', 'created_at' (Kyiv, 'YYYY-MM-DD HH:MM'), 'post_count'}."""
        conn = Database.get_connection()
        try:
            rows = conn.execute('''
                SELECT id, backup_name, created_at, backup_data
                FROM post_backups
                WHERE user_id = ?
                ORDER BY created_at DESC, id DESC
            ''', (user_id,)).fetchall()
        finally:
            conn.close()
        return [Database._backup_info((r[0], r[1], r[2], Database._backup_post_count(r[3]))) for r in rows]

    @staticmethod
    def get_backup(user_id: int, backup_id: int) -> Optional[Dict]:
        """One of the user's backups by id (as in get_user_backups), or None."""
        conn = Database.get_connection()
        try:
            row = conn.execute(
                'SELECT id, backup_name, created_at, backup_data FROM post_backups WHERE user_id = ? AND id = ?',
                (user_id, backup_id)).fetchone()
        finally:
            conn.close()
        if not row:
            return None
        return Database._backup_info((row[0], row[1], row[2], Database._backup_post_count(row[3])))

    @staticmethod
    def delete_backup(user_id: int, backup_name: Optional[str] = None, backup_id: Optional[int] = None) -> bool:
        """Delete one of the user's backups, by name or by backup_id; True if one was deleted."""
        conn = Database.get_connection()
        try:
            if backup_id is not None:
                cursor = conn.execute('DELETE FROM post_backups WHERE user_id = ? AND id = ?', (user_id, backup_id))
            else:
                cursor = conn.execute('DELETE FROM post_backups WHERE user_id = ? AND backup_name = ?',
                                      (user_id, backup_name))
            success = cursor.rowcount > 0
            conn.commit()
            if success:
                logger.info(f"Deleted backup {backup_id if backup_id is not None else backup_name!r} for user {user_id}")
            return success
        except Exception as e:
            logger.error(f"Error deleting backup: {e}")
            conn.rollback()
            return False
        finally:
            conn.close()
