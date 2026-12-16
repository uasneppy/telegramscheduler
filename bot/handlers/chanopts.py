"""Channel publishing options, per-post overrides, and editing a published post's caption.

Screens (callback data):
    chopt_list                     channels to pick from
    chopt_<channel>                a channel's options
    chopt_tog_<key>_<channel>      toggle silent / protect / spoiler / above
    chopt_pin_<channel>            cycle the pin mode
    chopt_del_<channel>            auto-delete picker
    chopt_dset_<minutes>_<channel> set the auto-delete delay (0 = never)
    chopt_dcus_<channel>           ask for a custom delay
    postopt_<post>                 a queued post's own options
    postopt_spo_<post> / postopt_pin_<post>   cycle default -> values -> default
    postopt_del_<post>, postopt_dset_<minutes|def>_<post>, postopt_dcus_<post>
    publist_<channel>              the channel's latest published posts
    pubview_<post>                 one published post
    pubedit_<post>                 ask for a new caption for a published post
"""

import html
import json

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update

from .. import channel_options as co
from ..database import Database
from ..published_edit import PublishedEditError, caption_limit, edit_published_caption, published_target
from ..states import BotStates
from ..utils import message_link
from .common import logger

_TOGGLE_LABELS = {
    'silent': ("🔕", "Silent", "posts arrive without a notification sound"),
    'protect': ("🔒", "Protected", "subscribers can't forward or save them"),
    'spoiler': ("🫥", "Spoiler blur", "photos and videos are blurred until tapped"),
    'caption_above': ("⬆️", "Caption above media", "the caption shows above the photo or video"),
}
_TOGGLE_CODES = {'silent': 'silent', 'protect': 'protect', 'spoiler': 'spoiler', 'above': 'caption_above'}
_PIN_NEXT = {'off': 'silent', 'silent': 'notify', 'notify': 'off'}
# A post's pin and spoiler cycle through "channel default" (None) and each value
_POST_PIN_NEXT = {None: 'off', 'off': 'silent', 'silent': 'notify', 'notify': None}
_POST_SPOILER_NEXT = {None: True, True: False, False: None}

_DELETE_WINDOW_NOTE = (
    "Telegram lets a bot delete a post older than 48 hours only if the bot is an admin with the "
    "right to delete messages. If a delete fails, I'll tell you."
)


def _on_off(value) -> str:
    return "on" if value else "off"


def _delay_label(minutes) -> str:
    return "never" if not minutes else f"after {co.describe_minutes(minutes)}"


def _channel(user_id, channel_id):
    return next((c for c in Database.get_user_channels(user_id) if c['channel_id'] == channel_id), None)


async def _no_access(query):
    await query.edit_message_text("❌ You don't have access to this channel.")


# --- channel options -------------------------------------------------------------------------


async def show_channel_options_list(query, user):
    channels = Database.get_user_channels(user.id)
    if not channels:
        await query.edit_message_text("❌ No channels configured. Add one with /channels first.")
        return
    keyboard = [[InlineKeyboardButton(f"📺 {c['channel_name']}", callback_data=f"chopt_{c['channel_id']}")]
                for c in channels]
    keyboard.append([InlineKeyboardButton("🔙 Back", callback_data="main_channels")])
    await query.edit_message_text(
        "⚙️ <b>Publishing options</b>\n\n"
        "Silent posts, protected content, spoiler blur, caption above media, pinning and "
        "auto-delete - set per channel. Pick a channel:",
        reply_markup=InlineKeyboardMarkup(keyboard),
        parse_mode='HTML'
    )


