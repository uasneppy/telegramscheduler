"""Text posts, link buttons under a post, and one upload to several channels.

Text posts: plain text sent while uploading (Bulk upload or With captions) is not
queued on its own, since a stray message must never end up in a channel; the bot
offers one tap, "📝 Queue as text post", that queues exactly that message with its
formatting. Link buttons: "🔗 Buttons" in /editposts takes "Text - https://link"
lines (see bot.content.parse_buttons). Several channels: the channel picker of
Bulk upload and With captions has "📢 Several channels", and every upload of that
session is then queued once per channel, the posts sharing the same files.
"""

import html
import secrets

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from ..content import (BUTTONS_FORMAT_HELP, TEXT_MEDIA_TYPE, button_count, buttons_as_text, buttons_to_json,
                       parse_buttons, text_post_length_error)
from ..database import Database
from ..states import BotStates
from .common import entities_to_json, logger, signature_skip_note

CALLBACK_PREFIXES = ('txp_', 'pbtn_', 'mch_')

_UPLOAD_MODES = {BotStates.MODE1_PHOTOS: 1, BotStates.MODE2_PHOTOS: 2}


# --- several channels ---------------------------------------------------------------------

def upload_channel_ids(user_id, session_data) -> list:
    """The channels an upload of this session goes to: the selected one, then the extra ones."""
    primary = (session_data or {}).get('selected_channel_id')
    ids = [primary] if primary else []
    for channel_id in (session_data or {}).get('extra_channel_ids') or []:
        if channel_id not in ids and Database.user_has_channel(user_id, channel_id):
            ids.append(channel_id)
    return ids


def add_post_copies(user_id, channel_ids, file_path, **post_fields):
    """One post per channel with the same content; returns (post ids, channels skipped).

    The first channel's post is made as before (an error propagates). A further
    channel the user lost meanwhile is skipped. Copies share the files: a file is
    removed only once no post uses it.
    """
    post_ids, skipped = [], []
    for number, channel_id in enumerate(channel_ids):
        try:
            post_ids.append(Database.add_post(user_id, file_path, channel_id=channel_id, **post_fields))
        except ValueError:
            if number == 0:
                raise
            logger.warning(f"User {user_id}: no longer has channel {channel_id}, copy not queued")
            skipped.append(channel_id)
    return post_ids, skipped


def channel_names(user_id, channel_ids) -> list:
    names = {ch['channel_id']: ch['channel_name'] for ch in Database.get_user_channels(user_id)}
    return [names.get(channel_id, channel_id) for channel_id in channel_ids]


def copies_note(user_id, channel_ids, skipped=()) -> str:
    """An HTML line naming the channels an upload went to, when it went to more than one."""
    queued = [c for c in channel_ids if c not in set(skipped)]
    note = ""
    if len(queued) > 1:
        note = f"📢 Queued for {len(queued)} channels: " + ", ".join(
            html.escape(name) for name in channel_names(user_id, queued)) + "\n"
    if skipped:
        note += "⚠️ Not queued for (channel removed): " + ", ".join(
            html.escape(name) for name in channel_names(user_id, skipped)) + "\n"
    return note


def several_channels_row(channels, mode) -> list:
    """The "Several channels" button row for the Bulk / With captions channel picker."""
    if mode not in (1, 2) or len(channels) < 2:
        return []
    return [[InlineKeyboardButton("📢 Several channels…", callback_data=f"mch_start_{mode}")]]


def _picker(user_id, mode, picked):
    channels = Database.get_user_channels(user_id)
    keyboard = []
    for channel in channels:
        mark = "✅" if channel['channel_id'] in picked else "⬜"
        keyboard.append([InlineKeyboardButton(f"{mark} {channel['channel_name']}",
                                              callback_data=f"mch_t_{channel['id']}")])
    count = len([c for c in channels if c['channel_id'] in picked])
    if count:
        keyboard.append([InlineKeyboardButton(f"✅ Continue with {count} channel{'s' if count != 1 else ''}",
                                              callback_data="mch_go")])
    keyboard.append([InlineKeyboardButton("🔙 Back", callback_data=f"mch_back_{mode}")])
    mode_name = {1: "Bulk Upload", 2: "Upload with Captions"}[mode]
    text = (f"📢 <b>{mode_name} to several channels</b>\n\n"
            "Tap the channels to post to. Every photo, video, album or text you send is queued "
            "once for each of them (they share the same files).\n\n"
            "The first channel you tick is the main one.")
    return text, InlineKeyboardMarkup(keyboard)


