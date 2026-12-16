"""Reuse old posts when a channel's queue runs low ("evergreen").

A channel opts in (user_channels.evergreen_enabled). A post marked for reuse
(posts.evergreen) keeps its media files after it is published. Every hour the
scheduler calls refill_queue for each opted-in channel: when the channel has
fewer than its threshold of posts still to go (queued, scheduled or being sent),
published posts marked for reuse go back into its queue, the longest-unpublished
first, each at most once every `min_days` days. A re-queued post is an ordinary
queued post again: it is scheduled like a fresh upload and published again by
the normal path, which records the new publication (posted_at, message ids).

Only posts whose media can still be sent are re-queued: every file is on disk,
or the post (or album item) carries a Telegram file id where the posts table
has such a column. Recurring posts repeat on their own and are never reused.

Everything here blocks (SQLite, the disk); async callers use asyncio.to_thread.
"""

import json
import logging
import os
from datetime import datetime, timedelta
from typing import Dict, List, Optional

from .database import Database, parse_dt
from .utils import get_current_kyiv_time

logger = logging.getLogger(__name__)

# The per-post toggle under the "published" notice (callback evg_post_<id>)
REUSE_BUTTON_OFF = "♻️ Reuse this post later"
REUSE_BUTTON_ON = "✅ Marked for reuse (tap to undo)"

THRESHOLD_CHOICES = (1, 2, 3, 5, 10, 20)
MIN_DAYS_CHOICES = (7, 14, 30, 60, 90, 180)
DEFAULT_THRESHOLD = 3
DEFAULT_MIN_DAYS = 30


# --- settings -----------------------------------------------------------------------


