"""Reuse old posts when a channel's queue runs low: the bot's settings screens.

Callbacks (all start with "evg_"):
    evg_menu                  pick a channel
    evg_ch_<channel>          the channel's reuse screen
    evg_tg_<channel>          turn reuse on or off
    evg_th_<n>_<channel>      refill when fewer than n posts are left
    evg_dy_<n>_<channel>      reuse a post at most once every n days
    evg_all_<1|0>_<channel>   mark (1) or unmark (0) every published post of the channel
    evg_post_<id>             mark or unmark one post (button on the "published" notice)
"""

import asyncio
import html

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from .. import evergreen
from ..database import Database
from .common import logger


def reuse_button(post_id: int, on: bool) -> InlineKeyboardButton:
    """The per-post toggle shown under the "published" notice."""
    label = evergreen.REUSE_BUTTON_ON if on else evergreen.REUSE_BUTTON_OFF
    return InlineKeyboardButton(label, callback_data=f"evg_post_{post_id}")


async def handle_evergreen_callback(query, user, data):
    if data == "evg_menu":
        await _show_menu(query, user)
    elif data.startswith("evg_post_"):
        await _toggle_post(query, user, data[len("evg_post_"):])
    elif data.startswith("evg_ch_"):
        await _show_channel(query, user, data[len("evg_ch_"):])
    elif data.startswith("evg_tg_"):
        channel_id = data[len("evg_tg_"):]
        settings = evergreen.get_settings(user.id, channel_id)
        if not settings:
            await query.answer("Channel not found.", show_alert=True)
            return
        evergreen.update_settings(user.id, channel_id, enabled=not settings['enabled'])
        await query.answer("Reuse turned off." if settings['enabled'] else "Reuse turned on.")
        await _show_channel(query, user, channel_id)
    elif data.startswith(("evg_th_", "evg_dy_")):
        await _set_number(query, user, data)
    elif data.startswith("evg_all_"):
        await _mark_all(query, user, data)


async def _show_menu(query, user):
    channels = Database.get_user_channels(user.id)
    keyboard = []
    for channel in channels:
        settings = evergreen.get_settings(user.id, channel['channel_id'])
        marker = "✅ " if settings and settings['enabled'] else ""
        keyboard.append([InlineKeyboardButton(
            f"{marker}📺 {channel['channel_name']}",
            callback_data=f"evg_ch_{channel['channel_id']}",
        )])
    keyboard.append([InlineKeyboardButton("🔙 Back", callback_data="main_channels")])
    text = (
        "♻️ <b>Reuse old posts</b>\n\n"
        "When a channel's queue runs low, I can put published posts you marked for reuse "
        "back in its queue, oldest first.\n\n"
    )
    text += "Channels marked ✅ have it on. Pick a channel:" if channels else "Add a channel first."
    await query.edit_message_text(text, reply_markup=InlineKeyboardMarkup(keyboard), parse_mode='HTML')


async def _show_channel(query, user, channel_id):
    settings = evergreen.get_settings(user.id, channel_id)
    if not settings:
        await query.answer("Channel not found.", show_alert=True)
        return
    summary = await asyncio.to_thread(evergreen.channel_summary, user.id, channel_id)
    threshold, min_days = settings['threshold'], settings['min_days']
    text = (
        f"♻️ <b>Reuse old posts: {html.escape(str(settings['channel_name']))}</b>\n\n"
        f"Status: <b>{'On' if settings['enabled'] else 'Off'}</b>\n\n"
        f"When fewer than <b>{threshold}</b> posts are left to go, I put posts marked for reuse "
        f"back in the queue, the one published longest ago first. A post goes back at most once "
        f"every <b>{min_days}</b> days. You schedule them like new uploads, and I tell you when "
        f"I do it.\n\n"
        f"Marked for reuse: {summary['marked']} (ready now: {summary['ready']})\n"
        f"Posts left to go: {summary['upcoming']}\n\n"
        f"Marked posts keep their files. Mark a post within 7 days of publishing it: "
        f"after that its files are cleaned up.\n\n"
        f"Buttons: the first row sets how few posts left starts a refill, "
        f"the second the days between reuses of a post."
    )

    def choices(prefix, values, current, suffix=""):
        return [
            InlineKeyboardButton(f"• {v}{suffix} •" if v == current else f"{v}{suffix}",
                                 callback_data=f"evg_{prefix}_{v}_{channel_id}")
            for v in values
        ]

    keyboard = [
        [InlineKeyboardButton("⏸ Turn off" if settings['enabled'] else "▶️ Turn on",
                              callback_data=f"evg_tg_{channel_id}")],
        choices("th", evergreen.THRESHOLD_CHOICES, threshold),
        choices("dy", evergreen.MIN_DAYS_CHOICES, min_days, "d"),
        [InlineKeyboardButton("♻️ Mark all published", callback_data=f"evg_all_1_{channel_id}"),
         InlineKeyboardButton("Unmark all", callback_data=f"evg_all_0_{channel_id}")],
        [InlineKeyboardButton("🔙 Channels", callback_data="evg_menu"),
         InlineKeyboardButton("🏠 Menu", callback_data="back_to_main")],
    ]
    await query.edit_message_text(text, reply_markup=InlineKeyboardMarkup(keyboard), parse_mode='HTML')


