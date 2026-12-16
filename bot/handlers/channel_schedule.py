"""Per-channel posting schedule: window, interval, random spread, posting days and
blackout dates. A channel's own rules override the user's default schedule wherever
posts to it are scheduled (see bot/slots.py and scheduling.channel_timelines).

Callbacks start with chs_; the channel id always comes last, since @usernames
may contain underscores.
"""

import html

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update

from ..database import Database
from ..slots import (
    ALL_WEEKDAYS, MAX_BLACKOUTS, WEEKDAY_NAMES, WINDOW_USAGE, format_blackouts, merge_blackouts,
    next_slots, parse_blackouts, parse_window_input,
)
from ..states import BotStates
from ..utils import MAX_DAYS_AHEAD, get_current_kyiv_time
from .common import logger

SCHEDULE_INPUT_STATES = (BotStates.WAITING_CHANNEL_SCHEDULE, BotStates.WAITING_CHANNEL_BLACKOUTS)
WEEKDAYS_MON_FRI = frozenset(range(5))
BLACKOUT_USAGE = ("Send dates as YYYY-MM-DD, or ranges like 2027-01-10 to 2027-01-15, "
                  "separated by commas. They are added to the list.")


def _channel_name(user_id, channel_id):
    for channel in Database.get_user_channels(user_id):
        if channel['channel_id'] == channel_id:
            return channel['channel_name']
    return channel_id


def _back(channel_id):
    return [InlineKeyboardButton("🔙 Back", callback_data=f"chs_ch_{channel_id}")]


def channel_schedule_screen(user_id, channel_id):
    """(HTML text, keyboard) of a channel's posting schedule."""
    rules = Database.get_slot_rules(user_id, channel_id)
    own = Database.get_channel_schedule(user_id, channel_id)

    def mark(is_own):
        return "" if is_own else " <i>(your default)</i>"

    has_own = any(own[key] is not None for key in ('start', 'jitter', 'weekdays')) or bool(own['blackouts'])
    spread = f"up to {rules.jitter} min later" if rules.jitter else "off"
    blackouts = html.escape(rules.describe_blackouts()) if rules.blackouts else "none"
    upcoming = next_slots(rules, 3, after=get_current_kyiv_time())
    upcoming_text = ", ".join(t.strftime('%a %d %b %H:%M') for t in upcoming) or "none found"
    text = (
        f"🗓 <b>Posting schedule: {html.escape(_channel_name(user_id, channel_id))}</b>\n\n"
        + ("This channel has its own rules. Parts marked <i>(your default)</i> follow your default schedule.\n\n"
           if has_own else "This channel follows your default schedule.\n\n")
        + f"<b>Window:</b> {html.escape(rules.describe_window())} (Kyiv){mark(own['start'] is not None)}\n"
        f"<b>Interval:</b> {html.escape(rules.describe_interval())}{mark(own['start'] is not None)}\n"
        f"<b>Random spread:</b> {spread}{mark(own['jitter'] is not None)}\n"
        f"<b>Posting days:</b> {html.escape(rules.describe_days())}\n"
        f"<b>Blackout dates:</b> {blackouts}\n\n"
        f"<b>Next free slots:</b> {html.escape(upcoming_text)}"
    )
    keyboard = [
        [InlineKeyboardButton("🕘 Window & interval", callback_data=f"chs_win_{channel_id}"),
         InlineKeyboardButton("🎲 Random spread", callback_data=f"chs_spr_{channel_id}")],
        [InlineKeyboardButton("📅 Posting days", callback_data=f"chs_days_{channel_id}"),
         InlineKeyboardButton("⛔ Blackout dates", callback_data=f"chs_bo_{channel_id}")],
    ]
    if has_own:
        keyboard.append([InlineKeyboardButton("↩️ Use my default", callback_data=f"chs_reset_{channel_id}")])
    keyboard.append([InlineKeyboardButton("🔙 Channels", callback_data="chs_list")])
    return text, InlineKeyboardMarkup(keyboard)


