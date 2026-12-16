"""Shared imports and module-level state for all handler modules."""

"""
Telegram bot handlers for different commands and interactions
"""

import os
import json
import logging
from datetime import datetime, timedelta
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, MessageEntity
from telegram.ext import ContextTypes

from ..database import Database
from ..scheduler import PostScheduler
from ..caption_recovery import handle_recover_captions_command, handle_recover_captions_interactive
from ..utils import (
    generate_unique_filename, save_media, calculate_schedule_times,
    format_schedule_summary, parse_schedule_input, get_current_kyiv_time,
    parse_date_input, calculate_custom_date_schedule, generate_mini_calendar,
    format_daily_schedule, get_calendar_navigation_dates, get_media_icon,
    calculate_evenly_distributed_schedule, parse_bulk_edit_input,
    get_kyiv_timezone, escape_markdown, delete_media_file
)
import asyncio
from config import BotStates, CHANNEL_ID

logger = logging.getLogger(__name__)

# Ensure BotStates is properly imported at module level
if not hasattr(BotStates, 'WAITING_BULK_EDIT_INPUT'):
    logger.error("BotStates.WAITING_BULK_EDIT_INPUT not found - check config.py")
    # Add fallback
    BotStates.WAITING_BULK_EDIT_INPUT = "waiting_bulk_edit_input"

BOT_STARTED_AT = datetime.now()


NOTIFY_MODE_LABELS = {
    'all': '📣 Every post',
    'digest': '📮 Daily digest',
    'errors': '🔕 Errors only',
}


# Telegram's limit for a media caption (sendPhoto, sendMediaGroup, ...)
CAPTION_MAX_LENGTH = 1024


def caption_length_error(text):
    """None if text fits in a Telegram caption, else a Markdown reply saying how long it is.

    Telegram rejects captions over 1024 characters only when the post is
    published, so every caption the user types is checked when it is entered.
    """
    if text and len(text) > CAPTION_MAX_LENGTH:
        return (
            "❌ *Caption too long!*\n\n"
            f"Telegram captions can be at most {CAPTION_MAX_LENGTH} characters.\n"
            f"Yours is {len(text)} characters ({len(text) - CAPTION_MAX_LENGTH} too many).\n\n"
            "Please send a shorter caption."
        )
    return None


def entities_to_json(entities):
    """Serialize Telegram message entities for the posts.caption_entities column (None if none)."""
    if not entities:
        return None
    return json.dumps([
        {'type': e.type, 'offset': e.offset, 'length': e.length,
         'url': getattr(e, 'url', None), 'user': e.user.id if getattr(e, 'user', None) else None,
         'language': getattr(e, 'language', None), 'custom_emoji_id': getattr(e, 'custom_emoji_id', None)}
        for e in entities
    ])


def is_storage_quota_error(error):
    """True for the per-user storage quota rejection raised by save_media / save_media_streaming."""
    return str(error).startswith("Storage quota reached")


def discard_unused_upload(file_path):
    """Delete an uploaded file that no post uses, e.g. because its row was never created.

    Returns True if a file was removed. A file still referenced by any post
    (directly or inside an album bundle) is left alone.
    """
    if not file_path or Database.media_file_in_use(file_path):
        return False
    return delete_media_file(file_path)


def discard_session_uploads(session_data):
    """Delete files the current step uploaded but never saved as a post; returns how many.

    Those are Guided-mode uploads that have no post yet and a recurring upload
    still waiting for its description. Files that belong to a post are kept.
    """
    if not session_data:
        return 0
    paths = [item.get('file_path') for item in session_data.get('media_items') or []
             if isinstance(item, dict) and 'post_id' not in item]
    paths.append(session_data.get('current_media_path'))
    return sum(1 for path in dict.fromkeys(p for p in paths if p) if discard_unused_upload(path))
