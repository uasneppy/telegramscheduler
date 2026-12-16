"""Per-channel publishing options, per-post overrides and auto-delete records.

A channel's options are its defaults for every post published there:

    silent          send without a notification sound (disable_notification)
    protect         protected content: no forwarding or saving (protect_content)
    spoiler         spoiler blur on photos, videos and animations (has_spoiler)
    caption_above   caption above the media (show_caption_above_media)
    pin             'off', 'silent' (pin without a notification) or 'notify'
    delete_after    minutes after publishing to delete the post, None = never

A post may override spoiler, pin and delete_after (NULL in its row = the channel's
value; delete_after 0 = never). The publisher asks publish_options() for a post's
effective options and send_kwargs() / album_kwargs() / album_item_kwargs() for the
extra Bot API arguments; arguments are passed only when an option is on, so a
channel with no options sends exactly what it sent before.

show_caption_above_media needs python-telegram-bot 21.3 or newer (Bot API 7.3).
On an older library the option is stored but not sent (CAPTION_ABOVE_SUPPORTED).

Auto-delete: after a publish, one scheduled_deletions row per publish holds the
chat, every message id (all of an album) and the due time; PostScheduler arms a
job per row and re-arms pending rows at startup.
"""

import inspect
import json
import logging
import re
from datetime import datetime, timedelta
from typing import Dict, List, Optional

from telegram import Bot, InputMediaPhoto

from .database import Database, kyiv_now_iso, parse_dt, serialize_dt

logger = logging.getLogger(__name__)

PIN_MODES = ('off', 'silent', 'notify')
PIN_LABELS = {'off': "off", 'silent': "pin silently", 'notify': "pin and notify"}

# Quick choices for auto-delete, in minutes
DELETE_AFTER_CHOICES = (60, 6 * 60, 24 * 60, 48 * 60, 7 * 24 * 60)
# A custom delay is between one minute and 30 days
DELETE_AFTER_MIN_MINUTES = 1
DELETE_AFTER_MAX_MINUTES = 30 * 24 * 60
# Telegram's documented limit: a message can only be deleted for everyone while it is
# under 48 hours old. In a channel a bot admin with the "Delete messages" right can
# usually delete older posts too, but not always.
TELEGRAM_DELETE_WINDOW_MINUTES = 48 * 60

# Media types that take a spoiler blur and a caption above the media
_SPOILER_TYPES = ('photo', 'video', 'animation')
_ALBUM_SPOILER_TYPES = ('photo', 'document_image', 'video', 'document_video')

CHANNEL_DEFAULTS = {
    'silent': False,
    'protect': False,
    'spoiler': False,
    'caption_above': False,
    'pin': 'off',
    'delete_after': None,
}

_CHANNEL_COLUMNS = {
    'silent': 'opt_silent',
    'protect': 'opt_protect',
    'spoiler': 'opt_spoiler',
    'caption_above': 'opt_caption_above',
    'pin': 'opt_pin',
    'delete_after': 'opt_delete_after_minutes',
}
_POST_COLUMNS = {
    'spoiler': 'opt_spoiler',
    'pin': 'opt_pin',
    'delete_after': 'opt_delete_after_minutes',
}
TOGGLES = ('silent', 'protect', 'spoiler', 'caption_above')


def _supports(callable_, name: str) -> bool:
    try:
        return name in inspect.signature(callable_).parameters
    except (TypeError, ValueError):
        return False


CAPTION_ABOVE_SUPPORTED = (_supports(Bot.send_photo, 'show_caption_above_media')
                           and _supports(InputMediaPhoto.__init__, 'show_caption_above_media'))
EDIT_CAPTION_ABOVE_SUPPORTED = _supports(Bot.edit_message_caption, 'show_caption_above_media')


# --- reading and writing options ---------------------------------------------------


def _channel_from_row(row) -> Dict:
    if row is None:
        return dict(CHANNEL_DEFAULTS)
    silent, protect, spoiler, above, pin, delete_after = row
    return {
        'silent': bool(silent),
        'protect': bool(protect),
        'spoiler': bool(spoiler),
        'caption_above': bool(above),
        'pin': pin if pin in PIN_MODES else 'off',
        'delete_after': delete_after if isinstance(delete_after, int) and delete_after > 0 else None,
    }


def get_channel_options(user_id: int, channel_id) -> Dict:
    """The channel's options (defaults for a channel the user doesn't have)."""
    if channel_id is None:
        return dict(CHANNEL_DEFAULTS)
    conn = Database.get_connection()
    try:
        row = conn.execute(
            'SELECT opt_silent, opt_protect, opt_spoiler, opt_caption_above, opt_pin, opt_delete_after_minutes '
            'FROM user_channels WHERE user_id = ? AND channel_id = ? AND is_active = TRUE',
            (user_id, str(channel_id))
        ).fetchone()
    finally:
        conn.close()
    return _channel_from_row(row)