def _days_keyboard(channel_id, days):
    toggles = [InlineKeyboardButton(("✅ " if day in days else "▫️ ") + WEEKDAY_NAMES[day],
                                    callback_data=f"chs_wd_{day}_{channel_id}") for day in range(7)]
    return InlineKeyboardMarkup([
        toggles[:4], toggles[4:],
        [InlineKeyboardButton("Every day", callback_data=f"chs_wd_a_{channel_id}"),
         InlineKeyboardButton("Mon-Fri", callback_data=f"chs_wd_w_{channel_id}")],
        _back(channel_id),
    ])


def _spread_keyboard(channel_id, current, own):
    row = [InlineKeyboardButton(("✅ " if own and minutes == current else "") + (f"{minutes} min" if minutes else "Off"),
                                callback_data=f"chs_j_{minutes}_{channel_id}") for minutes in SPREAD_CHOICES]
    return InlineKeyboardMarkup([
        row[:3], row[3:],
        [InlineKeyboardButton(("✅ " if not own else "") + "Use my default", callback_data=f"chs_j_d_{channel_id}")],
        _back(channel_id),
    ])


async def show_channel_schedule_list(query, user, context=None):
    """Pick a channel whose posting schedule to change."""
    await migrate_username_channels(getattr(context, 'bot', None), user.id)
    channels = Database.get_user_channels(user.id)
    if not channels:
        await query.edit_message_text(
            "❌ No channels yet. Add one with /channels first.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back", callback_data="main_channels")]]))
        return
    rules = Database.get_channel_slot_rules(user.id, [c['channel_id'] for c in channels])
    keyboard = []
    for channel in channels:
        marker = " 🗓" if rules[channel['channel_id']][1] else ""
        keyboard.append([InlineKeyboardButton(f"📺 {channel['channel_name']}{marker}",
                                              callback_data=f"chs_ch_{channel['channel_id']}")])
    keyboard.append([InlineKeyboardButton("⚙️ My default schedule", callback_data="schedule_custom")])
    keyboard.append([InlineKeyboardButton("🔙 Back", callback_data="main_channels")])
    default = Database.get_slot_rules(user.id)
    await query.edit_message_text(
        "🗓 <b>Posting Schedules</b>\n\n"
        "A channel can have its own posting window, interval, random spread, posting days "
        "and blackout dates. Channels without their own rules follow your default schedule:\n"
        f"{html.escape(default.describe())} (Kyiv)\n\n"
        "Channels marked 🗓 have their own rules. Pick a channel:",
        reply_markup=InlineKeyboardMarkup(keyboard),
        parse_mode='HTML'
    )