async def _start_picker(query, user, mode):
    Database.update_user_session(user.id, BotStates.PICKING_UPLOAD_CHANNELS, {'pick_mode': mode, 'picked': []})
    text, markup = _picker(user.id, mode, [])
    await query.edit_message_text(text, reply_markup=markup, parse_mode='HTML')


async def _toggle_channel(query, user, row_id):
    mode, session = Database.get_user_session(user.id)
    if mode != BotStates.PICKING_UPLOAD_CHANNELS:
        await query.answer("This list is out of date. Start the upload again.", show_alert=True)
        return
    channel = next((ch for ch in Database.get_user_channels(user.id) if str(ch['id']) == row_id), None)
    if channel is None:
        await query.answer("That channel is gone.", show_alert=True)
        return
    picked = list(session.get('picked') or [])
    if channel['channel_id'] in picked:
        picked.remove(channel['channel_id'])
    else:
        picked.append(channel['channel_id'])
    session['picked'] = picked
    Database.update_user_session(user.id, BotStates.PICKING_UPLOAD_CHANNELS, session)
    text, markup = _picker(user.id, session.get('pick_mode', 1), picked)
    await query.edit_message_text(text, reply_markup=markup, parse_mode='HTML')


async def _confirm_channels(query, user):
    mode, session = Database.get_user_session(user.id)
    if mode != BotStates.PICKING_UPLOAD_CHANNELS:
        await query.answer("This list is out of date. Start the upload again.", show_alert=True)
        return
    picked = [c for c in session.get('picked') or [] if Database.user_has_channel(user.id, c)]
    if not picked:
        await query.answer("Tick at least one channel.", show_alert=True)
        return
    await handle_mode_channel_selection(query, user, session.get('pick_mode', 1), picked[0],
                                        extra_channel_ids=picked[1:])


async def _back_to_single_picker(query, user, mode):
    Database.update_user_session(user.id, BotStates.IDLE)
    channels = Database.get_user_channels(user.id)
    await prompt_channel_selection_for_mode_inline(query, user.id, channels, mode)


# --- text posts ---------------------------------------------------------------------------

_MAX_TEXT_OFFERS = 10

async def offer_text_post(update, user, mode, session_data):
    """Text sent in an upload mode: offer to queue it as a text post (nothing is queued yet)."""
    message = update.message
    text = message.text or ''
    if not text.strip():
        return
    too_long = text_post_length_error(text)
    if too_long:
        await message.reply_text(too_long, parse_mode='HTML')
        return
    channel_ids = upload_channel_ids(user.id, session_data)
    if not channel_ids:
        await message.reply_text("❌ No channel selected. Please use /mode1 or /mode2 to start again.")
        return
    # Each offer gets its own token, so a button queues the text it was offered for, even
    # when the user sends more text before answering. Only the newest few are kept.
    # Random, so a button left over from an earlier upload never matches a new offer.
    token = secrets.token_hex(4)
    offers = dict(session_data.get('pending_text_posts') or {})
    offers[token] = {'text': text, 'entities': entities_to_json(message.entities)}
    for old_token in list(offers)[:-_MAX_TEXT_OFFERS]:  # oldest first
        del offers[old_token]
    session_data['pending_text_posts'] = offers
    Database.update_user_session(user.id, mode, session_data)
    names = ", ".join(html.escape(name) for name in channel_names(user.id, channel_ids))
    hint = ""
    if mode == BotStates.MODE2_PHOTOS:
        hint = ("\n\n💡 To caption a photo or video instead, send the caption together with it. "
                "For an album, send the album first and then type its caption.")
    await message.reply_text(
        f"📝 Queue this message as a <b>text post</b> for {names}?{hint}",
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("📝 Queue as text post", callback_data=f"txp_save_{token}"),
            InlineKeyboardButton("✖️ No", callback_data=f"txp_drop_{token}"),
        ]]),
        parse_mode='HTML',
    )