async def show_channel_options(query, user, channel_id):
    channel = _channel(user.id, channel_id)
    if not channel:
        await _no_access(query)
        return
    options = co.get_channel_options(user.id, channel_id)
    lines = [f"⚙️ <b>Publishing options: {html.escape(channel['channel_name'])}</b>", ""]
    for key, (emoji, label, meaning) in _TOGGLE_LABELS.items():
        lines.append(f"{emoji} <b>{label}:</b> {_on_off(options[key])} - {meaning}")
    lines.append(f"📌 <b>Pin:</b> {co.PIN_LABELS[options['pin']]}")
    lines.append(f"🗑 <b>Auto-delete:</b> {_delay_label(options['delete_after'])}")
    if not co.CAPTION_ABOVE_SUPPORTED:
        lines += ["", "<i>Caption above media needs a newer bot library, so it is ignored on this server.</i>"]
    lines += ["", "A post can have its own spoiler, pin and auto-delete settings: /editposts → ⚙️ Options."]
    keyboard = [
        [InlineKeyboardButton(f"🔕 Silent: {_on_off(options['silent'])}", callback_data=f"chopt_tog_silent_{channel_id}"),
         InlineKeyboardButton(f"🔒 Protected: {_on_off(options['protect'])}",
                              callback_data=f"chopt_tog_protect_{channel_id}")],
        [InlineKeyboardButton(f"🫥 Spoiler: {_on_off(options['spoiler'])}",
                              callback_data=f"chopt_tog_spoiler_{channel_id}"),
         InlineKeyboardButton(f"⬆️ Caption above: {_on_off(options['caption_above'])}",
                              callback_data=f"chopt_tog_above_{channel_id}")],
        [InlineKeyboardButton(f"📌 Pin: {co.PIN_LABELS[options['pin']]}", callback_data=f"chopt_pin_{channel_id}")],
        [InlineKeyboardButton(f"🗑 Auto-delete: {_delay_label(options['delete_after'])}",
                              callback_data=f"chopt_del_{channel_id}")],
        [InlineKeyboardButton("🔙 Channels", callback_data="chopt_list"),
         InlineKeyboardButton("🏠 Menu", callback_data="back_to_main")],
    ]
    await query.edit_message_text("\n".join(lines), reply_markup=InlineKeyboardMarkup(keyboard), parse_mode='HTML')


def _delete_picker(prefix: str, target: str, current, with_default: bool, title: str):
    """The auto-delete picker's text and keyboard (prefix: chopt or postopt; target: channel or post id)."""
    def data(action):
        return "_".join(part for part in (prefix, action, target) if part)

    def choice(minutes, label):
        mark = "✅ " if minutes == current else ""
        return InlineKeyboardButton(f"{mark}{label}", callback_data=data(f"dset_{minutes}"))

    rows = []
    if with_default:
        rows.append([choice('def', "Channel default")])
    rows.append([choice(0, "Never")] + [choice(m, co.describe_minutes(m)) for m in co.DELETE_AFTER_CHOICES[:2]])
    rows.append([choice(m, co.describe_minutes(m)) for m in co.DELETE_AFTER_CHOICES[2:]])
    rows.append([InlineKeyboardButton("✏️ Custom", callback_data=data("dcus"))])
    rows.append([InlineKeyboardButton("🔙 Back", callback_data=data(""))])
    text = (f"🗑 <b>Auto-delete: {html.escape(title)}</b>\n\n"
            f"Delete the post from the channel this long after it is published (an album is deleted whole).\n\n"
            f"{_DELETE_WINDOW_NOTE}")
    return text, InlineKeyboardMarkup(rows)


async def handle_chopt_callback(query, user, data):
    rest = data[len("chopt_"):]
    if rest == "list":
        await show_channel_options_list(query, user)
        return
    for prefix in ("tog_", "pin_", "del_", "dset_", "dcus_"):
        if rest.startswith(prefix):
            action, rest = prefix[:-1], rest[len(prefix):]
            break
    else:
        action = "show"

    value = None
    if action == "tog":
        code, _, rest = rest.partition("_")
        value = _TOGGLE_CODES.get(code)
    elif action == "dset":
        minutes, _, rest = rest.partition("_")
        value = int(minutes) if minutes.isdigit() else None
    channel_id = rest
    if not channel_id or not Database.user_has_channel(user.id, channel_id):
        await _no_access(query)
        return
    options = co.get_channel_options(user.id, channel_id)

    if action == "tog" and value:
        co.set_channel_option(user.id, channel_id, value, not options[value])
    elif action == "pin":
        co.set_channel_option(user.id, channel_id, 'pin', _PIN_NEXT[options['pin']])
    elif action == "del":
        name = _channel(user.id, channel_id)['channel_name']
        text, markup = _delete_picker("chopt", channel_id, options['delete_after'] or 0, False, name)
        await query.edit_message_text(text, reply_markup=markup, parse_mode='HTML')
        return
    elif action == "dset" and value is not None:
        try:
            co.set_channel_option(user.id, channel_id, 'delete_after', value)
        except ValueError:
            await query.answer("That delay isn't allowed.", show_alert=True)
            return
        await query.answer(f"Auto-delete: {_delay_label(value)}")
    elif action == "dcus":
        await _ask_custom_delay(query, user, 'channel', channel_id)
        return
    await show_channel_options(query, user, channel_id)