async def handle_channel_schedule_callback(query, user, data, context=None):
    """All chs_ buttons."""
    if data == "chs_list":
        _leave_schedule_input(user.id)
        await show_channel_schedule_list(query, user, context)
        return

    action, _, rest = data[len("chs_"):].partition("_")
    value = None
    if action in ("wd", "j"):
        value, _, rest = rest.partition("_")
    channel_id = rest
    # SECURITY CHECK: the channel id comes from callback data
    if not channel_id or not Database.user_has_channel(user.id, channel_id):
        await query.answer("❌ You don't have access to this channel.", show_alert=True)
        return

    if action == "ch":
        _leave_schedule_input(user.id)
        text, keyboard = channel_schedule_screen(user.id, channel_id)
        await query.edit_message_text(text, reply_markup=keyboard, parse_mode='HTML')

    elif action == "win":
        Database.update_user_session(user.id, BotStates.WAITING_CHANNEL_SCHEDULE,
                                     {'schedule_channel_id': channel_id})
        rules = Database.get_slot_rules(user.id, channel_id)
        await query.edit_message_text(
            f"🕘 <b>Window and interval for {html.escape(_channel_name(user.id, channel_id))}</b>\n\n"
            f"<b>Now:</b> {html.escape(rules.describe_window())}, {html.escape(rules.describe_interval())}\n\n"
            f"{html.escape(WINDOW_USAGE)}\n\n"
            "A window may run past midnight, like 22:00 2:00. "
            "Send <code>-</code> to use your default window.",
            reply_markup=InlineKeyboardMarkup([_back(channel_id)]),
            parse_mode='HTML'
        )

    elif action == "spr":
        own = Database.get_channel_schedule(user.id, channel_id)['jitter'] is not None
        rules = Database.get_slot_rules(user.id, channel_id)
        await query.edit_message_text(
            "🎲 <b>Random spread</b>\n\n"
            "Each post goes out up to this many minutes after its slot, at random, so posts "
            "don't land on the same minute every day. A post never moves past its window or "
            "the next post's slot.",
            reply_markup=_spread_keyboard(channel_id, rules.jitter, own),
            parse_mode='HTML'
        )

    elif action == "j":
        if value == "d":
            Database.set_channel_schedule(user.id, channel_id, jitter=None)
            await query.answer("Random spread follows your default")
        else:
            jitter = int(value) if value.isdigit() else -1
            rules = Database.get_slot_rules(user.id, channel_id)
            if jitter not in SPREAD_CHOICES:
                await query.answer("Please pick a value from the list", show_alert=True)
                return
            problem = rules.with_(jitter=jitter).problem()
            if problem:
                await query.answer(problem, show_alert=True)
                return
            Database.set_channel_schedule(user.id, channel_id, jitter=jitter)
            await query.answer("✅ Random spread saved")
        text, keyboard = channel_schedule_screen(user.id, channel_id)
        await query.edit_message_text(text, reply_markup=keyboard, parse_mode='HTML')

    elif action == "days":
        rules = Database.get_slot_rules(user.id, channel_id)
        await query.edit_message_text(
            "📅 <b>Posting days</b>\n\nPosts to this channel are scheduled only on the ticked days. "
            "Tap a day to switch it on or off.",
            reply_markup=_days_keyboard(channel_id, rules.weekdays),
            parse_mode='HTML'
        )

    elif action == "wd":
        days = set(Database.get_slot_rules(user.id, channel_id).weekdays)
        if value == "a":
            days = set(ALL_WEEKDAYS)
        elif value == "w":
            days = set(WEEKDAYS_MON_FRI)
        elif value.isdigit() and int(value) in ALL_WEEKDAYS:
            days ^= {int(value)}
        else:
            await query.answer("Please pick a day from the list", show_alert=True)
            return
        if not days:
            await query.answer("Keep at least one posting day.", show_alert=True)
            return
        Database.set_channel_schedule(user.id, channel_id, weekdays=None if days == ALL_WEEKDAYS else days)
        await query.edit_message_reply_markup(reply_markup=_days_keyboard(channel_id, days))

    elif action == "bo":
        Database.update_user_session(user.id, BotStates.WAITING_CHANNEL_BLACKOUTS,
                                     {'schedule_channel_id': channel_id})
        blackouts = Database.get_channel_schedule(user.id, channel_id)['blackouts']
        current = html.escape(format_blackouts(blackouts)) if blackouts else "none"
        keyboard = []
        if blackouts:
            keyboard.append([InlineKeyboardButton("🧹 Clear all", callback_data=f"chs_boclr_{channel_id}")])
        keyboard.append(_back(channel_id))
        await query.edit_message_text(
            "⛔ <b>Blackout dates</b>\n\nNo posts to this channel are scheduled on these days.\n\n"
            f"<b>Now:</b> {current}\n\n{html.escape(BLACKOUT_USAGE)}",
            reply_markup=InlineKeyboardMarkup(keyboard),
            parse_mode='HTML'
        )

    elif action == "boclr":
        _leave_schedule_input(user.id)
        Database.set_channel_schedule(user.id, channel_id, blackouts=[])
        await query.answer("Blackout dates cleared")
        text, keyboard = channel_schedule_screen(user.id, channel_id)
        await query.edit_message_text(text, reply_markup=keyboard, parse_mode='HTML')

    elif action == "reset":
        Database.clear_channel_schedule(user.id, channel_id)
        await query.answer("This channel follows your default schedule again")
        text, keyboard = channel_schedule_screen(user.id, channel_id)
        await query.edit_message_text(text, reply_markup=keyboard, parse_mode='HTML')

    else:
        logger.warning(f"Unknown channel schedule action {data!r} from user {user.id}")