def _take_offer(session: dict, token: str):
    """Remove and return the text offered under this token (None when it is no longer waiting)."""
    offers = dict(session.get('pending_text_posts') or {})
    pending = offers.pop(token, None)
    session['pending_text_posts'] = offers
    return pending


async def _save_text_post(query, user, token: str):
    mode, session = Database.get_user_session(user.id)
    pending = _take_offer(session, token) if mode in _UPLOAD_MODES else None
    if not pending:
        await query.answer("That text is no longer waiting. Send it again.", show_alert=True)
        return
    channel_ids = upload_channel_ids(user.id, session)
    if not channel_ids or not Database.user_has_channel(user.id, channel_ids[0]):
        await query.answer("The upload's channel is gone. Start the upload again.", show_alert=True)
        return
    post_ids, skipped = add_post_copies(
        user.id, channel_ids, None, media_type=TEXT_MEDIA_TYPE, description=pending['text'],
        caption_entities=pending.get('entities'), mode=_UPLOAD_MODES[mode])
    media_items = session.get('media_items', [])
    media_items.append({'post_id': post_ids[0], 'file_path': None, 'media_type': TEXT_MEDIA_TYPE,
                        'description': pending['text'], 'copy_ids': post_ids[1:]})
    session['media_items'] = media_items
    Database.update_user_session(user.id, mode, session)
    preview = pending['text'] if len(pending['text']) <= 80 else pending['text'][:80] + "…"
    note = copies_note(user.id, channel_ids, skipped)
    signature = signature_skip_note(user.id, channel_ids[0], pending['text'], TEXT_MEDIA_TYPE)
    await query.edit_message_text(
        f"✅ 📝 Text post queued: \"{html.escape(preview)}\"\n{note}\n"
        f"Keep sending, or schedule when ready.{signature}",
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("📅 Schedule now", callback_data="upload_done")]]),
        parse_mode='HTML',
    )


async def _drop_text_post(query, user, token: str):
    mode, session = Database.get_user_session(user.id)
    if mode in _UPLOAD_MODES and _take_offer(session, token) is not None:
        Database.update_user_session(user.id, mode, session)
    await query.edit_message_text("👌 Not queued.")


# --- link buttons -------------------------------------------------------------------------

def _buttons_prompt(post):
    current = buttons_as_text(post.get('buttons_json'))
    text = f"🔗 <b>Link buttons - Post #{post['id']}</b>\n\n"
    if current:
        text += f"<b>Now:</b>\n<code>{html.escape(current)}</code>\n\n"
    text += f"Send the buttons to show under the post:\n{BUTTONS_FORMAT_HELP}"
    keyboard = []
    if current:
        keyboard.append([InlineKeyboardButton("🗑 Remove buttons", callback_data=f"pbtn_clear_{post['id']}")])
    keyboard.append([InlineKeyboardButton("❌ Cancel", callback_data=f"editposts_cancel_{post['id']}")])
    return text, InlineKeyboardMarkup(keyboard)


def _owned_post(user, post_id):
    post = Database.get_post_by_id(post_id)
    return post if post and post['user_id'] == user.id else None


async def _start_buttons_edit(query, user, post_id):
    post = _owned_post(user, post_id)
    if not post:
        await query.answer("Post not found or access denied", show_alert=True)
        return
    if post.get('media_type') == 'album':
        await query.answer("Telegram doesn't allow link buttons under an album. "
                           "Buttons work on single photos, videos, files and text posts.", show_alert=True)
        return
    reason = post_change_refusal(post)
    if reason:
        await query.answer(reason, show_alert=True)
        return
    _start_post_edit(user.id, post_id, 'buttons', BotStates.WAITING_POST_BUTTONS)
    text, markup = _buttons_prompt(post)
    await query.edit_message_text(text, reply_markup=markup, parse_mode='HTML')


