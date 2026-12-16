"""Shared helpers, constants and module-level state for the handler modules."""

import json
import logging
from datetime import datetime

from ..content import TEXT_MEDIA_TYPE, text_limit, text_post_length_error
from ..database import Database
from ..utils import delete_media_file

logger = logging.getLogger(__name__)

BOT_STARTED_AT = datetime.now()


NOTIFY_MODE_LABELS = {
    'all': '📣 Every post',
    'digest': '📮 Daily digest',
    'errors': '🔕 Errors only',
}


# Telegram's limit for a media caption (sendPhoto, sendMediaGroup, ...)
CAPTION_MAX_LENGTH = 1024


def _caption_length_message(text, bold_open, bold_close):
    if text and len(text) > CAPTION_MAX_LENGTH:
        return (
            f"❌ {bold_open}Caption too long!{bold_close}\n\n"
            f"Telegram captions can be at most {CAPTION_MAX_LENGTH} characters.\n"
            f"Yours is {len(text)} characters ({len(text) - CAPTION_MAX_LENGTH} too many).\n\n"
            "Please send a shorter caption."
        )
    return None


def caption_length_error(text):
    """None if text fits in a Telegram caption, else an HTML reply saying how long it is.

    Telegram rejects captions over 1024 characters only when the post is
    published, so every caption the user types is checked when it is entered.
    """
    return _caption_length_message(text, "<b>", "</b>")


def signature_fits(caption, signature, limit=CAPTION_MAX_LENGTH):
    """True if the channel signature can be appended to caption within the caption limit.

    Mirrors the publisher (PostScheduler), which appends "\n\n" + signature to
    the caption and skips the signature when the result would be too long
    (limit: 1024 for a caption, 4096 for a text post).
    """
    if not signature:
        return True
    combined = f"{caption}\n\n{signature}" if caption else signature
    return len(combined) <= limit


def signature_skip_note(user_id, channel_id, caption, media_type=None):
    """An HTML line for a caption saved for a channel whose signature it leaves no room for, else ""."""
    signature = Database.get_channel_signature(user_id, channel_id) if channel_id else None
    limit = text_limit(media_type)
    if signature_fits(caption, signature, limit):
        return ""
    room = limit - len(signature) - 2
    what = "text" if media_type == TEXT_MEDIA_TYPE else "caption"
    return (f"\n\n⚠️ With the channel's signature this {what} would be over {limit} "
            f"characters, so the post will be published without the signature. "
            f"Keep it to {room} characters to include it.")


def signature_skip_note_for_post(user_id, post_id, caption):
    """signature_skip_note for a saved post's channel."""
    post = Database.get_post_by_id(post_id)
    return signature_skip_note(user_id, post.get('channel_id'), caption, post.get('media_type')) if post else ""


def post_text_error(post, text):
    """None if text may be the saved post's new caption (or a text post's new text), else an HTML reply.

    A media caption is at most 1024 characters and may be removed (text None/empty);
    a text post's text is at most 4096 characters and can't be removed.
    """
    if post and post.get('media_type') == TEXT_MEDIA_TYPE:
        if not text or not text.strip():
            return "❌ A text post needs its text. Send the new text instead."
        return text_post_length_error(text)
    return caption_length_error(text)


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
