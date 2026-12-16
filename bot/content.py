"""Post content beyond one stored file: text posts, Telegram file ids and link buttons.

- A text post is a posts row with media_type 'text', no file (file_path NULL), its text
  in description and its formatting in caption_entities. It is published with
  sendMessage (up to 4096 characters, link previews as Telegram shows them by default).
- A single post keeps the Telegram file id of the media it came from (file_id,
  file_unique_id); an album keeps each item's id in media_bundle_json. Posts are sent
  by id first, which needs no upload, and by the local file when Telegram refuses the
  id. A file over the 20 MB a bot may download is never stored locally: its post is
  sent by id only.
- Link buttons (buttons_json) are rows of {"text", "url"}; Telegram has no buttons on
  albums.
"""

import json
import logging
import os
import re
from typing import List, Optional, Tuple
from urllib.parse import urlsplit

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, MessageEntity
from telegram.error import BadRequest

logger = logging.getLogger(__name__)

TEXT_MEDIA_TYPE = 'text'
# Telegram's limits: a message's text, and a media caption
TEXT_MAX_LENGTH = 4096
CAPTION_MAX_LENGTH = 1024
# Bots may download files of at most 20 MB (getFile)
BOT_DOWNLOAD_LIMIT = 20 * 1024 * 1024


def is_text_post(post) -> bool:
    return bool(post) and (post.get('media_type') if isinstance(post, dict) else post) == TEXT_MEDIA_TYPE


def text_limit(media_type) -> int:
    """How long a post's text may be: a text post's message, or a media caption."""
    return TEXT_MAX_LENGTH if media_type == TEXT_MEDIA_TYPE else CAPTION_MAX_LENGTH


def text_post_length_error(text) -> Optional[str]:
    """None if text fits in one Telegram message, else an HTML reply saying how long it is."""
    if text and len(text) > TEXT_MAX_LENGTH:
        return (f"❌ <b>Text too long!</b>\n\nA text post can be at most {TEXT_MAX_LENGTH} characters.\n"
                f"Yours is {len(text)} characters ({len(text) - TEXT_MAX_LENGTH} too many).")
    return None


def entities_from_json(entities_json) -> Optional[List[MessageEntity]]:
    """The stored caption_entities JSON as MessageEntity objects (None if none or unreadable)."""
    if not entities_json:
        return None
    try:
        data = json.loads(entities_json) if isinstance(entities_json, str) else entities_json
        return [
            MessageEntity(type=e['type'], offset=e['offset'], length=e['length'], url=e.get('url'),
                          language=e.get('language'), custom_emoji_id=e.get('custom_emoji_id'))
            for e in data
        ] or None
    except (ValueError, TypeError, KeyError) as e:
        logger.warning(f"Unreadable caption entities: {e}")
        return None


# --- Telegram file ids --------------------------------------------------------------------

def message_media(message, media_type):
    """The PhotoSize/Video/Document/... of a message for one upload media type, or None."""
    if message is None:
        return None
    if media_type == 'photo':
        photos = getattr(message, 'photo', None)
        return photos[-1] if photos else None
    if media_type in ('document', 'document_image', 'document_video'):
        return getattr(message, 'document', None)
    if media_type in ('video', 'audio', 'animation'):
        return getattr(message, media_type, None)
    return None


def message_file_ids(message, media_type) -> Tuple[Optional[str], Optional[str]]:
    """(file_id, file_unique_id) of the media a message carries for media_type."""
    media = message_media(message, media_type)
    if media is None:
        return None, None
    file_id = getattr(media, 'file_id', None)
    unique = getattr(media, 'file_unique_id', None)
    return (file_id if isinstance(file_id, str) else None), (unique if isinstance(unique, str) else None)


def too_big_to_download(media) -> bool:
    """True for a file the Bot API won't let the bot download (over 20 MB)."""
    size = getattr(media, 'file_size', None)
    return isinstance(size, int) and size > BOT_DOWNLOAD_LIMIT


def is_too_big_error(error) -> bool:
    """True for getFile's refusal of a file over 20 MB."""
    return 'file is too big' in str(error).lower()


_FILE_ID_REJECTIONS = (
    'file identifier', 'file_id', 'file reference', 'remote file', 'wrong type of the web page content',
    'media_empty', "can't use file of type", 'failed to get http url content', 'wrong padding',
)


def file_id_rejected(error) -> bool:
    """True when Telegram refused a send because of the file id itself (expired, from another bot, ...)."""
    return isinstance(error, BadRequest) and any(part in str(error).lower() for part in _FILE_ID_REJECTIONS)


def local_media_path(file_path) -> Optional[str]:
    """Where a stored media path is on disk if the file is there (legacy rows are relative to DATA_DIR)."""
    if not isinstance(file_path, str) or not file_path:
        return None
    from config import DATA_DIR
    path = file_path if os.path.isabs(file_path) else os.path.join(DATA_DIR, file_path)
    return path if os.path.exists(path) else None