async def _set_number(query, user, data):
    # evg_th_<n>_<channel> / evg_dy_<n>_<channel>; channel ids may start with "-"
    parts = data.split("_", 3)
    if len(parts) != 4 or not parts[2].isdigit():
        await query.answer("That button is out of date.", show_alert=True)
        return
    kind, value, channel_id = parts[1], int(parts[2]), parts[3]
    try:
        if kind == "th":
            changed = evergreen.update_settings(user.id, channel_id, threshold=value)
        else:
            changed = evergreen.update_settings(user.id, channel_id, min_days=value)
    except ValueError:
        await query.answer("That button is out of date.", show_alert=True)
        return
    if not changed:
        await query.answer("Channel not found.", show_alert=True)
        return
    await _show_channel(query, user, channel_id)


async def _mark_all(query, user, data):
    parts = data.split("_", 3)
    if len(parts) != 4 or parts[2] not in ("0", "1"):
        await query.answer("That button is out of date.", show_alert=True)
        return
    on, channel_id = parts[2] == "1", parts[3]
    if not evergreen.get_settings(user.id, channel_id):
        await query.answer("Channel not found.", show_alert=True)
        return
    count = await asyncio.to_thread(evergreen.set_channel_reuse, user.id, channel_id, on)
    if on:
        await query.answer(f"Marked {count} published posts for reuse.")
    else:
        await query.answer(f"Unmarked {count} posts.")
    await _show_channel(query, user, channel_id)


def _with_reuse_button(query, post_id: int, on: bool) -> InlineKeyboardMarkup:
    """The message's own keyboard with only the reuse button changed (the "published"
    notice can carry other buttons, such as Edit caption)."""
    callback = f"evg_post_{post_id}"
    markup = getattr(getattr(query, 'message', None), 'reply_markup', None)
    rows = [list(row) for row in getattr(markup, 'inline_keyboard', None) or []]
    replaced = False
    for row in rows:
        for i, button in enumerate(row):
            if getattr(button, 'callback_data', None) == callback:
                row[i] = reuse_button(post_id, on)
                replaced = True
    if not replaced:
        rows.append([reuse_button(post_id, on)])
    return InlineKeyboardMarkup(rows)


async def _toggle_post(query, user, post_id_text):
    if not post_id_text.isdigit():
        await query.answer("That button is out of date.", show_alert=True)
        return
    post_id = int(post_id_text)
    current = evergreen.post_reuse(user.id, post_id)
    if current is None:
        await query.answer("Post not found.", show_alert=True)
        return
    new = evergreen.set_post_reuse(user.id, post_id, not current)
    if new is None:
        await query.answer("This post can't be reused.", show_alert=True)
        return
    if new:
        await query.answer(f"Post #{post_id} will be reused when the queue runs low.")
    else:
        await query.answer(f"Post #{post_id} won't be reused.")
    try:
        await query.edit_message_reply_markup(reply_markup=_with_reuse_button(query, post_id, new))
    except Exception as e:
        logger.warning(f"Could not update the reuse button of post {post_id}: {e}")