def set_channel_option(user_id: int, channel_id: str, key: str, value) -> bool:
    """Set one channel option; True if the user has the channel."""
    column = _CHANNEL_COLUMNS[key]
    value = _checked_value(key, value, for_post=False)
    conn = Database.get_connection()
    try:
        cursor = conn.execute(
            f'UPDATE user_channels SET {column} = ? WHERE user_id = ? AND channel_id = ? AND is_active = TRUE',
            (value, user_id, channel_id)
        )
        conn.commit()
        return cursor.rowcount > 0
    finally:
        conn.close()


def _checked_value(key: str, value, for_post: bool):
    """The value as stored, or ValueError for one the column can't take."""
    if key in TOGGLES:
        if for_post and value is None:
            return None
        return 1 if value else 0
    if key == 'pin':
        if value is None and for_post:
            return None
        if value not in PIN_MODES:
            raise ValueError(f"Unknown pin mode: {value!r}")
        return value
    if key == 'delete_after':
        if value is None:
            return None
        if not isinstance(value, int) or isinstance(value, bool):
            raise ValueError("delete_after must be whole minutes")
        if value == 0:
            return 0 if for_post else None
        if not DELETE_AFTER_MIN_MINUTES <= value <= DELETE_AFTER_MAX_MINUTES:
            raise ValueError("delete_after is out of range")
        return value
    raise KeyError(key)


def get_post_overrides(post_id: int) -> Dict:
    """The post's own option values: {'spoiler', 'pin', 'delete_after'}, None where it has none."""
    conn = Database.get_connection()
    try:
        row = conn.execute('SELECT opt_spoiler, opt_pin, opt_delete_after_minutes FROM posts WHERE id = ?',
                           (post_id,)).fetchone()
    finally:
        conn.close()
    if row is None:
        return {'spoiler': None, 'pin': None, 'delete_after': None}
    spoiler, pin, delete_after = row
    return {
        'spoiler': None if spoiler is None else bool(spoiler),
        'pin': pin if pin in PIN_MODES else None,
        'delete_after': delete_after if isinstance(delete_after, int) and delete_after >= 0 else None,
    }


def set_post_override(user_id: int, post_id: int, key: str, value) -> bool:
    """Set (None: clear) one override on the user's post while it is still pending; True if it was."""
    column = _POST_COLUMNS[key]
    value = _checked_value(key, value, for_post=True)
    conn = Database.get_connection()
    try:
        cursor = conn.execute(
            f"UPDATE posts SET {column} = ? WHERE id = ? AND user_id = ? AND status = 'pending'",
            (value, post_id, user_id)
        )
        conn.commit()
        return cursor.rowcount > 0
    finally:
        conn.close()


def effective_options(channel: Dict, overrides: Optional[Dict]) -> Dict:
    """The channel's options with the post's overrides applied."""
    options = dict(channel)
    overrides = overrides or {}
    if overrides.get('spoiler') is not None:
        options['spoiler'] = overrides['spoiler']
    if overrides.get('pin') is not None:
        options['pin'] = overrides['pin']
    if overrides.get('delete_after') is not None:
        options['delete_after'] = overrides['delete_after'] or None
    return options


def publish_options(post_id: int, user_id: int, channel_id) -> Dict:
    """The options a post is published with. Never raises: on a read error, the defaults."""
    try:
        return effective_options(get_channel_options(user_id, channel_id), get_post_overrides(post_id))
    except Exception as e:
        logger.error(f"Post {post_id}: could not read publishing options, using defaults: {e}")
        return dict(CHANNEL_DEFAULTS)


# --- Bot API arguments ---------------------------------------------------------------


def send_kwargs(options: Optional[Dict], media_type: str) -> Dict:
    """Extra arguments for a single send (send_photo, send_video, ...); only options that are on."""
    if not options:
        return {}
    extra = {}
    if options.get('silent'):
        extra['disable_notification'] = True
    if options.get('protect'):
        extra['protect_content'] = True
    if media_type in _SPOILER_TYPES:
        if options.get('spoiler'):
            extra['has_spoiler'] = True
        if options.get('caption_above') and CAPTION_ABOVE_SUPPORTED:
            extra['show_caption_above_media'] = True
    return extra


def album_kwargs(options: Optional[Dict]) -> Dict:
    """Extra arguments for send_media_group."""
    if not options:
        return {}
    extra = {}
    if options.get('silent'):
        extra['disable_notification'] = True
    if options.get('protect'):
        extra['protect_content'] = True
    return extra


def album_item_kwargs(options: Optional[Dict], media_type: str, first: bool) -> Dict:
    """Extra arguments for one album item's InputMedia (the caption sits on the first)."""
    if not options or media_type not in _ALBUM_SPOILER_TYPES:
        return {}
    extra = {}
    if options.get('spoiler'):
        extra['has_spoiler'] = True
    if first and options.get('caption_above') and CAPTION_ABOVE_SUPPORTED:
        extra['show_caption_above_media'] = True
    return extra