async def _ask_custom_delay(query, user, target_kind, target_id):
    Database.update_user_session(user.id, BotStates.WAITING_AUTODELETE_CUSTOM,
                                 {'autodelete_target': target_kind, 'autodelete_id': target_id})
    await query.edit_message_text(
        "🗑 <b>Custom auto-delete</b>\n\n"
        "How long after publishing should the post be deleted? For example <code>90m</code>, "
        "<code>3h</code>, <code>2d</code> or <code>1d 12h</code> (a bare number is hours; up to 30 days).",
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("❌ Cancel", callback_data="cancel")]]),
        parse_mode='HTML'
    )


async def handle_autodelete_custom_input(update: Update, user, text: str, session_data: dict):
    """A typed auto-delete delay for a channel or a post."""
    kind = session_data.get('autodelete_target')
    target = session_data.get('autodelete_id')
    minutes = co.parse_duration_minutes(text)
    if minutes is None or not co.DELETE_AFTER_MIN_MINUTES <= minutes <= co.DELETE_AFTER_MAX_MINUTES:
        await update.message.reply_text(
            "❌ I couldn't read that. Send a delay such as <code>90m</code>, <code>3h</code> or <code>2d</code> "
            "(1 minute to 30 days), or press Cancel.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("❌ Cancel", callback_data="cancel")]]),
            parse_mode='HTML'
        )
        return
    if kind == 'channel':
        saved = Database.user_has_channel(user.id, target) and co.set_channel_option(
            user.id, target, 'delete_after', minutes)
        back = InlineKeyboardButton("⚙️ Channel options", callback_data=f"chopt_{target}")
    else:
        saved = isinstance(target, int) and co.set_post_override(user.id, target, 'delete_after', minutes)
        back = InlineKeyboardButton("⚙️ Post options", callback_data=f"postopt_{target}")
    Database.update_user_session(user.id, BotStates.IDLE)
    if not saved:
        await update.message.reply_text("❌ That channel or post can't be changed any more.")
        return
    note = f"\n\n{_DELETE_WINDOW_NOTE}" if minutes > co.TELEGRAM_DELETE_WINDOW_MINUTES else ""
    await update.message.reply_text(
        f"✅ Auto-delete set: {html.escape(_delay_label(minutes))}.{note}",
        reply_markup=InlineKeyboardMarkup([[back]]),
        parse_mode='HTML'
    )


# --- a queued post's own options ------------------------------------------------------------


def _post_back_button(user_id, post_id):
    """Back to the post in the edit-posts menu when it is open there, else to the menu."""
    _mode, session = Database.get_user_session(user_id)
    ids = (session or {}).get('edit_post_ids') or []
    if post_id in ids:
        return InlineKeyboardButton("🔙 Back to post", callback_data=f"editposts_nav_{ids.index(post_id)}")
    return InlineKeyboardButton("🔙 Edit posts", callback_data="editposts_menu")


async def show_post_options(query, user, post_id):
    post = Database.get_post_by_id(post_id)
    refusal = post_change_refusal(post) if post and post.get('user_id') == user.id else \
        "❌ Post not found or access denied"
    if refusal:
        await query.answer(refusal, show_alert=True)
        return
    channel_id = post.get('channel_id')
    channel = _channel(user.id, channel_id) if channel_id else None
    defaults = co.get_channel_options(user.id, channel_id)
    own = co.get_post_overrides(post_id)

    def shown(key, own_value, value_text):
        if own_value is None:
            return f"channel default ({value_text(defaults[key])})"
        return value_text(own_value)

    spoiler = shown('spoiler', own['spoiler'], _on_off)
    pin = shown('pin', own['pin'], lambda v: co.PIN_LABELS[v])
    delete = shown('delete_after', own['delete_after'], _delay_label)
    name = html.escape(channel['channel_name']) if channel else "no channel"
    text = (
        f"⚙️ <b>Options for post #{post_id}</b>\n"
        f"📺 {name}\n\n"
        f"🫥 <b>Spoiler blur:</b> {html.escape(spoiler)}\n"
        f"📌 <b>Pin:</b> {html.escape(pin)}\n"
        f"🗑 <b>Auto-delete:</b> {html.escape(delete)}\n\n"
        "Silent, protected and caption above media follow the channel (/channels → ⚙️ Publishing options)."
    )
    keyboard = [
        [InlineKeyboardButton(f"🫥 Spoiler: {'default' if own['spoiler'] is None else _on_off(own['spoiler'])}",
                              callback_data=f"postopt_spo_{post_id}")],
        [InlineKeyboardButton(f"📌 Pin: {'default' if own['pin'] is None else co.PIN_LABELS[own['pin']]}",
                              callback_data=f"postopt_pin_{post_id}")],
        [InlineKeyboardButton(
            f"🗑 Auto-delete: {'default' if own['delete_after'] is None else _delay_label(own['delete_after'])}",
            callback_data=f"postopt_del_{post_id}")],
        [_post_back_button(user.id, post_id)],
    ]
    await query.edit_message_text(text, reply_markup=InlineKeyboardMarkup(keyboard), parse_mode='HTML')


