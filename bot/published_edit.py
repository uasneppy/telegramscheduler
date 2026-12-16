"""Change the caption of a post that is already in its channel (Bigger feature 6).

Used by the bot (a published post's view and the "published" notice) and by the web
board's edit panel. The post must be the user's, published ('posted') and have its
message id stored (Database.save_published_message). The new caption is sent with
editMessageCaption (an album's caption is on its first message) or, for a text-only
post, editMessageText; the channel's signature is added as the publisher adds it.
Only after Telegram accepted the edit (or said nothing changed) is the post's
stored caption replaced, so the board and the bot show what is in the channel.

Telegram's refusals come back as PublishedEditError with a short code and a plain
message for the user: gone (deleted in the channel), too_old (Telegram no longer
lets the bot edit it), forbidden (no rights in the channel), too_long, busy (flood
control), network, telegram (anything else).
"""

import json
import logging
from typing import Dict, List, Optional

from telegram import MessageEntity
from telegram.error import BadRequest, ChatMigrated, Forbidden, NetworkError, RetryAfter, TelegramError

from .channel_options import EDIT_CAPTION_ABOVE_SUPPORTED, get_channel_options
from .database import Database
from .utils import message_link

logger = logging.getLogger(__name__)

CAPTION_LIMIT = 1024
TEXT_LIMIT = 4096
# Media whose caption can sit above it (editMessageCaption's show_caption_above_media)
_ABOVE_TYPES = ('photo', 'video', 'animation', 'album')


class PublishedEditError(Exception):
    """A published post's caption could not be changed; `code` says why, `message` tells the user."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _is_text_post(post: Dict) -> bool:
    return post.get('media_type') == 'text'


def caption_limit(post: Dict) -> int:
    return TEXT_LIMIT if _is_text_post(post) else CAPTION_LIMIT


def published_target(user_id: int, post_id: int) -> Dict:
    """The user's published post and where it is: {'post', 'published', 'link'}.

    Raises PublishedEditError: not_found, not_published (queued, failed, ...) or
    no_message (published before message ids were stored).
    """
    post = Database.get_post_by_id(post_id)
    if not post or post.get('user_id') != user_id or post.get('status') == 'deleted':
        raise PublishedEditError('not_found', "Post not found.")
    if post.get('status') != 'posted':
        raise PublishedEditError('not_published', "This post hasn't been published, so there is nothing to "
                                                  "change in the channel.")
    published = Database.get_published_message(post_id)
    if not published:
        raise PublishedEditError('no_message', "The bot didn't record which message this post became "
                                               "(it was published by an older version), so it can't edit it.")
    return {'post': post, 'published': published,
            'link': message_link(published['chat_id'], published['message_id'])}


def _entities(data: Optional[List[Dict]]) -> Optional[List[MessageEntity]]:
    if not data:
        return None
    return [MessageEntity(type=e['type'], offset=e['offset'], length=e['length'], url=e.get('url'),
                          language=e.get('language'), custom_emoji_id=e.get('custom_emoji_id'))
            for e in data]


def _with_signature(text: Optional[str], signature: Optional[str], limit: int) -> str:
    """The text as the publisher sends it: the signature after a blank line, when it fits."""
    base = text or ""
    if not signature:
        return base
    combined = f"{base}\n\n{signature}" if base else signature
    return combined if len(combined) <= limit else base


def _refusal(error: TelegramError) -> PublishedEditError:
    text = str(error)
    low = text.lower()
    if isinstance(error, RetryAfter):
        return PublishedEditError('busy', "Telegram asked the bot to slow down. Try again in a minute.")
    if isinstance(error, (Forbidden, ChatMigrated)) or any(
            part in low for part in ("not enough rights", "chat_admin_required", "have no rights",
                                     "chat not found", "need administrator rights")):
        return PublishedEditError('forbidden', "The bot can't edit posts in this channel any more. Check that it "
                                               "is still an admin there with the right to post and edit messages.")
    if any(part in low for part in ("message to edit not found", "message_id_invalid", "message not found")):
        return PublishedEditError('gone', "This post is no longer in the channel (it was deleted there), "
                                          "so it can't be edited.")
    if "can't be edited" in low or "message_edit_time_expired" in low:
        return PublishedEditError('too_old', "Telegram no longer lets the bot edit this post.")
    if "too long" in low or "too_long" in low:
        return PublishedEditError('too_long', "Telegram says the caption is too long.")
    if isinstance(error, NetworkError) and not isinstance(error, BadRequest):
        return PublishedEditError('network', "Couldn't reach Telegram. Try again in a moment.")
    return PublishedEditError('telegram', f"Telegram refused the edit: {text}")


def _store_caption(user_id: int, post_id: int, text: Optional[str], entities: Optional[List[Dict]]) -> None:
    conn = Database.get_connection()
    try:
        conn.execute(
            "UPDATE posts SET description = ?, caption_entities = ? "
            "WHERE id = ? AND user_id = ? AND status = 'posted'",
            (text, json.dumps(entities) if entities else None, post_id, user_id)
        )
        conn.commit()
    finally:
        conn.close()


async def edit_published_caption(bot, user_id: int, post_id: int, text: Optional[str],
                                 entities: Optional[List[Dict]] = None) -> Dict:
    """Put a new caption (plain text plus entity dicts) on the user's published post.

    Returns {'changed': bool, 'link': str|None}; changed is False when Telegram
    said the post already reads like that. Raises PublishedEditError.
    """
    target = published_target(user_id, post_id)
    post, published = target['post'], target['published']
    text = text or None
    if not text:
        entities = None
    limit = caption_limit(post)
    if text and len(text) > limit:
        raise PublishedEditError('too_long', f"The caption is {len(text)} characters long; the limit is {limit}.")
    if _is_text_post(post) and not text:
        raise PublishedEditError('too_long', "A text post can't be empty.")

    channel_id = post.get('channel_id')
    signature = Database.get_channel_signature(user_id, channel_id) if channel_id else None
    full_text = _with_signature(text, signature, limit)
    chat_id, message_id = published['chat_id'], published['message_id']
    try:
        if _is_text_post(post):
            await bot.edit_message_text(chat_id=chat_id, message_id=message_id, text=full_text,
                                        entities=_entities(entities))
        else:
            extra = {}
            if (EDIT_CAPTION_ABOVE_SUPPORTED and post.get('media_type') in _ABOVE_TYPES
                    and get_channel_options(user_id, channel_id).get('caption_above')):
                # Left out, Telegram would move the caption back below the media
                extra['show_caption_above_media'] = True
            await bot.edit_message_caption(chat_id=chat_id, message_id=message_id, caption=full_text,
                                           caption_entities=_entities(entities), **extra)
        changed = True
    except TelegramError as e:
        if "message is not modified" in str(e).lower():
            changed = False
        else:
            logger.warning(f"Editing published post {post_id} failed: {e}")
            raise _refusal(e) from None
    _store_caption(user_id, post_id, text, entities)
    logger.info(f"User {user_id} edited the caption of published post {post_id} (changed={changed})")
    return {'changed': changed, 'link': target['link']}