def media_sources(file_path, file_id) -> list:
    """How a single post's media can be sent, in order: ('id', file_id), then ('path', local file)."""
    sources = []
    if file_id:
        sources.append(('id', file_id))
    path = local_media_path(file_path)
    if path:
        sources.append(('path', path))
    return sources


# Album items sent by file id: only photos and videos (a document's id can't be sent as a
# photo or video, and documents can't share an album with them)
ALBUM_ID_TYPES = ('photo', 'video')


def album_item_source(item: dict, by_id: bool):
    """('id', file_id) or ('path', local file) for one album item, or None if neither is usable."""
    if by_id and item.get('file_id') and item.get('media_type') in ALBUM_ID_TYPES:
        return ('id', item['file_id'])
    path = local_media_path(item.get('file_path'))
    return ('path', path) if path else None


def album_has_ids(items) -> bool:
    return any(item.get('file_id') and item.get('media_type') in ALBUM_ID_TYPES for item in items)


# Bot API method and argument for a single post's media type (as the publisher sends it)
SEND_METHODS = {
    'photo': ('photo', 'photo'),
    'video': ('video', 'video'),
    'audio': ('audio', 'audio'),
    'animation': ('animation', 'animation'),
}


def send_method(media_type) -> Tuple[str, str]:
    """(method suffix, argument name): documents and unknown types go as documents."""
    return SEND_METHODS.get(media_type, ('document', 'document'))


# --- link buttons -------------------------------------------------------------------------

BUTTON_TEXT_MAX = 64
BUTTON_URL_MAX = 2048
BUTTONS_PER_ROW_MAX = 3
BUTTON_ROWS_MAX = 8
BUTTON_SCHEMES = ('https', 'http', 'tg')

BUTTONS_FORMAT_HELP = (
    "One button per line, as <code>Text - https://link</code>.\n"
    "Put up to 3 buttons on one row with <code>|</code>: "
    "<code>Site - https://example.com | Shop - https://shop.example.com</code>\n"
    "Links may start with https://, http:// or tg://."
)

_BUTTON_LINE = re.compile(r'^(.+?)\s+[-–—]\s+(\S+)$')


def _button_url_error(url: str) -> Optional[str]:
    if len(url) > BUTTON_URL_MAX:
        return f"the link is over {BUTTON_URL_MAX} characters"
    try:
        parts = urlsplit(url)
    except ValueError:
        return "the link isn't a valid address"
    if parts.scheme.lower() not in BUTTON_SCHEMES:
        return "links must start with https://, http:// or tg://"
    if parts.scheme.lower() in ('http', 'https'):
        host = parts.hostname or ''
        if '.' not in host or host.startswith('.') or host.endswith('.'):
            return "the link has no valid site name"
    elif not (parts.netloc or parts.path):
        return "the tg:// link is empty"
    return None


def parse_buttons(text: str) -> Tuple[Optional[list], Optional[str]]:
    """Rows of {"text", "url"} from "Text - URL" lines (" | " between buttons on one row).

    Returns (rows, None), or (None, error) naming the first bad line in plain text.
    """
    rows = []
    lines = [line.strip() for line in (text or '').splitlines() if line.strip()]
    if not lines:
        return None, "No buttons found."
    for number, line in enumerate(lines, 1):
        row = []
        for part in (p.strip() for p in line.split(' | ')):
            match = _BUTTON_LINE.match(part)
            if not match:
                return None, f'Line {number}: write it as "Text - https://link".'
            label, url = match.group(1).strip(), match.group(2).strip()
            if len(label) > BUTTON_TEXT_MAX:
                return None, f"Line {number}: button text can be at most {BUTTON_TEXT_MAX} characters."
            error = _button_url_error(url)
            if error:
                return None, f"Line {number}: {error}."
            row.append({'text': label, 'url': url})
        if len(row) > BUTTONS_PER_ROW_MAX:
            return None, f"Line {number}: at most {BUTTONS_PER_ROW_MAX} buttons on one row."
        rows.append(row)
    if len(rows) > BUTTON_ROWS_MAX:
        return None, f"At most {BUTTON_ROWS_MAX} rows of buttons."
    return rows, None


def buttons_to_json(rows) -> Optional[str]:
    return json.dumps(rows, ensure_ascii=False) if rows else None


def buttons_from_json(buttons_json) -> list:
    """The stored rows, keeping only well-formed buttons ([] if none or unreadable)."""
    if not buttons_json:
        return []
    try:
        data = json.loads(buttons_json) if isinstance(buttons_json, str) else buttons_json
    except (ValueError, TypeError):
        return []
    rows = []
    for row in data if isinstance(data, list) else []:
        clean = [b for b in row if isinstance(b, dict) and isinstance(b.get('text'), str)
                 and isinstance(b.get('url'), str) and b['text'] and b['url']] if isinstance(row, list) else []
        if clean:
            rows.append(clean)
    return rows