async def handle_postopt_callback(query, user, data):
    rest = data[len("postopt_"):]
    action = "show"
    for prefix in ("spo_", "pin_", "del_", "dset_", "dcus_"):
        if rest.startswith(prefix):
            action, rest = prefix[:-1], rest[len(prefix):]
            break
    value = None
    if action == "dset":
        raw, _, rest = rest.partition("_")
        value = None if raw == "def" else (int(raw) if raw.isdigit() else -1)
    if not rest.isdigit():
        logger.warning(f"Bad post options data {data!r} from user {user.id}")
        return
    post_id = int(rest)
    post = Database.get_post_by_id(post_id)
    if not post or post.get('user_id') != user.id:
        await query.answer("❌ Post not found or access denied", show_alert=True)
        return
    refusal = post_change_refusal(post)
    if refusal:
        await query.answer(refusal, show_alert=True)
        return
    own = co.get_post_overrides(post_id)

    if action == "spo":
        co.set_post_override(user.id, post_id, 'spoiler', _POST_SPOILER_NEXT[own['spoiler']])
    elif action == "pin":
        co.set_post_override(user.id, post_id, 'pin', _POST_PIN_NEXT[own['pin']])
    elif action == "del":
        current = 'def' if own['delete_after'] is None else own['delete_after']
        text, markup = _delete_picker("postopt", str(post_id), current, True, f"post #{post_id}")
        await query.edit_message_text(text, reply_markup=markup, parse_mode='HTML')
        return
    elif action == "dset":
        try:
            co.set_post_override(user.id, post_id, 'delete_after', value)
        except ValueError:
            await query.answer("That delay isn't allowed.", show_alert=True)
            return
    elif action == "dcus":
        await _ask_custom_delay(query, user, 'post', post_id)
        return
    await show_post_options(query, user, post_id)


# --- published posts: list, view, edit caption ----------------------------------------------


def _published_posts(user_id, channel_id, limit=10):
    conn = Database.get_connection()
    try:
        return conn.execute(
            "SELECT id, description, media_type FROM posts "
            "WHERE user_id = ? AND channel_id = ? AND status = 'posted' "
            "ORDER BY posted_at DESC, id DESC LIMIT ?", (user_id, channel_id, limit)
        ).fetchall()
    finally:
        conn.close()


async def show_published_list(query, user, channel_id):
    channel = _channel(user.id, channel_id)
    if not channel:
        await _no_access(query)
        return
    rows = _published_posts(user.id, channel_id)
    keyboard = []
    for post_id, description, _media_type in rows:
        preview = (description or "no caption").replace("\n", " ")
        if len(preview) > 32:
            preview = preview[:31] + "…"
        keyboard.append([InlineKeyboardButton(f"#{post_id} {preview}", callback_data=f"pubview_{post_id}")])
    keyboard.append([InlineKeyboardButton("🔙 Back", callback_data=f"stats_channel_{channel_id}")])
    text = (f"📰 <b>Published in {html.escape(channel['channel_name'])}</b>\n\n"
            + ("The latest published posts. Open one to see it or change its caption in the channel."
               if rows else "Nothing published here yet."))
    await query.edit_message_text(text, reply_markup=InlineKeyboardMarkup(keyboard), parse_mode='HTML')