def get_settings(user_id: int, channel_id: str) -> Optional[Dict]:
    """The channel's reuse settings {enabled, threshold, min_days, channel_name}; None if it is not the user's."""
    conn = Database.get_connection()
    try:
        row = conn.execute(
            '''SELECT evergreen_enabled, evergreen_threshold, evergreen_min_days, channel_name
               FROM user_channels WHERE user_id = ? AND channel_id = ? AND is_active = TRUE''',
            (user_id, channel_id),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        return None
    enabled, threshold, min_days, name = row
    return {
        'enabled': bool(enabled),
        'threshold': threshold if threshold else DEFAULT_THRESHOLD,
        'min_days': min_days if min_days else DEFAULT_MIN_DAYS,
        'channel_name': name or channel_id,
    }


def update_settings(user_id: int, channel_id: str, enabled: Optional[bool] = None,
                    threshold: Optional[int] = None, min_days: Optional[int] = None) -> bool:
    """Change any of a channel's reuse settings; False when the channel is not the user's."""
    changes = {}
    if enabled is not None:
        changes['evergreen_enabled'] = 1 if enabled else 0
    if threshold is not None:
        if threshold not in THRESHOLD_CHOICES:
            raise ValueError(f"threshold must be one of {THRESHOLD_CHOICES}")
        changes['evergreen_threshold'] = threshold
    if min_days is not None:
        if min_days not in MIN_DAYS_CHOICES:
            raise ValueError(f"min_days must be one of {MIN_DAYS_CHOICES}")
        changes['evergreen_min_days'] = min_days
    if not changes:
        return get_settings(user_id, channel_id) is not None
    assignments = ", ".join(f"{column} = ?" for column in changes)
    conn = Database.get_connection()
    try:
        cursor = conn.execute(
            f"UPDATE user_channels SET {assignments} WHERE user_id = ? AND channel_id = ? AND is_active = TRUE",
            (*changes.values(), user_id, channel_id),
        )
        conn.commit()
        return cursor.rowcount > 0
    finally:
        conn.close()


def enabled_channels() -> List[Dict]:
    """Every active channel with reuse turned on: [{user_id, channel_id, channel_name}]."""
    conn = Database.get_connection()
    try:
        rows = conn.execute(
            '''SELECT user_id, channel_id, channel_name FROM user_channels
               WHERE is_active = TRUE AND evergreen_enabled = 1 ORDER BY user_id, id'''
        ).fetchall()
    finally:
        conn.close()
    return [{'user_id': u, 'channel_id': c, 'channel_name': n or c} for u, c, n in rows]


# --- marking posts --------------------------------------------------------------------


def notice_toggle(user_id: int, post_id: int, channel_id, is_recurring) -> Optional[bool]:
    """For the "published" notice: None when it carries no reuse toggle (the channel has
    reuse off, or the post is recurring), else whether the post is marked for reuse."""
    if is_recurring or not channel_id:
        return None
    settings = get_settings(user_id, channel_id)
    if not settings or not settings['enabled']:
        return None
    return post_reuse(user_id, post_id)


def post_reuse(user_id: int, post_id: int) -> Optional[bool]:
    """Whether one of the user's posts is marked for reuse; None when it is not theirs or is deleted."""
    conn = Database.get_connection()
    try:
        row = conn.execute(
            "SELECT COALESCE(evergreen, 0) FROM posts WHERE id = ? AND user_id = ? AND status != 'deleted'",
            (post_id, user_id),
        ).fetchone()
    finally:
        conn.close()
    return None if row is None else bool(row[0])


def set_post_reuse(user_id: int, post_id: int, on: bool) -> Optional[bool]:
    """Mark or unmark one of the user's posts for reuse.

    Returns the new value, or None when the post is not the user's, is deleted
    or is recurring (a recurring post repeats on its own).
    """
    conn = Database.get_connection()
    try:
        cursor = conn.execute(
            '''UPDATE posts SET evergreen = ?
               WHERE id = ? AND user_id = ? AND status != 'deleted' AND NOT COALESCE(is_recurring, 0)''',
            (1 if on else 0, post_id, user_id),
        )
        conn.commit()
        return bool(on) if cursor.rowcount > 0 else None
    finally:
        conn.close()


def set_channel_reuse(user_id: int, channel_id: str, on: bool) -> int:
    """Mark (or unmark) every published, non-recurring post of the channel; returns how many changed."""
    conn = Database.get_connection()
    try:
        cursor = conn.execute(
            '''UPDATE posts SET evergreen = ?
               WHERE user_id = ? AND channel_id = ? AND status = 'posted'
                 AND NOT COALESCE(is_recurring, 0) AND COALESCE(evergreen, 0) != ?''',
            (1 if on else 0, user_id, channel_id, 1 if on else 0),
        )
        conn.commit()
        return cursor.rowcount
    finally:
        conn.close()


# --- media check ------------------------------------------------------------------------


def _posts_columns(conn) -> set:
    return {row[1] for row in conn.execute("PRAGMA table_info(posts)").fetchall()}


def _file_on_disk(path) -> bool:
    on_disk = Database._media_path_on_disk(path)
    return on_disk is not None and os.path.isfile(on_disk)


def media_available(row: Dict) -> bool:
    """Whether a post's media can still be sent: each file exists or has a Telegram file id.

    `row` holds file_path, media_type, media_bundle_json and, where the posts
    table has the column, file_id. A post with no media file at all is
    sendable only as a text post.
    """
    bundle = row.get('media_bundle_json')
    if bundle:
        try:
            items = json.loads(bundle)
        except (TypeError, ValueError):
            return False
        if not isinstance(items, list) or not items:
            return False
        return all(
            isinstance(item, dict) and (item.get('file_id') or _file_on_disk(item.get('file_path')))
            for item in items
        )
    if row.get('file_id'):
        return True
    if row.get('file_path'):
        return _file_on_disk(row['file_path'])
    return row.get('media_type') == 'text'


def reuse_state(user_id: int, post_id: int) -> Optional[Dict]:
    """For the board: {on, allowed, channel_on, media_ok} of one of the user's posts, None if not theirs.

    allowed: the post can be marked (not recurring); channel_on: its channel has
    reuse turned on; media_ok: its media can still be sent.
    """
    conn = Database.get_connection()
    try:
        columns = ['file_path', 'media_type', 'media_bundle_json', 'channel_id', 'is_recurring', 'evergreen']
        if 'file_id' in _posts_columns(conn):
            columns.append('file_id')
        values = conn.execute(
            f"SELECT {', '.join(columns)} FROM posts WHERE id = ? AND user_id = ? AND status != 'deleted'",
            (post_id, user_id),
        ).fetchone()
    finally:
        conn.close()
    if values is None:
        return None
    row = dict(zip(columns, values))
    settings = get_settings(user_id, row['channel_id']) if row['channel_id'] else None
    return {
        'on': bool(row['evergreen']),
        'allowed': not row['is_recurring'],
        'channel_on': bool(settings and settings['enabled']),
        'media_ok': media_available(row),
    }


def _reuse_candidates(conn, user_id: int, channel_id: str) -> List[Dict]:
    """The channel's published posts marked for reuse, with what the media check needs."""
    columns = ['id', 'file_path', 'media_type', 'media_bundle_json', 'posted_at']
    if 'file_id' in _posts_columns(conn):  # added by another feature; not every database has it
        columns.append('file_id')
    rows = conn.execute(
        f'''SELECT {", ".join(columns)} FROM posts
            WHERE user_id = ? AND channel_id = ? AND status = 'posted' AND evergreen = 1
              AND NOT COALESCE(is_recurring, 0)''',
        (user_id, channel_id),
    ).fetchall()
    return [dict(zip(columns, row)) for row in rows]


def _ready(candidates: List[Dict], min_days: int, now: datetime) -> List[Dict]:
    """The candidates that may go out again, longest-unpublished first."""
    cutoff = now - timedelta(days=min_days)
    ready = []
    for row in candidates:
        posted_at = parse_dt(row['posted_at'], naive_tz='utc')
        if posted_at is None or posted_at > cutoff or not media_available(row):
            continue
        ready.append((posted_at, row['id'], row))
    ready.sort(key=lambda entry: (entry[0], entry[1]))
    return [row for _posted, _id, row in ready]


def channel_summary(user_id: int, channel_id: str, now: Optional[datetime] = None) -> Dict:
    """{marked, ready, upcoming} for the channel's settings screen.

    marked: published posts marked for reuse; ready: those that could go back now;
    upcoming: the channel's posts still to go (queued, scheduled or being sent).
    """
    now = now or get_current_kyiv_time()
    settings = get_settings(user_id, channel_id) or {'min_days': DEFAULT_MIN_DAYS}
    conn = Database.get_connection()
    try:
        candidates = _reuse_candidates(conn, user_id, channel_id)
        upcoming = _upcoming(conn, user_id, channel_id)
    finally:
        conn.close()
    ready = _ready(candidates, settings['min_days'], now)
    return {'marked': len(candidates), 'ready': len(ready), 'upcoming': upcoming}


def _upcoming(conn, user_id: int, channel_id: str) -> int:
    return conn.execute(
        "SELECT COUNT(*) FROM posts WHERE user_id = ? AND channel_id = ? AND status IN ('pending', 'sending')",
        (user_id, channel_id),
    ).fetchone()[0]


# --- refill ---------------------------------------------------------------------------


def refill_queue(user_id: int, channel_id: str, now: Optional[datetime] = None) -> Dict:
    """Top the channel's queue up to its threshold with posts marked for reuse.

    Returns {"post_ids": [re-queued ids, oldest publication first], "upcoming":
    posts that were left before the refill, "threshold", "channel_name"}. Nothing
    happens when reuse is off, the channel is not the user's, or the queue is not
    low. The count and the writes run in one write transaction, so two refills
    never both top up the same queue.
    """
    now = now or get_current_kyiv_time()
    settings = get_settings(user_id, channel_id)
    result = {'post_ids': [], 'upcoming': None, 'threshold': None,
              'channel_name': settings['channel_name'] if settings else channel_id}
    if not settings or not settings['enabled']:
        return result
    result['threshold'] = settings['threshold']
    conn = Database.get_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        upcoming = _upcoming(conn, user_id, channel_id)
        result['upcoming'] = upcoming
        wanted = settings['threshold'] - upcoming
        if wanted <= 0:
            conn.rollback()
            return result
        chosen = _ready(_reuse_candidates(conn, user_id, channel_id), settings['min_days'], now)[:wanted]
        if not chosen:
            conn.rollback()
            return result
        # Behind everything already queued (the queue runs in COALESCE(sort_key, id) order)
        # and behind any upload already saved, whose key is its id.
        queued_last = conn.execute(
            "SELECT MAX(COALESCE(sort_key, id)) FROM posts "
            "WHERE user_id = ? AND status = 'pending' AND scheduled_time IS NULL",
            (user_id,),
        ).fetchone()[0]
        last_key = max(queued_last or 0, conn.execute("SELECT MAX(id) FROM posts").fetchone()[0] or 0)
        for offset, row in enumerate(chosen, start=1):
            cursor = conn.execute(
                '''UPDATE posts
                   SET status = 'pending', scheduled_time = NULL, retry_count = 0, failure_reason = NULL,
                       last_retry_at = NULL, cleanup_date = NULL, deleted_from_status = NULL, sort_key = ?
                   WHERE id = ? AND status = 'posted' AND evergreen = 1''',
                (last_key + offset, row['id']),
            )
            if cursor.rowcount:
                result['post_ids'].append(row['id'])
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    if result['post_ids']:
        logger.info(
            f"Evergreen: re-queued posts {result['post_ids']} for user {user_id} in channel {channel_id} "
            f"({upcoming} left, threshold {settings['threshold']})"
        )
    return result