def buttons_keyboard(buttons_json) -> list:
    """The link buttons as rows of InlineKeyboardButton."""
    return [[InlineKeyboardButton(b['text'], url=b['url']) for b in row] for row in buttons_from_json(buttons_json)]


def buttons_markup(buttons_json) -> Optional[InlineKeyboardMarkup]:
    keyboard = buttons_keyboard(buttons_json)
    return InlineKeyboardMarkup(keyboard) if keyboard else None


def buttons_as_text(buttons_json) -> str:
    """The stored buttons in the format the user types them in."""
    return "\n".join(" | ".join(f"{b['text']} - {b['url']}" for b in row) for row in buttons_from_json(buttons_json))


def button_count(buttons_json) -> int:
    return sum(len(row) for row in buttons_from_json(buttons_json))


def post_send_markup(post) -> Optional[InlineKeyboardMarkup]:
    """reply_markup for publishing a post: its link buttons (albums can't carry any)."""
    if not post or post.get('media_type') == 'album':
        return None
    return buttons_markup(post.get('buttons_json'))


# --- previews -----------------------------------------------------------------------------

class PreviewUnavailable(Exception):
    """The post can't be shown: the message says why (plain text, for an alert)."""


async def reply_with_post(message, post: dict, caption: Optional[str] = None, parse_mode: Optional[str] = None,
                          caption_entities=None, extra_rows: Optional[list] = None, header: Optional[str] = None):
    """Send `post` in reply to `message` the way it will be published.

    A text post is sent as its own text with its formatting and link buttons (header,
    if given, goes in a message before it). Media is sent by file id, or from the
    local file when Telegram refuses the id; caption/parse_mode/caption_entities are
    the preview's caption. extra_rows are buttons added under the post's own.
    Raises PreviewUnavailable when nothing can be sent.
    """
    media_type = post.get('media_type') or 'photo'
    keyboard = (buttons_keyboard(post.get('buttons_json')) if media_type != 'album' else []) + list(extra_rows or [])
    markup = InlineKeyboardMarkup(keyboard) if keyboard else None

    if media_type == TEXT_MEDIA_TYPE:
        text = post.get('description')
        if not text:
            raise PreviewUnavailable("This text post is empty.")
        if header:
            await message.reply_text(header, parse_mode=parse_mode)
        return await message.reply_text(text, entities=entities_from_json(post.get('caption_entities')),
                                        reply_markup=markup)

    if media_type == 'album' and post.get('media_bundle_json'):
        return await _reply_with_album(message, post, caption, parse_mode, caption_entities)

    method, argument = send_method(media_type)
    sources = media_sources(post.get('file_path'), post.get('file_id'))
    if not sources:
        raise PreviewUnavailable("Media file not found.")
    for number, (kind, source) in enumerate(sources, 1):
        kwargs = {'caption': caption, 'reply_markup': markup}
        if parse_mode:
            kwargs['parse_mode'] = parse_mode
        if caption_entities:
            kwargs['caption_entities'] = caption_entities
        try:
            if kind == 'id':
                return await getattr(message, f"reply_{method}")(**{argument: source}, **kwargs)
            with open(source, 'rb') as media_file:
                return await getattr(message, f"reply_{method}")(**{argument: media_file}, **kwargs)
        except BadRequest as e:
            if kind == 'id' and number < len(sources) and file_id_rejected(e):
                logger.info(f"Preview: file id refused ({e}), sending the local file")
                continue
            raise


async def _reply_with_album(message, post, caption, parse_mode, caption_entities):
    from telegram import InputMediaPhoto, InputMediaVideo
    try:
        items = json.loads(post['media_bundle_json'])[:10]
    except (ValueError, TypeError):
        raise PreviewUnavailable("This album can't be read.")
    attempts = [True, False] if album_has_ids(items) else [False]
    for attempt, by_id in enumerate(attempts, 1):
        open_files, media_group = [], []
        try:
            for item in items:
                source = album_item_source(item, by_id)
                if source is None:
                    continue
                if source[0] == 'path':
                    handle = open(source[1], 'rb')
                    open_files.append(handle)
                    media = handle
                else:
                    media = source[1]
                first = not media_group
                kwargs = {'caption': caption if first else None}
                if first and parse_mode:
                    kwargs['parse_mode'] = parse_mode
                if first and caption_entities:
                    kwargs['caption_entities'] = caption_entities
                if item.get('media_type') in ('photo', 'document_image'):
                    media_group.append(InputMediaPhoto(media=media, **kwargs))
                elif item.get('media_type') in ('video', 'document_video'):
                    media_group.append(InputMediaVideo(media=media, **kwargs))
            if not media_group:
                raise PreviewUnavailable("Album media files not found.")
            return await message.reply_media_group(media=media_group)
        except BadRequest as e:
            if by_id and attempt < len(attempts) and file_id_rejected(e):
                logger.info(f"Album preview: file id refused ({e}), sending the local files")
                continue
            raise
        finally:
            for handle in open_files:
                handle.close()