def _leave_schedule_input(user_id):
    mode, _session = Database.get_user_session(user_id)
    if mode in SCHEDULE_INPUT_STATES:
        Database.update_user_session(user_id, BotStates.IDLE)


def _input_channel(user, session_data):
    channel_id = (session_data or {}).get('schedule_channel_id')
    if channel_id and Database.user_has_channel(user.id, channel_id):
        return channel_id
    return None


async def _reply_with_screen(update, user, channel_id, title):
    text, keyboard = channel_schedule_screen(user.id, channel_id)
    await update.message.reply_text(f"{title}\n\n{text}", reply_markup=keyboard, parse_mode='HTML')


async def handle_channel_schedule_input(update: Update, user, text: str, session_data: dict):
    """Typed window and interval for a channel, or - for the default."""
    channel_id = _input_channel(user, session_data)
    if channel_id is None:
        Database.update_user_session(user.id, BotStates.IDLE)
        await update.message.reply_text("❌ Session expired. Please open /channels again.")
        return
    if text.strip() == '-':
        Database.set_channel_schedule(user.id, channel_id, window=None)
        Database.update_user_session(user.id, BotStates.IDLE)
        await _reply_with_screen(update, user, channel_id, "✅ <b>This channel uses your default window.</b>")
        return
    base = Database.get_slot_rules(user.id, channel_id)
    ok, rules, message = parse_window_input(text, base=base)
    if not ok:
        await update.message.reply_text(f"❌ {html.escape(message)}\n\nTry again, or send - for your default.",
                                        reply_markup=InlineKeyboardMarkup([_back(channel_id)]),
                                        parse_mode='HTML')
        return
    changes = {'window': (rules.start, rules.end, rules.interval)}
    if rules.jitter != base.jitter:
        # The spread must stay shorter than the new interval
        changes['jitter'] = rules.jitter
    Database.set_channel_schedule(user.id, channel_id, **changes)
    Database.update_user_session(user.id, BotStates.IDLE)
    note = "\n(The random spread was switched off: it must be shorter than the interval.)" if 'jitter' in changes else ""
    await _reply_with_screen(update, user, channel_id, f"✅ <b>Window saved!</b>{note}")


async def handle_channel_blackouts_input(update: Update, user, text: str, session_data: dict):
    """Typed blackout dates, added to the channel's list."""
    channel_id = _input_channel(user, session_data)
    if channel_id is None:
        Database.update_user_session(user.id, BotStates.IDLE)
        await update.message.reply_text("❌ Session expired. Please open /channels again.")
        return
    today = get_current_kyiv_time().date()
    ok, ranges, message = parse_blackouts(text, today, MAX_DAYS_AHEAD)
    if ok:
        current = Database.get_channel_schedule(user.id, channel_id)['blackouts']
        merged = merge_blackouts(list(current) + list(ranges), today=today)
        if len(merged) > MAX_BLACKOUTS:
            ok, message = False, f"That's more than {MAX_BLACKOUTS} separate blackout periods. Clear some first."
    if not ok:
        await update.message.reply_text(f"❌ {html.escape(message)}\n\n{html.escape(BLACKOUT_USAGE)}",
                                        reply_markup=InlineKeyboardMarkup([_back(channel_id)]),
                                        parse_mode='HTML')
        return
    Database.set_channel_schedule(user.id, channel_id, blackouts=merged)
    Database.update_user_session(user.id, BotStates.IDLE)
    await _reply_with_screen(update, user, channel_id, "✅ <b>Blackout dates saved!</b>")


# The handler modules call one another in cycles, so imports from sibling
# handler modules come last: when they run, everything above is defined.
from .channels import migrate_username_channels
from .scheduling import SPREAD_CHOICES