async def show_published_post(query, user, post_id):
    post = Database.get_post_by_id(post_id)
    if not post or post.get('user_id') != user.id or post.get('status') != 'posted':
        await query.answer("❌ Published post not found", show_alert=True)
        return
    channel = _channel(user.id, post.get('channel_id'))
    published = Database.get_published_message(post_id)
    caption = post.get('description') or "no caption"
    if len(caption) > 600:
        caption = caption[:600] + "…"
    when = post['posted_at'].strftime('%d.%m.%Y %H:%M') if post.get('posted_at') else "unknown"
    lines = [
        f"📰 <b>Published post #{post_id}</b>",
        f"📺 {html.escape(channel['channel_name']) if channel else html.escape(str(post.get('channel_id')))}",
        f"🕒 {when}",
        "",
        f"<b>Caption:</b> {html.escape(caption)}",
    ]
    keyboard = []
    link = None
    if published:
        link = message_link(published['chat_id'], published['message_id'])
        keyboard.append([InlineKeyboardButton("✏️ Edit caption", callback_data=f"pubedit_{post_id}")])
    else:
        lines += ["", "<i>Published by an older version of the bot, which didn't keep the message id, "
                      "so it can't be edited from here.</i>"]
    if link:
        keyboard.append([InlineKeyboardButton("🔗 Open in the channel", url=link)])
    if post.get('channel_id'):
        keyboard.append([InlineKeyboardButton("🔙 Back", callback_data=f"publist_{post['channel_id']}")])
    await query.edit_message_text("\n".join(lines), reply_markup=InlineKeyboardMarkup(keyboard), parse_mode='HTML')


async def ask_published_caption(query, user, post_id):
    try:
        target = published_target(user.id, post_id)
    except PublishedEditError as e:
        await query.answer(e.message, show_alert=True)
        return
    post = target['post']
    Database.update_user_session(user.id, BotStates.EDIT_PUBLISHED_CAPTION, {'published_post_id': post_id})
    current = post.get('description')
    current_text = f"<b>Now:</b>\n{html.escape(current)}" if current else "It has no caption now."
    await query.message.reply_text(
        f"✏️ <b>New caption for published post #{post_id}</b>\n\n"
        f"Send the new text; the post in the channel changes right away. Formatting you use "
        f"(bold, italic, links) is kept. Send <code>-</code> to remove the caption "
        f"(up to {caption_limit(post)} characters).\n\n{current_text}",
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("❌ Cancel", callback_data="cancel")]]),
        parse_mode='HTML'
    )


async def handle_published_caption_input(update: Update, context, user, text: str, session_data: dict):
    """The new caption for a published post: edit it in the channel, then store it."""
    post_id = session_data.get('published_post_id')
    if not isinstance(post_id, int):
        Database.update_user_session(user.id, BotStates.IDLE)
        await update.message.reply_text("❌ No post being edited. Please start again.")
        return
    if text == "-":
        new_text, entities = None, None
    else:
        new_text = text
        entities_json = _typed_caption_entities(update.message, text)
        entities = json.loads(entities_json) if entities_json else None
    try:
        result = await edit_published_caption(context.bot, user.id, post_id, new_text, entities)
    except PublishedEditError as e:
        if e.code in ('too_long', 'busy', 'network'):
            # Worth another try: keep waiting for the caption
            await update.message.reply_text(f"❌ {html.escape(e.message)} Send it again, or press Cancel.",
                                            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(
                                                "❌ Cancel", callback_data="cancel")]]),
                                            parse_mode='HTML')
            return
        Database.update_user_session(user.id, BotStates.IDLE)
        await update.message.reply_text(f"❌ {html.escape(e.message)}", parse_mode='HTML')
        return
    Database.update_user_session(user.id, BotStates.IDLE)
    if result['changed']:
        message = f"✅ Post #{post_id} now has the new caption in the channel."
    else:
        message = f"ℹ️ Post #{post_id} in the channel already had this caption."
    if result['link']:
        message += f"\n🔗 {html.escape(result['link'])}"
    await update.message.reply_text(message, parse_mode='HTML')


async def handle_published_callback(query, user, data):
    prefix, _, raw = data.partition("_")
    if prefix == "publist":
        await show_published_list(query, user, raw)
        return
    if not raw.isdigit():
        logger.warning(f"Bad published-post data {data!r} from user {user.id}")
        return
    if prefix == "pubview":
        await show_published_post(query, user, int(raw))
    elif prefix == "pubedit":
        await ask_published_caption(query, user, int(raw))


# The handler modules call one another in cycles, so imports from sibling
# handler modules come last: when they run, everything above is defined.
from .editing import _typed_caption_entities, post_change_refusal