# --- wording --------------------------------------------------------------------------


def describe_minutes(minutes: Optional[int]) -> str:
    """'never', '90 min', '6 h', '7 d', '1 d 6 h'."""
    if not minutes:
        return "never"
    days, rest = divmod(minutes, 24 * 60)
    hours, mins = divmod(rest, 60)
    if not days and not hours:
        return f"{mins} min"
    parts = []
    if days:
        parts.append(f"{days} d")
    if hours:
        parts.append(f"{hours} h")
    if mins:
        parts.append(f"{mins} min")
    return " ".join(parts)


_DURATION_PART = re.compile(r"(\d+)\s*(days?|hours?|minutes?|mins?|d|h|m)?", re.IGNORECASE)


def parse_duration_minutes(text: str) -> Optional[int]:
    """Minutes from '90m', '3h', '2d', '1d 6h', '1h30m' or a bare number of hours; None if unreadable."""
    text = (text or "").strip().lower().replace(",", " ")
    if not text or len(text) > 40:
        return None
    position, total, matched = 0, 0, False
    for match in _DURATION_PART.finditer(text):
        if text[position:match.start()].strip():
            return None
        number = int(match.group(1))
        if number > 100000:
            return None
        unit = (match.group(2) or 'h')[0]
        total += number * {'d': 24 * 60, 'h': 60, 'm': 1}[unit]
        position = match.end()
        matched = True
    if not matched or text[position:].strip():
        return None
    return total


# --- auto-delete records -------------------------------------------------------------


def add_deletion(post_id: Optional[int], user_id: int, chat_id: int, message_ids: List[int],
                 due_at: datetime) -> int:
    """Record that these messages are to be deleted at due_at; returns the record's id."""
    conn = Database.get_connection()
    try:
        cursor = conn.execute(
            'INSERT INTO scheduled_deletions (post_id, user_id, chat_id, message_ids_json, due_at, status, '
            'attempts, created_at) VALUES (?, ?, ?, ?, ?, ?, 0, ?)',
            (post_id, user_id, int(chat_id), json.dumps([int(m) for m in message_ids]),
             serialize_dt(due_at), 'pending', kyiv_now_iso())
        )
        conn.commit()
        return cursor.lastrowid
    finally:
        conn.close()


def _deletion_from_row(row) -> Dict:
    deletion_id, post_id, user_id, chat_id, ids_json, due_at, status, attempts, error = row
    try:
        message_ids = [int(m) for m in json.loads(ids_json)]
    except (ValueError, TypeError):
        message_ids = []
    return {'id': deletion_id, 'post_id': post_id, 'user_id': user_id, 'chat_id': chat_id,
            'message_ids': message_ids, 'due_at': parse_dt(due_at), 'status': status,
            'attempts': attempts or 0, 'error': error}


_DELETION_FIELDS = 'id, post_id, user_id, chat_id, message_ids_json, due_at, status, attempts, error'


def get_deletion(deletion_id: int) -> Optional[Dict]:
    conn = Database.get_connection()
    try:
        row = conn.execute(f'SELECT {_DELETION_FIELDS} FROM scheduled_deletions WHERE id = ?',
                           (deletion_id,)).fetchone()
    finally:
        conn.close()
    return _deletion_from_row(row) if row else None


def pending_deletions() -> List[Dict]:
    """Every deletion still to do, the earliest first."""
    conn = Database.get_connection()
    try:
        rows = conn.execute(
            f"SELECT {_DELETION_FIELDS} FROM scheduled_deletions WHERE status = 'pending' ORDER BY due_at, id"
        ).fetchall()
    finally:
        conn.close()
    return [_deletion_from_row(row) for row in rows]


def finish_deletion(deletion_id: int, status: str, error: Optional[str] = None) -> bool:
    """'pending' -> 'done' or 'failed'; False if it was no longer pending."""
    conn = Database.get_connection()
    try:
        cursor = conn.execute(
            "UPDATE scheduled_deletions SET status = ?, error = ? WHERE id = ? AND status = 'pending'",
            (status, error, deletion_id)
        )
        conn.commit()
        return cursor.rowcount > 0
    finally:
        conn.close()


def postpone_deletion(deletion_id: int, due_at: datetime, error: str) -> int:
    """Count a failed attempt and move the due time; returns the attempts made so far."""
    conn = Database.get_connection()
    try:
        conn.execute(
            "UPDATE scheduled_deletions SET attempts = attempts + 1, due_at = ?, error = ? "
            "WHERE id = ? AND status = 'pending'",
            (serialize_dt(due_at), error, deletion_id)
        )
        conn.commit()
        row = conn.execute('SELECT attempts FROM scheduled_deletions WHERE id = ?', (deletion_id,)).fetchone()
    finally:
        conn.close()
    return row[0] if row else 0


def due_time(published_at: datetime, minutes: int) -> datetime:
    return published_at + timedelta(minutes=minutes)