async def _clear_buttons(query, user, post_id):
    post = _owned_post(user, post_id)
    if not post:
        await query.answer("Post not found or access denied", show_alert=True)
        return
    if not update_pending_post(user.id, post_id, buttons_json=None):
        await query.answer(stale_post_refusal(user.id, post_id), show_alert=True)
        return
    _end_post_edit(user.id)
    await query.edit_message_text(f"🗑 Buttons removed from post #{post_id}.",
                                  reply_markup=_back_to_edit_markup(user))


def _back_to_edit_markup(user):
    _, session = Database.get_user_session(user.id)
    if session.get('edit_post_ids'):
        index = session.get('edit_current_index', 0)
        return InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back to post", callback_data=f"editposts_nav_{index}")]])
    return None


async def handle_buttons_input(update, user, text, session_data):
    """The "Text - URL" lines typed for a post's link buttons."""
    post_id = session_data.get('editing_post_id')
    if not post_id:
        _end_post_edit(user.id)
        await update.message.reply_text("No post is waiting for buttons. Use /editposts to pick one.")
        return
    rows, error = parse_buttons(text)
    if error:
        await update.message.reply_text(f"❌ {html.escape(error)}\n\n{BUTTONS_FORMAT_HELP}", parse_mode='HTML')
        return
    post = _owned_post(user, post_id)
    if post and post.get('media_type') == 'album':
        _end_post_edit(user.id)
        await update.message.reply_text("❌ Telegram doesn't allow link buttons under an album.")
        return
    if not post or not update_pending_post(user.id, post_id, buttons_json=buttons_to_json(rows)):
        await refuse_stale_edit_input(update.message, user, post_id)
        return
    _end_post_edit(user.id)
    count = sum(len(row) for row in rows)
    keyboard = [[InlineKeyboardButton(b['text'], url=b['url']) for b in row] for row in rows]
    back = _back_to_edit_markup(user)
    if back:
        keyboard += back.inline_keyboard
    await update.message.reply_text(
        f"✅ {count} link button{'s' if count != 1 else ''} saved for post #{post_id}. "
        "They look like this under the post:",
        reply_markup=InlineKeyboardMarkup(keyboard),
    )


def buttons_label(post) -> str:
    """The edit menu's button label: how many link buttons the post has."""
    count = button_count(post.get('buttons_json'))
    return f"🔗 Buttons ({count})" if count else "🔗 Add buttons"


# --- routing ------------------------------------------------------------------------------

async def handle_content_callback(query, user, data, context=None):
    if data.startswith("txp_save_"):
        await _save_text_post(query, user, data[len("txp_save_"):])
    elif data.startswith("txp_drop_"):
        await _drop_text_post(query, user, data[len("txp_drop_"):])
    elif data in ("txp_save", "txp_drop"):
        # A button from before offers carried a token
        await query.answer("That text is no longer waiting. Send it again.", show_alert=True)
    elif data.startswith("pbtn_set_"):
        await _start_buttons_edit(query, user, int(data[len("pbtn_set_"):]))
    elif data.startswith("pbtn_clear_"):
        await _clear_buttons(query, user, int(data[len("pbtn_clear_"):]))
    elif data.startswith("mch_start_"):
        await _start_picker(query, user, int(data[len("mch_start_"):]))
    elif data.startswith("mch_t_"):
        await _toggle_channel(query, user, data[len("mch_t_"):])
    elif data == "mch_go":
        await _confirm_channels(query, user)
    elif data.startswith("mch_back_"):
        await _back_to_single_picker(query, user, int(data[len("mch_back_"):]))
    else:
        await query.answer("Unknown button", show_alert=True)


# The handler modules call one another in cycles, so imports from sibling
# handler modules come last: when they run, everything above is defined.
from .channels import handle_mode_channel_selection, prompt_channel_selection_for_mode_inline
from .editing import (
    _end_post_edit, _start_post_edit, post_change_refusal, refuse_stale_edit_input, stale_post_refusal,
    update_pending_post,
)
