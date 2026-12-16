"""Auto-split from the former bot/handlers.py - see __init__.py."""

import asyncio
import html
import random
from datetime import datetime, timedelta

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from ..database import Database, parse_dt
from ..utils import (
    calculate_custom_date_schedule, calculate_evenly_distributed_schedule,
    calculate_next_slot_times, format_daily_schedule, format_schedule_summary,
    generate_mini_calendar, get_calendar_navigation_dates, get_current_kyiv_time, get_kyiv_timezone,
    get_media_icon, parse_bulk_edit_input, parse_date_input, parse_schedule_input,
    TOO_FAR_AHEAD_MESSAGE, is_too_far_ahead, validate_schedule_params,
)
from ..states import BotStates
from .common import logger


# Scheduler will be accessed from application context

def get_shared_scheduler(context):
    """Return the application's running PostScheduler, or None if unavailable.

    Never construct a fallback PostScheduler() here: a fresh instance is
    never started, so jobs added to it silently never fire.
    """
    if context and getattr(context, 'application', None) and context.application.bot_data:
        return context.application.bot_data.get('scheduler')
    return None

def latest_scheduled_time_in_channels(user_id, channel_ids):
    """Latest pending scheduled time across the given channels, or None."""
    times = []
    for channel_id in set(channel_ids):
        latest = Database.get_latest_scheduled_time(user_id, channel_id)
        if latest is not None:
            times.append(latest if latest.tzinfo else get_kyiv_timezone().localize(latest))
    return max(times) if times else None

async def store_and_arm_posts(context, post_ids, schedule_times):
    """Give the posts their times and arm their jobs; returns the ids actually scheduled.

    The running scheduler stores the times itself (one short transaction, only
    posts still pending) and returns the ids it scheduled. Without it, or if it
    fails, the times are stored here and the 5-minute monitor arms the jobs.
    Posts that joined the queue meanwhile are not touched: nothing is cleared.
    """
    if not post_ids:
        return []
    times = dict(zip(post_ids, schedule_times))
    scheduler = get_shared_scheduler(context)
    if scheduler:
        try:
            scheduled = await scheduler.schedule_posts(list(post_ids), list(schedule_times))
            if isinstance(scheduled, (list, tuple)):
                return [post_id for post_id in scheduled if post_id in times]
            return list(post_ids)
        except Exception as e:
            logger.warning(f"Scheduler registration failed: {e} - times stored, monitor will arm the jobs")
    else:
        logger.error("Shared scheduler unavailable - times stored, relying on the overdue monitor")
    return await asyncio.to_thread(Database.set_scheduled_times, list(times.items()))

def plan_reschedule_all(user_id, start_hour, end_hour, interval_hours, channel_id=None):
    """New times for the user's pending posts, recurring ones left out: [(post_id, time)].

    Runs in a worker thread with its own connection. Posts keep their current
    order (scheduled ones by time, then the queue by upload); at each slot every
    channel gets its next post, so channels post side by side.
    """
    sql = ("SELECT id, channel_id, scheduled_time FROM posts "
           "WHERE user_id = ? AND status = 'pending' AND COALESCE(is_recurring, 0) = 0")
    params = [user_id]
    if channel_id:
        sql += " AND channel_id = ?"
        params.append(channel_id)
    conn = Database.get_connection()
    try:
        rows = conn.execute(sql + " ORDER BY created_at ASC, id ASC", params).fetchall()
    finally:
        conn.close()

    def order(row):
        when = parse_dt(row[2]) if row[2] else None
        return (0, when.timestamp()) if when else (1, 0)

    by_channel = {}
    for post_id, post_channel, _ in sorted(rows, key=order):  # sorted() keeps upload order on ties
        by_channel.setdefault(post_channel, []).append(post_id)
    if not by_channel:
        return []

    slots = calculate_next_slot_times(start_hour, end_hour, interval_hours,
                                      max(len(ids) for ids in by_channel.values()))
    plan = [(post_id, slots[i]) for ids in by_channel.values() for i, post_id in enumerate(ids)]
    return sorted(plan, key=lambda item: item[1])


async def reschedule_all_posts(context, user_id, settings=None, channel_id=None):
    """Move the user's pending non-recurring posts onto a fresh grid from now.

    settings is (start_hour, end_hour, interval_hours); the user's own schedule
    settings when None. Database work runs off the event loop. Returns the
    number of posts moved.
    """
    if settings is None:
        settings = await asyncio.to_thread(Database.get_scheduling_config, user_id)
    plan = await asyncio.to_thread(plan_reschedule_all, user_id, *settings, channel_id)
    if not plan:
        return 0
    post_ids = [post_id for post_id, _ in plan]
    times = [when for _, when in plan]
    return len(await store_and_arm_posts(context, post_ids, times))


def _every(interval_hours):
    return "Every hour" if interval_hours == 1 else f"Every {interval_hours} hours"


def _posts_by_channel(posts):
    """{channel_id: [post, ...]} in the order the posts come."""
    grouped = {}
    for post in posts:
        grouped.setdefault(post['channel_id'], []).append(post)
    return grouped

def schedule_all_times(user_id, posts, start_hour, end_hour, interval_hours):
    """Slots for "Schedule all" and batch scheduling.

    Starts at tomorrow's window at the earliest (the documented behaviour),
    and after the latest post already scheduled in the same channels, so
    separate runs continue the timeline instead of stacking on the same times.
    """
    tomorrow = get_current_kyiv_time().replace(tzinfo=None, hour=0, minute=0, second=0,
                                               microsecond=0) + timedelta(days=1)
    latest = latest_scheduled_time_in_channels(user_id, [post['channel_id'] for post in posts])
    return calculate_next_slot_times(start_hour, end_hour, interval_hours, len(posts),
                                     after=latest, not_before=tomorrow)

def _channel_label(channels, channel_id):
    """HTML-escaped display name for a channel id."""
    channel = next((ch for ch in channels if ch['channel_id'] == channel_id), None)
    return html.escape(channel['channel_name'] if channel else f"Unknown ({channel_id})")

def plan_scheduled_shuffle(user_id):
    """Randomly permuted times for the user's upcoming posts: [(post_id, new_time)].

    Times are permuted within each channel, so every channel keeps its slots.
    Recurring and overdue posts are left out. Runs in a worker thread.
    """
    conn = Database.get_connection()
    try:
        rows = conn.execute(
            "SELECT id, channel_id, scheduled_time FROM posts "
            "WHERE user_id = ? AND status = 'pending' AND scheduled_time IS NOT NULL "
            "AND COALESCE(is_recurring, 0) = 0", (user_id,)).fetchall()
    finally:
        conn.close()

    now = get_current_kyiv_time()
    by_channel = {}
    for post_id, channel_id, stored in rows:
        when = parse_dt(stored)
        if when is not None and when > now:
            by_channel.setdefault(channel_id, []).append((post_id, when))

    plan = []
    for posts in by_channel.values():
        if len(posts) < 2:
            continue
        times = [when for _, when in posts]
        random.shuffle(times)
        plan.extend((post_id, when) for (post_id, _), when in zip(posts, times))
    return plan


async def execute_scheduled_shuffle(query, user, context):
    """Randomly swap times among the user's already-scheduled future posts."""
    scheduler = get_shared_scheduler(context)
    if not scheduler:
        await query.answer("⚠️ Scheduler unavailable, try again later", show_alert=True)
        return

    plan = await asyncio.to_thread(plan_scheduled_shuffle, user.id)
    reassigned = await store_and_arm_posts(context, [p for p, _ in plan], [t for _, t in plan])
    if not reassigned:
        await query.answer("Nothing to shuffle - need at least 2 upcoming posts in a channel",
                           show_alert=True)
        return

    await query.answer(f"🔀 Shuffled {len(reassigned)} scheduled posts!")
    # Refresh the menu so the "Next post" summary reflects the new order
    try:
        message, reply_markup = build_main_menu(user)
        await query.edit_message_text(message, reply_markup=reply_markup, parse_mode='HTML')
    except Exception as e:
        if "message is not modified" not in str(e).lower():
            logger.warning(f"Could not refresh menu after shuffle: {e}")


async def schedule_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /schedule command"""
    user = update.effective_user

    message, reply_markup = build_schedule_options(user)
    await update.message.reply_text(message, reply_markup=reply_markup, parse_mode='HTML')

def build_schedule_options(user):
    """Build the scheduling options panel: (message, reply_markup).

    Shared by the /schedule command and the upload status message's
    "Schedule now" button.
    """
    # Check if user has unscheduled posts to schedule
    pending_posts = Database.get_unscheduled_posts(user.id)

    if not pending_posts:
        keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton("📤 Bulk upload", callback_data="main_mode1"),
             InlineKeyboardButton("📝 With captions", callback_data="main_mode2")],
            [InlineKeyboardButton("🏠 Menu", callback_data="back_to_main")]
        ])
        return ("❌ No posts to schedule yet.\n\nUpload some media first:", keyboard)

    # Check if user has channels configured
    channels = Database.get_user_channels(user.id)

    if not channels:
        keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton("➕ Add a channel", callback_data="channels_add")],
            [InlineKeyboardButton("🏠 Menu", callback_data="back_to_main")]
        ])
        return ("❌ <b>No channels configured!</b>\n\nAdd a channel first:", keyboard)

    # Get current scheduling config
    start_hour, end_hour, interval_hours = Database.get_scheduling_config(user.id)
    
    # Group posts by their assigned channels
    posts_by_channel = {}
    for post in pending_posts:
        channel_id = post['channel_id']
        if channel_id not in posts_by_channel:
            posts_by_channel[channel_id] = []
        posts_by_channel[channel_id].append(post)
    
    # Build channel info text showing posts per channel
    channel_info = "\n<b>Posts by Channel:</b>\n"
    for channel_id, posts in posts_by_channel.items():
        channel_info += f"• {_channel_label(channels, channel_id)}: {len(posts)} posts\n"
    
    keyboard = []
    
    # Since posts already have channels assigned, proceed directly to scheduling
    keyboard.append([InlineKeyboardButton("✅ Schedule All Posts", callback_data="schedule_current")])
    keyboard.append([InlineKeyboardButton("⏭️ Next Available Slot", callback_data="schedule_next_slot"),
                     InlineKeyboardButton("🔀 Shuffle order", callback_data="queue_shuffle")])
    keyboard.append([InlineKeyboardButton("⚙️ Change Settings", callback_data="schedule_custom"),
                     InlineKeyboardButton("📅 Custom Date", callback_data="schedule_custom_date")])
    keyboard.append([InlineKeyboardButton("🔄 Recurring Schedule", callback_data="schedule_recurring")])
    keyboard.append([InlineKeyboardButton("❌ Cancel", callback_data="schedule_cancel")])
    
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    # Get preview of scheduled posts by channel
    posts_by_channel = Database.get_scheduled_posts_by_channel(user.id)
    preview_text = ""
    if posts_by_channel:
        preview_text = "\n\n<b>Current scheduled posts:</b>\n"
        for channel_key, posts in posts_by_channel.items():
            preview_text += f"• {_channel_label(channels, channel_key)}: {len(posts)} posts\n"

    message = f"""
📅 <b>Schedule {len(pending_posts)} Posts</b>

<b>Current Settings:</b>
• Start: {start_hour}:00 (Kyiv time)
• End: {end_hour}:00 (Kyiv time)  
• Interval: Every {interval_hours} hours

{channel_info}
<b>Preview Schedule:</b>
{format_schedule_summary(schedule_all_times(user.id, pending_posts, start_hour, end_hour, interval_hours))}{preview_text}

Choose an option:
"""

    return message, reply_markup

async def execute_scheduling(query, user, context=None, selected_channel_id=None):
    """Execute scheduling with current settings"""
    pending_posts = Database.get_unscheduled_posts(user.id)
    
    if not pending_posts:
        await query.edit_message_text("❌ No posts to schedule.")
        return
    
    # Get user's channels for display purposes
    channels = Database.get_user_channels(user.id)
    if not channels:
        await query.edit_message_text(
            "❌ <b>No channels configured!</b>\n\n"
            "Please add a channel first using /channels command.",
            parse_mode='HTML'
        )
        return
    
    # Group posts by their assigned channels (they already have channel_id)
    posts_by_channel = {}
    for post in pending_posts:
        channel_id = post['channel_id']
        if channel_id not in posts_by_channel:
            posts_by_channel[channel_id] = []
        posts_by_channel[channel_id].append(post)
    
    # Get scheduling config
    start_hour, end_hour, interval_hours = Database.get_scheduling_config(user.id)
    
    # Calculate schedule times for all posts together, continuing after
    # whatever is already scheduled in these channels
    schedule_times = schedule_all_times(user.id, pending_posts, start_hour, end_hour, interval_hours)
    
    # Schedule all posts
    post_ids = [post['id'] for post in pending_posts]
    total_posts = len(post_ids)
    
    # For large batches, show progress message first
    if total_posts > 20:
        await query.edit_message_text(
            f"⏳ <b>Scheduling {total_posts} posts...</b>\n\n"
            f"This may take a moment. Please wait.",
            parse_mode='HTML'
        )
    
    # Store the times and arm the jobs; only the posts scheduled leave the queue
    scheduled_ids = set(await store_and_arm_posts(context, post_ids, schedule_times))
    schedule_times = [t for post_id, t in zip(post_ids, schedule_times) if post_id in scheduled_ids]
    posts_by_channel = _posts_by_channel([post for post in pending_posts if post['id'] in scheduled_ids])
    total_posts = len(schedule_times)
    logger.info(f"Scheduled {total_posts} of {len(post_ids)} queued posts")
    if not schedule_times:
        await query.edit_message_text("❌ No posts to schedule.")
        return
    
    # Build summary message showing channels
    channel_summary = ""
    for channel_id, posts in posts_by_channel.items():
        channel_summary += f"• <b>{_channel_label(channels, channel_id)}</b>: {len(posts)} posts\n"
    
    summary_text = format_schedule_summary(schedule_times)
    
    # Ensure message doesn't exceed Telegram's limit
    msg = (
        f"✅ <b>Successfully scheduled {total_posts} posts!</b>\n\n"
        f"<b>Channels:</b>\n{channel_summary}\n"
        f"<b>Schedule:</b>\n{summary_text}\n"
        f"You'll receive notifications when each post is published."
    )
    
    if len(msg) > 4000:
        msg = (
            f"✅ <b>Successfully scheduled {total_posts} posts!</b>\n\n"
            f"<b>Channels:</b>\n{channel_summary}\n"
            f"<b>First post:</b> {schedule_times[0].strftime('%Y-%m-%d %I:%M %p')}\n"
            f"<b>Last post:</b> {schedule_times[-1].strftime('%Y-%m-%d %I:%M %p')}\n\n"
            f"You'll receive notifications when each post is published."
        )
    
    done_nav = InlineKeyboardMarkup([
        [InlineKeyboardButton("👁 Preview schedule", callback_data="main_preview"),
         InlineKeyboardButton("🏠 Menu", callback_data="back_to_main")]
    ])
    try:
        await query.edit_message_text(msg, reply_markup=done_nav, parse_mode='HTML')
    except Exception:
        await query.message.reply_text(msg, reply_markup=done_nav, parse_mode='HTML')
    
    # Reset user session
    Database.update_user_session(user.id, BotStates.IDLE)

async def execute_next_slot_scheduling(query, user, context=None):
    """Execute scheduling starting from the next available slot while respecting default schedule hours"""
    pending_posts = Database.get_unscheduled_posts(user.id)
    
    if not pending_posts:
        await query.edit_message_text("❌ No posts to schedule.")
        return
    
    # Get user's channels for display purposes
    channels = Database.get_user_channels(user.id)
    if not channels:
        await query.edit_message_text(
            "❌ <b>No channels configured!</b>\n\n"
            "Please add a channel first using /channels command.",
            parse_mode='HTML'
        )
        return
    
    # Group posts by their assigned channels (they already have channel_id)
    posts_by_channel = {}
    for post in pending_posts:
        channel_id = post['channel_id']
        if channel_id not in posts_by_channel:
            posts_by_channel[channel_id] = []
        posts_by_channel[channel_id].append(post)
    
    # Get scheduling config
    start_hour, end_hour, interval_hours = Database.get_scheduling_config(user.id)
    
    # Start at the first free slot strictly after the latest scheduled post
    # (and after now), inside the daily window
    now = get_current_kyiv_time()
    latest_scheduled_time = Database.get_latest_scheduled_time(user.id)
    if latest_scheduled_time is not None and latest_scheduled_time.tzinfo is None:
        latest_scheduled_time = get_kyiv_timezone().localize(latest_scheduled_time)
    if latest_scheduled_time is not None and latest_scheduled_time <= now:
        latest_scheduled_time = None  # only future posts push the start back

    schedule_times = calculate_next_slot_times(start_hour, end_hour, interval_hours, len(pending_posts),
                                               after=latest_scheduled_time)
    
    # Schedule all posts
    post_ids = [post['id'] for post in pending_posts]
    total_posts = len(post_ids)
    
    logger.info(f"execute_next_slot_scheduling: Attempting to schedule {total_posts} posts")
    
    # For large batches, show progress message first
    if total_posts > 20:
        await query.edit_message_text(
            f"⏳ <b>Scheduling {total_posts} posts...</b>\n\n"
            f"This may take a moment. Please wait.",
            parse_mode='HTML'
        )
    
    # Store the times and arm the jobs; only the posts scheduled leave the queue
    scheduled_ids = set(await store_and_arm_posts(context, post_ids, schedule_times))
    schedule_times = [t for post_id, t in zip(post_ids, schedule_times) if post_id in scheduled_ids]
    posts_by_channel = _posts_by_channel([post for post in pending_posts if post['id'] in scheduled_ids])
    total_posts = len(schedule_times)
    logger.info(f"Scheduled {total_posts} of {len(post_ids)} queued posts (next slot)")
    if not schedule_times:
        await query.edit_message_text("❌ No posts to schedule.")
        return
    
    # Build summary message showing channels
    channel_summary = ""
    for channel_id, posts in posts_by_channel.items():
        channel_summary += f"• <b>{_channel_label(channels, channel_id)}</b>: {len(posts)} posts\n"
    
    # Format first post time for clarity
    first_time_str = schedule_times[0].strftime("%B %d at %H:%M")
    
    # Create a more informative message about the scheduling strategy
    if latest_scheduled_time:
        latest_str = latest_scheduled_time.strftime("%B %d at %H:%M")
        strategy_msg = f"⏭️ <b>Starting after your last scheduled post:</b>\n" \
                      f"Last scheduled: {latest_str}\n" \
                      f"Next available: {first_time_str} (Kyiv time)\n\n"
    else:
        strategy_msg = f"⏭️ <b>Starting from next available slot:</b>\n" \
                      f"First post: {first_time_str} (Kyiv time)\n\n"
    
    summary_text = format_schedule_summary(schedule_times)
    
    msg = (
        f"✅ <b>Successfully scheduled {total_posts} posts!</b>\n\n"
        f"{strategy_msg}"
        f"<b>Channels:</b>\n{channel_summary}\n"
        f"<b>Schedule:</b>\n{summary_text}\n"
        f"You'll receive notifications when each post is published."
    )
    
    if len(msg) > 4000:
        msg = (
            f"✅ <b>Successfully scheduled {total_posts} posts!</b>\n\n"
            f"{strategy_msg}"
            f"<b>Channels:</b>\n{channel_summary}\n"
            f"<b>First post:</b> {schedule_times[0].strftime('%Y-%m-%d %I:%M %p')}\n"
            f"<b>Last post:</b> {schedule_times[-1].strftime('%Y-%m-%d %I:%M %p')}\n\n"
            f"You'll receive notifications when each post is published."
        )
    
    done_nav = InlineKeyboardMarkup([
        [InlineKeyboardButton("👁 Preview schedule", callback_data="main_preview"),
         InlineKeyboardButton("🏠 Menu", callback_data="back_to_main")]
    ])
    try:
        await query.edit_message_text(msg, reply_markup=done_nav, parse_mode='HTML')
    except Exception:
        await query.message.reply_text(msg, reply_markup=done_nav, parse_mode='HTML')
    
    # Reset user session
    Database.update_user_session(user.id, BotStates.IDLE)

def _hour_grid(hours, prefix, columns=6):
    """Build an inline-keyboard grid of hour buttons."""
    rows = []
    for i in range(0, len(hours), columns):
        rows.append([InlineKeyboardButton(f"{h:02d}", callback_data=f"{prefix}{h}")
                     for h in hours[i:i + columns]])
    return rows

async def prompt_custom_schedule(query, user):
    """Prompt user for custom schedule settings - tap-based picker.

    Typed "start end interval" input still works as a fallback.
    """
    Database.update_user_session(user.id, BotStates.WAITING_SCHEDULE_INPUT)

    keyboard = _hour_grid(list(range(0, 24)), "cfg_s_")
    keyboard.append([InlineKeyboardButton("❌ Cancel", callback_data="cancel")])

    await query.edit_message_text(
        "⚙️ <b>Schedule Settings - Step 1 of 3</b>\n\n"
        "<b>Tap the hour of the first post of the day</b> (Kyiv time):\n\n"
        "<i>Or type all three at once, e.g. <code>10 20 2</code> = 10:00-20:00 every 2 hours.</i>",
        reply_markup=InlineKeyboardMarkup(keyboard),
        parse_mode='HTML'
    )

async def handle_schedule_config_callback(query, user, data):
    """Tap-based schedule config: cfg_s_{h} -> cfg_e_{h} -> cfg_i_{n}."""
    mode, session_data = Database.get_user_session(user.id)

    if data.startswith("cfg_s_"):
        start_hour = int(data.replace("cfg_s_", ""))
        session_data['cfg_start'] = start_hour
        Database.update_user_session(user.id, BotStates.WAITING_SCHEDULE_INPUT, session_data)

        keyboard = _hour_grid(list(range(start_hour + 1, 24)), "cfg_e_")
        keyboard.append([InlineKeyboardButton("🔙 Back", callback_data="schedule_custom"),
                         InlineKeyboardButton("❌ Cancel", callback_data="cancel")])
        await query.edit_message_text(
            f"⚙️ <b>Schedule Settings - Step 2 of 3</b>\n\n"
            f"Daily window starts at <b>{start_hour:02d}:00</b>.\n"
            f"<b>Tap the hour it should end:</b>",
            reply_markup=InlineKeyboardMarkup(keyboard),
            parse_mode='HTML'
        )

    elif data.startswith("cfg_e_"):
        end_hour = int(data.replace("cfg_e_", ""))
        start_hour = session_data.get('cfg_start')
        if start_hour is None or end_hour <= start_hour:
            await query.answer("Please pick the start hour first", show_alert=True)
            return
        session_data['cfg_end'] = end_hour
        Database.update_user_session(user.id, BotStates.WAITING_SCHEDULE_INPUT, session_data)

        window = end_hour - start_hour
        intervals = [i for i in (1, 2, 3, 4, 6, 8, 12) if i <= window]
        keyboard = [[InlineKeyboardButton(f"every {i}h", callback_data=f"cfg_i_{i}")
                     for i in intervals[j:j + 4]] for j in range(0, len(intervals), 4)]
        keyboard.append([InlineKeyboardButton("🔙 Back", callback_data=f"cfg_s_{start_hour}"),
                         InlineKeyboardButton("❌ Cancel", callback_data="cancel")])
        await query.edit_message_text(
            f"⚙️ <b>Schedule Settings - Step 3 of 3</b>\n\n"
            f"Daily window: <b>{start_hour:02d}:00 - {end_hour:02d}:00</b>.\n"
            f"<b>Tap the posting interval:</b>",
            reply_markup=InlineKeyboardMarkup(keyboard),
            parse_mode='HTML'
        )

    elif data.startswith("cfg_i_"):
        interval_hours = int(data.replace("cfg_i_", ""))
        start_hour = session_data.get('cfg_start')
        end_hour = session_data.get('cfg_end')
        if start_hour is None or end_hour is None:
            await query.answer("Please pick the hours first", show_alert=True)
            return

        Database.update_scheduling_config(user.id, start_hour, end_hour, interval_hours)
        session_data.pop('cfg_start', None)
        session_data.pop('cfg_end', None)
        Database.update_user_session(user.id, BotStates.IDLE, session_data)

        pending_posts = Database.get_unscheduled_posts(user.id)
        preview = ""
        keyboard = [[InlineKeyboardButton("🏠 Menu", callback_data="back_to_main")]]
        if pending_posts:
            schedule_times = schedule_all_times(user.id, pending_posts, start_hour, end_hour, interval_hours)
            preview = f"\n<b>Preview for your {len(pending_posts)} queued posts:</b>\n{format_schedule_summary(schedule_times)}\n"
            keyboard.insert(0, [InlineKeyboardButton("✅ Schedule posts now", callback_data="schedule_current")])

        await query.edit_message_text(
            f"✅ <b>Schedule saved!</b>\n\n"
            f"<b>Window:</b> {start_hour:02d}:00 - {end_hour:02d}:00 (Kyiv)\n"
            f"<b>Interval:</b> every {interval_hours}h\n"
            f"{preview}",
            reply_markup=InlineKeyboardMarkup(keyboard),
            parse_mode='HTML'
        )

async def prompt_custom_date_schedule(query, user):
    """Prompt user for custom date settings"""
    Database.update_user_session(user.id, BotStates.WAITING_DATE_INPUT)
    
    await query.edit_message_text(
        "📅 <b>Custom Date Scheduling</b>\n\n"
        "Please send your start date and time settings in this format:\n"
        "<code>YYYY-MM-DD HH:MM interval_hours</code>\n\n"
        "<b>Examples:</b>\n"
        "• <code>2025-07-25 10:00 2</code> - Start July 25th at 10am, every 2 hours\n"
        "• <code>2025-07-30 14:30 3</code> - Start July 30th at 2:30pm, every 3 hours\n"
        "• <code>2025-08-01 09:00 1</code> - Start August 1st at 9am, every hour\n\n"
        "<b>Note:</b> Times are in Kyiv timezone",
        parse_mode='HTML'
    )

async def handle_date_input(update: Update, user, text: str, session_data: dict, context=None):
    """Handle custom date input for both bulk scheduling and individual post editing"""
    
    # Check if we're editing a specific post
    editing_post_id = session_data.get('editing_post_id')
    
    if editing_post_id:
        # Handle individual post editing
        await handle_individual_post_edit(update, user, text, editing_post_id, context)
        return
    
    # Handle bulk scheduling (original functionality)
    valid, start_datetime, interval_hours, message = parse_date_input(text)
    
    if not valid:
        await update.message.reply_text(f"❌ {message}\n\nPlease try again:")
        return
    
    # Enforce default schedule window constraints for custom dates
    default_start, default_end, default_interval = Database.get_scheduling_config(user.id)
    start_hour = start_datetime.hour
    
    if start_hour < default_start or start_hour >= default_end:
        await update.message.reply_text(
            f"❌ <b>Schedule window violation!</b>\n\n"
            f"Your custom time: {start_datetime.strftime('%H:%M')}\n"
            f"Your default window: {default_start}:00 - {default_end}:00\n\n"
            f"<b>Custom schedules must respect your default window.</b>\n"
            f"Please use a time within your configured range, or use /schedule to change your defaults.\n\n"
            f"Try again:",
            parse_mode='HTML'
        )
        return
    
    # Get pending posts
    pending_posts = Database.get_unscheduled_posts(user.id)
    
    if not pending_posts:
        await update.message.reply_text("❌ No posts to schedule.")
        Database.update_user_session(user.id, BotStates.IDLE)
        return
    
    # Calculate schedule times starting from the custom date
    # Later posts follow the same daily window rule as the first one
    try:
        schedule_times = calculate_custom_date_schedule(start_datetime, interval_hours, len(pending_posts),
                                                        default_start, default_end)
    except OverflowError:
        schedule_times = None
    if not schedule_times or is_too_far_ahead(schedule_times[-1]):
        last = ""
        if schedule_times:
            last = (f" The last of your {len(pending_posts)} posts would go out on "
                    f"{schedule_times[-1].strftime('%Y-%m-%d')}.")
        await update.message.reply_text(
            f"❌ {TOO_FAR_AHEAD_MESSAGE}{last}\n\n"
            f"Use a shorter interval or an earlier date. Please try again:"
        )
        return
    
    # Execute the scheduling with custom dates
    await execute_custom_date_scheduling(update, user, pending_posts, schedule_times, context)

async def execute_custom_date_scheduling(update: Update, user, pending_posts: list, schedule_times: list, context=None):
    """Execute scheduling with custom dates"""
    try:
        # Store the times and arm the jobs; only the posts scheduled leave the queue
        post_ids = [post['id'] for post in pending_posts[:len(schedule_times)]]
        scheduled_ids = set(await store_and_arm_posts(context, post_ids, schedule_times[:len(post_ids)]))
        schedule_times = [t for post_id, t in zip(post_ids, schedule_times) if post_id in scheduled_ids]
        pending_posts = [post for post in pending_posts if post['id'] in scheduled_ids]
        if not pending_posts:
            await update.message.reply_text("❌ No posts to schedule.")
            Database.update_user_session(user.id, BotStates.IDLE)
            return
        
        # Get channels for summary
        channels = Database.get_user_channels(user.id)
        channel_summary = ""
        posts_by_channel = _posts_by_channel(pending_posts)
        
        for channel_id, posts in posts_by_channel.items():
            channel = next((ch for ch in channels if ch['channel_id'] == channel_id), None)
            channel_name = channel['channel_name'] if channel else f"Unknown ({channel_id})"
            channel_summary += f"• {channel_name}: {len(posts)} posts\n"
        
        await update.message.reply_text(
            f"✅ Successfully scheduled {len(pending_posts)} posts with custom dates!\n\n"
            f"Channels:\n{channel_summary}\n"
            f"Schedule:\n{format_schedule_summary(schedule_times)}\n"
            f"You'll receive notifications when each post is published."
        )
        
        # Reset user session
        Database.update_user_session(user.id, BotStates.IDLE)
        
    except Exception as e:
        logger.error(f"Error in custom date scheduling: {e}")
        await update.message.reply_text(
            f"❌ Error scheduling posts: {str(e)}\n\n"
            "Please try again or contact support."
        )
        Database.update_user_session(user.id, BotStates.IDLE)

async def handle_schedule_input(update: Update, user, text: str, session_data: dict):
    """Handle custom schedule input"""
    valid, start_hour, end_hour, interval_hours, message = parse_schedule_input(text)
    
    if not valid:
        await update.message.reply_text(f"❌ {message}\n\nPlease try again:")
        return
    
    # Update scheduling config
    Database.update_scheduling_config(user.id, start_hour, end_hour, interval_hours)
    
    # Settings are saved - stop treating the next message as schedule input
    Database.update_user_session(user.id, BotStates.IDLE)

    # Only queued (not yet scheduled) posts are scheduled by the confirm button
    pending_posts = Database.get_unscheduled_posts(user.id)
    
    if not pending_posts:
        await update.message.reply_text("❌ No posts to schedule.")
        return
    
    # Calculate and show preview - the same slots "Confirm" will use
    schedule_times = schedule_all_times(user.id, pending_posts, start_hour, end_hour, interval_hours)
    
    # Posts already carry their channel, so confirming schedules them directly
    keyboard = [
        [InlineKeyboardButton("✅ Confirm Schedule", callback_data="schedule_current")],
        [InlineKeyboardButton("❌ Cancel", callback_data="schedule_cancel")]
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    await update.message.reply_text(
        f"✅ <b>Schedule Updated!</b>\n\n"
        f"<b>New Settings:</b>\n"
        f"• Start: {start_hour}:00 (Kyiv time)\n"
        f"• End: {end_hour}:00 (Kyiv time)\n"
        f"• Interval: Every {interval_hours} hours\n\n"
        f"<b>Preview for {len(pending_posts)} posts:</b>\n"
        f"{format_schedule_summary(schedule_times)}",
        reply_markup=reply_markup,
        parse_mode='HTML'
    )

async def clearscheduled_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /clearscheduled command - clear all scheduled posts"""
    user = update.effective_user
    
    # Get scheduled posts by channel
    scheduled_posts_by_channel = Database.get_scheduled_posts_by_channel(user.id)
    total_scheduled = sum(len(posts) for posts in scheduled_posts_by_channel.values())
    
    if total_scheduled == 0:
        await update.message.reply_text(
            "📅 <b>No Scheduled Posts</b>\n\n"
            "You don't have any scheduled posts to clear.\n\n"
            "Use /schedule to set up automatic posting!",
            parse_mode='HTML'
        )
        return
    
    # Build channel breakdown for display
    channel_breakdown = ""
    for channel_id, posts in scheduled_posts_by_channel.items():
        if posts:
            # Get channel name
            channels = Database.get_user_channels(user.id)
            channel_name = next((ch['channel_name'] for ch in channels if ch['channel_id'] == channel_id), channel_id)
            channel_breakdown += f"• {html.escape(channel_name)}: {len(posts)} posts\n"
    
    # Show options: clear all or select channel
    keyboard = [
        [InlineKeyboardButton("🗑 Clear All Scheduled", callback_data="clearscheduled_confirm_all")],
        [InlineKeyboardButton("📺 Select Channel", callback_data="clearscheduled_select_channel")],
        [InlineKeyboardButton("❌ Cancel", callback_data="cancel")]
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    message = f"""
⚠️ <b>Clear Scheduled Posts</b>

You have <b>{total_scheduled} scheduled posts</b> across your channels:

{channel_breakdown}
Choose an option:
"""
    
    await update.message.reply_text(message, reply_markup=reply_markup, parse_mode='HTML')

async def help_scheduled_posts_handler(query, user):
    """Display channel selection for viewing scheduled posts"""
    channels = Database.get_user_channels(user.id)
    
    if not channels:
        keyboard = [
            [InlineKeyboardButton("➕ Add Your First Channel", callback_data="channels_add")],
            [InlineKeyboardButton("🔙 Back to Help", callback_data="main_help")]
        ]
        reply_markup = InlineKeyboardMarkup(keyboard)
        
        message = """
📅 <b>Scheduled Posts</b>

❌ No channels configured yet.

Add a channel first to view your scheduled posts.
"""
        await query.edit_message_text(message, reply_markup=reply_markup, parse_mode='HTML')
        return
    
    keyboard = []
    for channel in channels:
        keyboard.append([InlineKeyboardButton(
            f"📺 {channel['channel_name']}", 
            callback_data=f"help_channel_posts_{channel['channel_id']}"
        )])
    
    keyboard.append([InlineKeyboardButton("🔙 Back to Help", callback_data="main_help")])
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    message = f"""
📅 <b>Scheduled Posts</b>

Select a channel to view scheduled posts:

<b>Available Channels:</b> {len(channels)}
"""
    
    await query.edit_message_text(message, reply_markup=reply_markup, parse_mode='HTML')

async def handle_clearscheduled_callback(query, user, data, context=None):
    """Handle clearscheduled confirmation callbacks"""
    if data == "clearscheduled_confirm_all":
        # Cancel the scheduler jobs FIRST (while the rows still exist to find
        # them), without touching the unscheduled queue
        try:
            scheduler = get_shared_scheduler(context)
            if scheduler:
                scheduler.cancel_user_posts(user.id, clear_queue=False)
            else:
                logger.error("Shared scheduler unavailable in clearscheduled - active jobs not cancelled")
        except Exception as e:
            logger.warning(f"Failed to cancel scheduled jobs: {e}")

        # Then clear the scheduled posts from the database
        cleared_count = Database.clear_scheduled_posts(user.id)
        
        await query.edit_message_text(
            f"✅ <b>Scheduled Posts Cleared</b>\n\n"
            f"Successfully cleared <b>{cleared_count} scheduled posts</b> and removed all media files.\n\n"
            f"Your posting schedule has been reset. Use /mode1 or /mode2 to upload new content!",
            parse_mode='HTML'
        )
    
    elif data == "clearscheduled_select_channel":
        # Show channel selection for clearing specific channel
        channels = Database.get_user_channels(user.id)
        
        if not channels:
            await query.edit_message_text(
                "❌ <b>No Channels Found</b>\n\n"
                "You need to add channels first using /channels command.",
                parse_mode='HTML'
            )
            return
        
        # Get scheduled posts by channel to show only channels with scheduled posts
        scheduled_posts_by_channel = Database.get_scheduled_posts_by_channel(user.id)
        channels_with_posts = [ch for ch in channels if ch['channel_id'] in scheduled_posts_by_channel and scheduled_posts_by_channel[ch['channel_id']]]
        
        if not channels_with_posts:
            await query.edit_message_text(
                "📅 <b>No Channels with Scheduled Posts</b>\n\n"
                "None of your channels have scheduled posts to clear.",
                parse_mode='HTML'
            )
            return
        
        keyboard = []
        for channel in channels_with_posts:
            posts_count = len(scheduled_posts_by_channel.get(channel['channel_id'], []))
            keyboard.append([InlineKeyboardButton(
                f"🗑 {channel['channel_name']} ({posts_count} posts)", 
                callback_data=f"clearscheduled_channel_{channel['channel_id']}"
            )])
        
        keyboard.append([InlineKeyboardButton("❌ Cancel", callback_data="cancel")])
        reply_markup = InlineKeyboardMarkup(keyboard)
        
        await query.edit_message_text(
            "📺 <b>Select Channel to Clear</b>\n\n"
            "Choose which channel's scheduled posts to clear:",
            reply_markup=reply_markup,
            parse_mode='HTML'
        )
    
    elif data.startswith("clearscheduled_channel_"):
        channel_id = data.replace("clearscheduled_channel_", "")
        
        # SECURITY CHECK: Verify user owns the channel before clearing posts
        if not Database.user_has_channel(user.id, channel_id):
            logger.error(f"Security violation: User {user.id} attempted to clear scheduled posts for channel {channel_id} they don't own")
            await query.edit_message_text(
                "❌ <b>Security Error</b>\n\nYou don't have access to this channel.",
                parse_mode='HTML'
            )
            return
        
        # Get channel info
        channels = Database.get_user_channels(user.id)
        channel = next((ch for ch in channels if ch['channel_id'] == channel_id), None)
        
        if not channel:
            await query.edit_message_text("❌ Channel not found.")
            return
        
        # Cancel this channel's scheduler jobs before deleting the rows
        try:
            scheduler = get_shared_scheduler(context)
            if scheduler:
                for post in Database.get_pending_posts(user.id, channel_id=channel_id):
                    await scheduler.cancel_post_job(post['id'])
        except Exception as e:
            logger.warning(f"Failed to cancel channel jobs: {e}")

        # Clear scheduled posts for this channel
        cleared_count = Database.clear_scheduled_posts(user.id, channel_id)
        
        await query.edit_message_text(
            f"✅ <b>Channel Scheduled Posts Cleared</b>\n\n"
            f"Successfully cleared <b>{cleared_count} scheduled posts</b> from channel:\n"
            f"<b>{html.escape(channel['channel_name'])}</b> ({html.escape(channel_id)})\n\n"
            f"Media files have been removed. Other channels' schedules remain intact.",
            parse_mode='HTML'
        )

async def calendar_view_handler(query, user):
    """Display calendar view with scheduled posts"""
    from ..utils import get_current_kyiv_time
    
    current_time = get_current_kyiv_time()
    await show_calendar_month(query, user, current_time.year, current_time.month)

async def show_calendar_month(query, user, year: int, month: int):
    """Show calendar for specific month with scheduled posts"""
    from calendar import monthrange
    
    # Get posts for the entire month
    start_date = datetime(year, month, 1)
    last_day = monthrange(year, month)[1]
    end_date = datetime(year, month, last_day)
    
    posts_by_date = Database.get_posts_by_date_range(user.id, start_date, end_date)
    
    # Generate calendar view
    calendar_text = generate_mini_calendar(year, month, posts_by_date)
    
    # Add summary
    total_posts = sum(len(posts) for posts in posts_by_date.values())
    calendar_text += f"\n📊 <b>Total posts this month:</b> {total_posts}\n"
    
    if total_posts > 0:
        calendar_text += "\n<b>📅 Click on a date below to see detailed schedule:</b>\n"
    
    # Create navigation and date selection buttons
    prev_month, next_month = get_calendar_navigation_dates(datetime(year, month, 1))
    
    keyboard = []
    
    # Navigation buttons
    keyboard.append([
        InlineKeyboardButton("⬅️ Previous", callback_data=f"cal_nav_{prev_month.year}_{prev_month.month}"),
        InlineKeyboardButton("➡️ Next", callback_data=f"cal_nav_{next_month.year}_{next_month.month}")
    ])
    
    # Date selection buttons for days with posts
    if posts_by_date:
        date_buttons = []
        for date_str in sorted(posts_by_date.keys())[:12]:  # Limit to 12 buttons
            date_obj = datetime.strptime(date_str, '%Y-%m-%d')
            day_num = date_obj.day
            post_count = len(posts_by_date[date_str])
            date_buttons.append(InlineKeyboardButton(
                f"{day_num} ({post_count})", 
                callback_data=f"cal_day_{date_str}"
            ))
        
        # Arrange date buttons in rows of 4
        for i in range(0, len(date_buttons), 4):
            keyboard.append(date_buttons[i:i+4])
    
    # Quick actions
    keyboard.append([
        InlineKeyboardButton("📅 Today", callback_data="cal_today"),
        InlineKeyboardButton("📊 This Week", callback_data="cal_week")
    ])
    
    keyboard.append([InlineKeyboardButton("🔙 Back to Menu", callback_data="back_to_main")])
    
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    await query.edit_message_text(calendar_text, reply_markup=reply_markup, parse_mode='HTML')

async def handle_calendar_callback(query, user, data):
    """Handle calendar-related callbacks"""
    if data.startswith("cal_nav_"):
        # Navigation: cal_nav_YYYY_MM
        parts = data.split("_")
        year, month = int(parts[2]), int(parts[3])
        await show_calendar_month(query, user, year, month)
        
    elif data.startswith("cal_day_"):
        # Day view: cal_day_YYYY-MM-DD
        date_str = data.replace("cal_day_", "")
        await show_calendar_day(query, user, date_str)
        
    elif data == "cal_today":
        from ..utils import get_current_kyiv_time
        current_time = get_current_kyiv_time()
        today_str = current_time.strftime('%Y-%m-%d')
        await show_calendar_day(query, user, today_str)
        
    elif data == "cal_week":
        await show_calendar_week(query, user)

async def show_calendar_day(query, user, date_str: str):
    """Show detailed schedule for a specific day"""
    try:
        date_obj = datetime.strptime(date_str, '%Y-%m-%d')
    except ValueError:
        await query.edit_message_text("❌ Invalid date format.")
        return
    
    # Get posts for this specific day
    posts_by_date = Database.get_posts_by_date_range(user.id, date_obj, date_obj)
    posts = posts_by_date.get(date_str, [])
    
    # Format the day schedule
    schedule_text = format_daily_schedule(date_str, posts)
    
    # Add quick stats
    if posts:
        channel_counts = {}
        for post in posts:
            channel = post['channel_name']
            channel_counts[channel] = channel_counts.get(channel, 0) + 1
        
        schedule_text += "\n<b>📊 Channels Summary:</b>\n"
        for channel, count in channel_counts.items():
            schedule_text += f"• {html.escape(channel)}: {count} posts\n"
    
    # Navigation buttons
    keyboard = [
        [InlineKeyboardButton("📅 Back to Calendar", callback_data=f"cal_nav_{date_obj.year}_{date_obj.month}")],
        [InlineKeyboardButton("🔙 Back to Menu", callback_data="back_to_main")]
    ]
    
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    await query.edit_message_text(schedule_text, reply_markup=reply_markup, parse_mode='HTML')

async def show_calendar_week(query, user):
    """Show weekly overview of scheduled posts"""
    from ..utils import get_current_kyiv_time
    
    current_time = get_current_kyiv_time()
    
    # Get start of week (Monday)
    days_since_monday = current_time.weekday()
    week_start = current_time - timedelta(days=days_since_monday)
    week_end = week_start + timedelta(days=6)
    
    # Get posts for the week
    posts_by_date = Database.get_posts_by_date_range(user.id, week_start, week_end)
    
    # Format week view
    week_text = f"📅 <b>Week of {week_start.strftime('%B %d')} - {week_end.strftime('%B %d, %Y')}</b>\n\n"
    
    total_posts = 0
    for i in range(7):
        day = week_start + timedelta(days=i)
        date_str = day.strftime('%Y-%m-%d')
        day_name = day.strftime('%A')
        day_posts = posts_by_date.get(date_str, [])
        
        if day_posts:
            total_posts += len(day_posts)
            week_text += f"📅 <b>{day_name} ({day.day})</b>: {len(day_posts)} posts\n"
            
            # Show first few posts
            for post in day_posts[:3]:
                time_str = post['scheduled_time'].strftime('%H:%M')
                icon = get_media_icon(post['media_type'])
                week_text += f"  🕐 {time_str} {icon} → {html.escape(post['channel_name'][:20])}\n"
            
            if len(day_posts) > 3:
                week_text += f"  ... and {len(day_posts) - 3} more\n"
            week_text += "\n"
        else:
            week_text += f"📅 <b>{day_name} ({day.day})</b>: No posts\n"
    
    week_text += f"\n📊 <b>Total posts this week:</b> {total_posts}"
    
    # Navigation buttons
    keyboard = [
        [InlineKeyboardButton("📅 Back to Calendar", callback_data=f"cal_nav_{current_time.year}_{current_time.month}")],
        [InlineKeyboardButton("🔙 Back to Menu", callback_data="back_to_main")]
    ]
    
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    await query.edit_message_text(week_text, reply_markup=reply_markup, parse_mode='HTML')

# Bulk Edit Functionality

async def bulkedit_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /bulkedit command to redistribute scheduled posts"""
    user = update.effective_user
    
    # Check if user has scheduled posts
    posts = Database.get_scheduled_posts_for_channel(user.id)
    
    if not posts:
        await update.message.reply_text(
            "❌ <b>No scheduled posts found!</b>\n\n"
            "You need to have posts scheduled before you can bulk edit them.\n"
            "Upload and schedule posts using /mode1 or /mode2 first.",
            parse_mode='HTML'
        )
        return
    
    # Get user channels
    channels = Database.get_user_channels(user.id)
    
    if not channels:
        await update.message.reply_text(
            "❌ <b>No channels configured!</b>\n\n"
            "Please add a channel first using /channels command.",
            parse_mode='HTML'
        )
        return
    
    # Group posts by channel and mode
    posts_by_channel = {}
    posts_by_mode = {"mode1": [], "mode2": [], "recurring": [], "multibatch": []}
    
    for post in posts:
        channel_id = post['channel_id']
        if channel_id not in posts_by_channel:
            posts_by_channel[channel_id] = []
        posts_by_channel[channel_id].append(post)
        
        # Group by mode (based on description patterns and recurring status)
        if post.get('is_recurring'):
            posts_by_mode["recurring"].append(post)
        elif post.get('batch_id'):
            posts_by_mode["multibatch"].append(post)
        elif post.get('description') and len(post['description']) > 50:
            posts_by_mode["mode2"].append(post)
        else:
            posts_by_mode["mode1"].append(post)  # Mode 1 typically has auto descriptions or short ones
    
    # Build info text with channel and mode breakdown
    info_text = "<b>📋 Your scheduled posts:</b>\n\n"
    
    # Channel breakdown
    info_text += "<b>📺 By Channel:</b>\n"
    for channel_id, channel_posts in posts_by_channel.items():
        info_text += f"• {_channel_label(channels, channel_id)}: {len(channel_posts)} posts\n"
    
    # Mode breakdown
    info_text += "\n<b>📱 By Upload Mode:</b>\n"
    if posts_by_mode["mode1"]:
        info_text += f"• 📸 Bulk uploads: {len(posts_by_mode['mode1'])} posts\n"
    if posts_by_mode["mode2"]:
        info_text += f"• 📝 With captions: {len(posts_by_mode['mode2'])} posts\n"
    if posts_by_mode["recurring"]:
        info_text += f"• 🔄 Recurring: {len(posts_by_mode['recurring'])} posts\n"
    if posts_by_mode["multibatch"]:
        info_text += f"• 🔧 Multi-batch: {len(posts_by_mode['multibatch'])} posts\n"
    
    # Create keyboard with all selection options
    keyboard = []
    
    # Option to edit all posts
    keyboard.append([InlineKeyboardButton(f"🔄 All Posts ({len(posts)})", callback_data="bulkedit_all")])
    
    # Mode-based options
    keyboard.append([InlineKeyboardButton("📱 Select by Upload Mode", callback_data="bulkedit_modes")])
    
    # Channel-based options  
    keyboard.append([InlineKeyboardButton("📺 Select by Channel", callback_data="bulkedit_channels")])
    
    keyboard.append([InlineKeyboardButton("❌ Cancel", callback_data="back_to_main")])
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    message = f"""
🔄 <b>Bulk Edit - Redistribute Posts</b>

{info_text}

<b>⏰ What this does:</b>
• Spreads posts evenly across time range
• Maintains channel assignments
• Preserves post content and descriptions

<b>Choose selection method:</b>
"""
    
    await update.message.reply_text(message, reply_markup=reply_markup, parse_mode='HTML')

async def handle_bulk_edit_callback(query, user, data):
    """Handle bulk edit callback queries"""
    # Not answered here: the mode pickers answer with a "no posts" alert, and a
    # query takes only one answer. The dispatcher answers when nothing else did.
    logger.info(f"Processing bulk edit callback: {data} for user {user.id}")

    if data == "bulkedit_all":
        # Redistribute all scheduled posts
        posts = Database.get_scheduled_posts_for_channel(user.id)
        await prompt_bulk_edit_settings(query, user, posts, "All Posts")
    
    elif data == "bulkedit_modes":
        # Show mode selection menu
        await show_mode_selection_menu(query, user)
        
    elif data == "bulkedit_channels":
        # Show channel selection menu
        await show_channel_selection_menu(query, user)
    
    elif data.startswith("bulkedit_mode_"):
        if data.startswith("bulkedit_mode_all_"):
            # Redistribute all posts from specific mode
            mode = data.replace("bulkedit_mode_all_", "")
            await handle_mode_all_selection(query, user, mode)
        elif data.startswith("bulkedit_mode_channel_"):
            # Redistribute posts from specific mode and channel
            parts = data.replace("bulkedit_mode_channel_", "").split("_", 1)
            if len(parts) >= 2:
                mode = parts[0]
                channel_id = parts[1]
                await handle_bulk_edit_mode_channel_selection(query, user, mode, channel_id)
        else:
            # Show channel selection for specific mode
            mode = data.replace("bulkedit_mode_", "")
            await handle_mode_selection(query, user, mode)
    
    elif data.startswith("bulkedit_channel_"):
        # Redistribute posts for specific channel
        channel_id = data.replace("bulkedit_channel_", "")
        posts = Database.get_scheduled_posts_for_channel(user.id, channel_id)
        
        # Get channel name
        channels = Database.get_user_channels(user.id)
        channel = next((ch for ch in channels if ch['channel_id'] == channel_id), None)
        channel_name = channel['channel_name'] if channel else f"Channel {channel_id}"
        
        await prompt_bulk_edit_settings(query, user, posts, channel_name)
    
    elif data == "bulkedit_back":
        # Go back to main bulk edit menu - restart the bulkedit process  
        posts = Database.get_scheduled_posts_for_channel(user.id)
        channels = Database.get_user_channels(user.id)
        
        if not posts:
            await query.edit_message_text(
                "❌ <b>No scheduled posts found!</b>\n\n"
                "You need to have posts scheduled before you can bulk edit them.",
                parse_mode='HTML'
            )
            return
        
        # Rebuild the main menu (same logic as bulkedit_handler)
        posts_by_channel = {}
        posts_by_mode = {"mode1": [], "mode2": [], "recurring": [], "multibatch": []}
        
        for post in posts:
            channel_id = post['channel_id']
            if channel_id not in posts_by_channel:
                posts_by_channel[channel_id] = []
            posts_by_channel[channel_id].append(post)
            
            # Group by mode
            if post.get('is_recurring'):
                posts_by_mode["recurring"].append(post)
            elif post.get('batch_id'):
                posts_by_mode["multibatch"].append(post)
            elif post.get('description') and len(post['description']) > 50:
                posts_by_mode["mode2"].append(post)
            else:
                posts_by_mode["mode1"].append(post)
        
        # Build info text
        info_text = "<b>📋 Your scheduled posts:</b>\n\n"
        info_text += "<b>📺 By Channel:</b>\n"
        for channel_id, channel_posts in posts_by_channel.items():
            info_text += f"• {_channel_label(channels, channel_id)}: {len(channel_posts)} posts\n"
        
        info_text += "\n<b>📱 By Upload Mode:</b>\n"
        if posts_by_mode["mode1"]:
            info_text += f"• 📸 Bulk uploads: {len(posts_by_mode['mode1'])} posts\n"
        if posts_by_mode["mode2"]:
            info_text += f"• 📝 With captions: {len(posts_by_mode['mode2'])} posts\n"
        if posts_by_mode["recurring"]:
            info_text += f"• 🔄 Recurring: {len(posts_by_mode['recurring'])} posts\n"
        if posts_by_mode["multibatch"]:
            info_text += f"• 🔧 Multi-batch: {len(posts_by_mode['multibatch'])} posts\n"
        
        keyboard = [
            [InlineKeyboardButton(f"🔄 All Posts ({len(posts)})", callback_data="bulkedit_all")],
            [InlineKeyboardButton("📱 Select by Upload Mode", callback_data="bulkedit_modes")],
            [InlineKeyboardButton("📺 Select by Channel", callback_data="bulkedit_channels")],
            [InlineKeyboardButton("❌ Cancel", callback_data="back_to_main")]
        ]
        reply_markup = InlineKeyboardMarkup(keyboard)
        
        message = f"""
🔄 <b>Bulk Edit - Redistribute Posts</b>

{info_text}

<b>⏰ What this does:</b>
• Spreads posts evenly across time range
• Maintains channel assignments
• Preserves post content and descriptions

<b>Choose selection method:</b>
"""
        
        await query.edit_message_text(message, reply_markup=reply_markup, parse_mode='HTML')

async def prompt_bulk_edit_settings(query, user, posts, scope_name):
    """Prompt user for bulk edit time range settings"""
    try:
        # Check if BotStates has the required attribute
        if not hasattr(BotStates, 'WAITING_BULK_EDIT_INPUT'):
            logger.error("BotStates.WAITING_BULK_EDIT_INPUT not available")
            await query.edit_message_text(
                "❌ Configuration error. Please restart the bot.",
                parse_mode='HTML'
            )
            return
        
        Database.update_user_session(user.id, BotStates.WAITING_BULK_EDIT_INPUT, {
            'posts': [post['id'] for post in posts],
            'scope': scope_name
        })
    except Exception as e:
        logger.error(f"Error setting up bulk edit session: {e}")
        await query.edit_message_text(
            f"❌ Error setting up bulk edit: {html.escape(str(e))}",
            parse_mode='HTML'
        )
        return
    
    # Get current scheduling config as default
    start_hour, end_hour, interval_hours = Database.get_scheduling_config(user.id)
    
    message = f"""
⏰ <b>Bulk Edit:</b> {html.escape(scope_name)}

<b>📊 Posts to redistribute:</b> {len(posts)}

<b>Enter your schedule parameters:</b>
<code>start_hour end_hour [interval] [YYYY-MM-DD]</code>

<b>Examples:</b>
• <code>10 20</code> - 10 AM to 8 PM, auto intervals (starting tomorrow)
• <code>10 20 2</code> - 10 AM to 8 PM, every 2 hours (starting tomorrow)
• <code>10 20 2025-07-25</code> - 10 AM to 8 PM, auto intervals, July 25th
• <code>10 20 2 2025-07-25</code> - 10 AM to 8 PM, every 2 hours, July 25th
• <code>9 18 1</code> - 9 AM to 6 PM, every 1 hour (starting tomorrow)

<b>Current default:</b> <code>{start_hour} {end_hour} {interval_hours}</code>

<b>⚡ How it works:</b>
• Auto intervals: Posts spread evenly across time range
• Fixed intervals: Posts every X hours within range
• The last post of a day is before the end hour
• If no date specified, starts tomorrow (a date of today uses only the slots still ahead)
• Times are in Kyiv timezone
"""
    
    keyboard = [[InlineKeyboardButton("❌ Cancel", callback_data="back_to_main")]]
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    await query.edit_message_text(message, reply_markup=reply_markup, parse_mode='HTML')

async def handle_bulk_edit_input(update: Update, user, text: str, session_data: dict, context=None):
    """Handle bulk edit time range, interval, and date input"""
    valid, start_hour, end_hour, interval_hours, start_date, message = parse_bulk_edit_input(text)
    
    if not valid:
        await update.message.reply_text(f"❌ {message}\n\nPlease try again:")
        return
    
    # Get user's default schedule window configuration
    default_start, default_end, default_interval = Database.get_scheduling_config(user.id)
    
    # Enforce default schedule window constraints
    if start_hour < default_start or end_hour > default_end:
        await update.message.reply_text(
            f"❌ <b>Schedule window violation!</b>\n\n"
            f"Your request: {start_hour}:00 - {end_hour}:00\n"
            f"Your default window: {default_start}:00 - {default_end}:00\n\n"
            f"<b>All schedules must respect your default window.</b>\n"
            f"Please enter times within your configured range, or use /schedule to change your defaults.\n\n"
            f"Try again:",
            parse_mode='HTML'
        )
        return
    
    # Get posts from session
    post_ids = session_data.get('posts', [])
    scope_name = session_data.get('scope', 'Posts')
    
    if not post_ids:
        await update.message.reply_text("❌ No posts found in session. Please start over.")
        Database.update_user_session(user.id, BotStates.IDLE)
        return
    
    # Get posts details
    posts = Database.get_scheduled_posts_for_channel(user.id)
    posts_to_update = [post for post in posts if post['id'] in post_ids]
    
    if not posts_to_update:
        await update.message.reply_text("❌ No valid posts found to update.")
        Database.update_user_session(user.id, BotStates.IDLE)
        return
    
    # Calculate new evenly distributed schedule
    interval_to_use = interval_hours if interval_hours > 0 else None
    # Slots that are already past (start date of today) are skipped
    new_schedule_times = calculate_evenly_distributed_schedule(start_hour, end_hour, len(posts_to_update), start_date,
                                                               interval_to_use, not_before=get_current_kyiv_time())
    
    # Prepare updates
    post_schedule_updates = []
    for i, post in enumerate(posts_to_update):
        if i < len(new_schedule_times):
            post_schedule_updates.append((post['id'], new_schedule_times[i]))
    
    # Execute bulk update
    updated_count = Database.bulk_update_post_schedules(post_schedule_updates)
    
    if updated_count > 0:
        # Move each post's job to its new time. The monitor only adds jobs for
        # posts that have none, so without this the old job would still fire
        # at the old time.
        scheduler = get_shared_scheduler(context)
        if scheduler:
            for post_id, new_time in post_schedule_updates:
                scheduler._schedule_single_post(post_id, new_time)
            logger.info(f"Bulk edit: updated and re-armed {len(post_schedule_updates)} posts")
        else:
            logger.error("Shared scheduler unavailable in handle_bulk_edit_input - old jobs stay until restart")
    
    # Generate preview of new schedule
    preview_text = "\n<b>📅 New Schedule Preview:</b>\n"
    for i, (post_id, new_time) in enumerate(post_schedule_updates[:5]):  # Show first 5
        time_str = new_time.strftime("%Y-%m-%d %H:%M")
        preview_text += f"• Post #{post_id}: {time_str}\n"
    
    if len(post_schedule_updates) > 5:
        preview_text += f"... and {len(post_schedule_updates) - 5} more posts\n"
    
    # Create success message with date and interval info
    date_info = "starting tomorrow" if start_date is None else f"starting {start_date.strftime('%Y-%m-%d')}"
    interval_info = "auto intervals" if interval_hours == 0 or interval_hours is None else f"every {interval_hours} hour(s)"
    
    success_message = f"""
✅ <b>Bulk Edit Complete!</b>

<b>📊 Scope:</b> {html.escape(scope_name)}
<b>⏰ Time Range:</b> {start_hour}:00 - {end_hour}:00 (Kyiv time)
<b>⏱️ Interval:</b> {interval_info}
<b>📅 Start Date:</b> {date_info.title()}
<b>📝 Posts Updated:</b> {updated_count} of {len(posts_to_update)}

{preview_text}

<b>🎯 Result:</b> Posts are now distributed with {interval_info} across your time window, {date_info}.
"""
    
    keyboard = [
        [InlineKeyboardButton("📅 View Calendar", callback_data="main_calendar")],
        [InlineKeyboardButton("📊 View Statistics", callback_data="main_stats")],
        [InlineKeyboardButton("🔙 Back to Menu", callback_data="back_to_main")]
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    await update.message.reply_text(success_message, reply_markup=reply_markup, parse_mode='HTML')
    
    # Reset user session
    Database.update_user_session(user.id, BotStates.IDLE)

SKIP_OVERDUE_HOURS = 24


def _old_overdue_posts(overdue_posts, hours=SKIP_OVERDUE_HOURS):
    """Non-recurring overdue posts whose time is more than `hours` ago."""
    cutoff = get_current_kyiv_time() - timedelta(hours=hours)
    return [post for post in overdue_posts
            if not post.get('is_recurring') and post['scheduled_time'] is not None
            and post['scheduled_time'] < cutoff]


def build_overdue_summary(user, overdue_posts):
    """Overdue screen (HTML text, keyboard) shared by /overdue and the menu button."""
    channels_with_overdue = {}
    for post in overdue_posts:
        channels_with_overdue.setdefault(post['channel_id'], []).append(post)

    channel_names = {channel['channel_id']: channel['channel_name']
                     for channel in Database.get_user_channels(user.id)}

    keyboard = []
    for channel_id, posts in channels_with_overdue.items():
        keyboard.append([
            InlineKeyboardButton(
                f"📺 {channel_names.get(channel_id, channel_id)} ({len(posts)} overdue)",
                callback_data=f"overdue_channel_{channel_id}"
            )
        ])

    old_posts = _old_overdue_posts(overdue_posts)
    skip_line = ""
    if old_posts:
        keyboard.append([InlineKeyboardButton(
            f"⏭ Skip posts older than {SKIP_OVERDUE_HOURS} h ({len(old_posts)})",
            callback_data=f"overdue_skip_older_{SKIP_OVERDUE_HOURS}")])
        skip_line = (f"• <b>Skip posts older than {SKIP_OVERDUE_HOURS} h</b> to put them back in the queue "
                     f"instead of sending them late\n")

    keyboard.extend([
        [InlineKeyboardButton("🔄 Reschedule All", callback_data="overdue_reschedule_all")],
        [InlineKeyboardButton("📬 Post All Now", callback_data="overdue_post_all")],
        [InlineKeyboardButton("🔙 Back to Menu", callback_data="back_to_main")]
    ])

    channel_summary = [
        f"• <b>{html.escape(channel_names.get(channel_id, channel_id))}:</b> {len(posts)} posts"
        for channel_id, posts in channels_with_overdue.items()
    ]

    message = f"""
⏰ <b>Overdue Posts Found</b>

<b>Total overdue posts:</b> {len(overdue_posts)}

<b>Breakdown by channel:</b>
{chr(10).join(channel_summary)}

<b>What would you like to do?</b>

• <b>Select a channel</b> to manage individual posts
• <b>Reschedule All</b> to move all posts to next available slots
• <b>Post All Now</b> to immediately post all overdue content
{skip_line}
Choose an option below:
"""
    return message, InlineKeyboardMarkup(keyboard)


def unschedule_old_overdue_posts(user_id, post_ids, hours=SKIP_OVERDUE_HOURS):
    """Put the listed posts back in the queue if they are still overdue by more than `hours`.

    Runs in a worker thread with its own connection. Recurring posts and posts
    moved, sent or deleted meanwhile are left alone. Returns the ids unscheduled.
    """
    if not post_ids:
        return []
    cutoff = (get_current_kyiv_time() - timedelta(hours=hours)).isoformat()
    conn = Database.get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute('BEGIN IMMEDIATE')
        done = []
        for post_id in post_ids:
            cursor.execute(
                "UPDATE posts SET scheduled_time = NULL "
                "WHERE id = ? AND user_id = ? AND status = 'pending' AND COALESCE(is_recurring, 0) = 0 "
                "AND scheduled_time IS NOT NULL "
                "AND CAST(strftime('%s', scheduled_time) AS INTEGER) < CAST(strftime('%s', ?) AS INTEGER)",
                (post_id, user_id, cutoff))
            if cursor.rowcount:
                done.append(post_id)
        conn.commit()
        return done
    finally:
        conn.close()


async def overdue_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /overdue command - show and manage overdue posts"""
    user = update.effective_user
    
    # Get overdue posts for the user
    overdue_posts = Database.get_overdue_posts(user.id)
    
    if not overdue_posts:
        keyboard = [
            [InlineKeyboardButton("🔙 Back to Menu", callback_data="back_to_main")]
        ]
        reply_markup = InlineKeyboardMarkup(keyboard)
        
        await update.message.reply_text(
            "✅ <b>No Overdue Posts</b>\n\n"
            "All your scheduled posts are on time! There are no posts that have missed their scheduled time.",
            reply_markup=reply_markup,
            parse_mode='HTML'
        )
        return
    
    message, reply_markup = build_overdue_summary(user, overdue_posts)
    await update.message.reply_text(message, reply_markup=reply_markup, parse_mode='HTML')

async def handle_overdue_callback(query, user, data, context=None):
    """Handle overdue post management callbacks"""
    action = data.replace("overdue_", "")
    
    if action.startswith("skip_older_"):
        await skip_old_overdue_posts(query, user, action, context)

    elif action == "reschedule_all":
        # Reschedule all overdue posts
        overdue_posts = Database.get_overdue_posts(user.id)
        if not overdue_posts:
            await query.edit_message_text("✅ No overdue posts found.")
            return
        
        post_ids = [post['id'] for post in overdue_posts]
        updated_count = Database.reschedule_overdue_posts_to_next_slots(user.id, post_ids)
        
        if updated_count > 0:
            keyboard = [
                [InlineKeyboardButton("📊 View Stats", callback_data="main_stats")],
                [InlineKeyboardButton("🔙 Back to Menu", callback_data="back_to_main")]
            ]
            reply_markup = InlineKeyboardMarkup(keyboard)
            
            await query.edit_message_text(
                f"✅ <b>Rescheduling Complete</b>\n\n"
                f"<b>Posts rescheduled:</b> {updated_count}\n"
                f"<b>Status:</b> All overdue posts moved to next available time slots\n"
                f"<b>Queue:</b> Existing scheduled posts automatically shifted forward\n\n"
                f"Your posting schedule has been updated to accommodate the overdue content.",
                reply_markup=reply_markup,
                parse_mode='HTML'
            )
        else:
            await query.edit_message_text("❌ Failed to reschedule posts. Please try again.")
    
    elif action == "post_all":
        # Post all overdue posts immediately
        overdue_posts = Database.get_overdue_posts(user.id)
        if not overdue_posts:
            await query.edit_message_text("✅ No overdue posts found.")
            return
        
        keyboard = [
            [
                InlineKeyboardButton("✅ Yes, Post All", callback_data="overdue_confirm_post_all"),
                InlineKeyboardButton("❌ Cancel", callback_data="overdue_main")
            ]
        ]
        reply_markup = InlineKeyboardMarkup(keyboard)
        
        await query.edit_message_text(
            f"⚠️ <b>Confirm Immediate Posting</b>\n\n"
            f"<b>Posts to be posted:</b> {len(overdue_posts)}\n"
            f"<b>Action:</b> All overdue posts will be posted immediately\n\n"
            f"This action cannot be undone. Are you sure?",
            reply_markup=reply_markup,
            parse_mode='HTML'
        )
    
    elif action == "confirm_post_all":
        # Actually post all overdue posts immediately using scheduler
        overdue_posts = Database.get_overdue_posts(user.id)
        posted_count = 0
        failed_count = 0
        
        # Actually post all overdue posts immediately using the shared scheduler
        scheduler = get_shared_scheduler(context)
        if not scheduler:
            logger.error("Shared scheduler unavailable for overdue posting")
            await query.edit_message_text("❌ Scheduler unavailable. Please try again.")
            return

        for post in overdue_posts:
            try:
                # Actually post the content to Telegram
                await scheduler._post_to_channel(post['id'])
                posted_count += 1
            except Exception as e:
                logger.error(f"Failed to post overdue post {post['id']}: {e}")
                failed_count += 1
        
        keyboard = [
            [InlineKeyboardButton("📊 View Stats", callback_data="main_stats")],
            [InlineKeyboardButton("🔙 Back to Menu", callback_data="back_to_main")]
        ]
        reply_markup = InlineKeyboardMarkup(keyboard)
        
        status_message = "✅ <b>Immediate Posting Complete</b>\n\n"
        if posted_count > 0:
            status_message += f"<b>Successfully processed:</b> {posted_count} posts\n"
        if failed_count > 0:
            status_message += f"<b>Failed to process:</b> {failed_count} posts\n"
        status_message += "\nAll overdue content has been processed."
        
        await query.edit_message_text(
            status_message,
            reply_markup=reply_markup,
            parse_mode='HTML'
        )
    
    elif action.startswith("post_channel_"):
        # Post all overdue posts for a specific channel immediately
        channel_id = action.replace("post_channel_", "")
        overdue_posts = Database.get_overdue_posts(user.id, channel_id)
        if not overdue_posts:
            await query.edit_message_text("✅ No overdue posts found for this channel.")
            return

        scheduler = get_shared_scheduler(context)
        if not scheduler:
            logger.error("Shared scheduler unavailable for channel overdue posting")
            await query.edit_message_text("❌ Scheduler unavailable. Please try again.")
            return
        posted_count = 0
        failed_count = 0
        for post in overdue_posts:
            try:
                await scheduler._post_to_channel(post['id'])
                posted_count += 1
            except Exception as e:
                logger.error(f"Failed to post overdue post {post['id']}: {e}")
                failed_count += 1

        keyboard = [
            [InlineKeyboardButton("🔄 Refresh Overdue", callback_data="overdue_refresh")],
            [InlineKeyboardButton("🔙 Back to Menu", callback_data="back_to_main")]
        ]
        reply_markup = InlineKeyboardMarkup(keyboard)
        status_message = "✅ <b>Channel Posting Complete</b>\n\n"
        if posted_count > 0:
            status_message += f"<b>Successfully processed:</b> {posted_count} posts\n"
        if failed_count > 0:
            status_message += f"<b>Failed:</b> {failed_count} posts\n"
        await query.edit_message_text(status_message, reply_markup=reply_markup, parse_mode='HTML')

    elif action.startswith("post_") and not action == "post_all":
        # Post a specific overdue post immediately
        try:
            post_id = int(action.replace("post_", ""))
        except ValueError:
            logger.error(f"Invalid overdue post action: {action}")
            await query.edit_message_text("❌ Invalid action. Please try again.")
            return
        
        try:
            # SECURITY: post_id comes from forgeable callback data - verify ownership first
            post = Database.get_post_by_id(post_id)
            if not post or post.get('user_id') != user.id:
                await query.edit_message_text("❌ Post not found or access denied.")
                return

            # Actually post the content to Telegram instead of just marking as posted
            scheduler = get_shared_scheduler(context)
            if not scheduler:
                logger.error("Shared scheduler unavailable for individual overdue posting")
                await query.edit_message_text("❌ Scheduler unavailable. Please try again.")
                return
            await scheduler._post_to_channel(post_id)
            
            keyboard = [
                [InlineKeyboardButton("🔄 Refresh Overdue", callback_data="overdue_refresh")],
                [InlineKeyboardButton("🔙 Back to Menu", callback_data="back_to_main")]
            ]
            reply_markup = InlineKeyboardMarkup(keyboard)
            
            await query.edit_message_text(
                f"✅ <b>Post Processed</b>\n\n"
                f"<b>Post ID:</b> {post_id}\n"
                f"<b>Status:</b> Marked as posted\n\n"
                f"The overdue post has been processed.",
                reply_markup=reply_markup,
                parse_mode='HTML'
            )
        except Exception as e:
            logger.error(f"Failed to process overdue post {post_id}: {e}")
            await query.edit_message_text(
                f"❌ <b>Failed to Process Post</b>\n\n"
                f"<b>Post ID:</b> {post_id}\n"
                f"<b>Error:</b> Could not process the post\n\n"
                f"Please try again.",
                parse_mode='HTML'
            )
    
    elif action.startswith("reschedule_channel_"):
        # Reschedule all overdue posts for a specific channel
        channel_id = action.replace("reschedule_channel_", "")
        overdue_posts = Database.get_overdue_posts(user.id, channel_id)
        if not overdue_posts:
            await query.edit_message_text("✅ No overdue posts found for this channel.")
            return
        post_ids = [post['id'] for post in overdue_posts]
        updated_count = Database.reschedule_overdue_posts_to_next_slots(user.id, post_ids, channel_id)
        keyboard = [
            [InlineKeyboardButton("🔄 Refresh Overdue", callback_data="overdue_refresh")],
            [InlineKeyboardButton("🔙 Back to Menu", callback_data="back_to_main")]
        ]
        reply_markup = InlineKeyboardMarkup(keyboard)
        if updated_count > 0:
            await query.edit_message_text(
                f"✅ <b>Rescheduling Complete</b>\n\n<b>Posts rescheduled:</b> {updated_count}",
                reply_markup=reply_markup, parse_mode='HTML'
            )
        else:
            await query.edit_message_text("❌ Failed to reschedule posts. Please try again.")

    elif action.startswith("reschedule_"):
        # Reschedule a specific overdue post
        try:
            post_id = int(action.replace("reschedule_", ""))
        except ValueError:
            logger.error(f"Invalid overdue reschedule action: {action}")
            await query.edit_message_text("❌ Invalid action. Please try again.")
            return
        
        updated_count = Database.reschedule_overdue_posts_to_next_slots(user.id, [post_id])
        
        if updated_count > 0:
            keyboard = [
                [InlineKeyboardButton("🔄 Refresh Overdue", callback_data="overdue_refresh")],
                [InlineKeyboardButton("🔙 Back to Menu", callback_data="back_to_main")]
            ]
            reply_markup = InlineKeyboardMarkup(keyboard)
            
            await query.edit_message_text(
                f"✅ <b>Post Rescheduled</b>\n\n"
                f"<b>Post ID:</b> {post_id}\n"
                f"<b>Status:</b> Moved to next available time slot\n\n"
                f"The post will be published at its new scheduled time.",
                reply_markup=reply_markup,
                parse_mode='HTML'
            )
        else:
            await query.edit_message_text(
                f"❌ <b>Failed to Reschedule</b>\n\n"
                f"<b>Post ID:</b> {post_id}\n"
                f"Could not reschedule the post. Please try again.",
                parse_mode='HTML'
            )
    
    elif action in ("main", "refresh"):
        # Show the actual current overdue posts (same view as the main menu button)
        await handle_main_overdue_callback(query, user)

    elif action.startswith("channel_"):
        # Show individual overdue posts for a specific channel
        channel_id = action.replace("channel_", "")
        await show_channel_overdue_posts(query, user, channel_id)

async def skip_old_overdue_posts(query, user, action, context=None):
    """Put the user's posts overdue for more than N hours back in the queue."""
    try:
        hours = int(action.replace("skip_older_", ""))
    except ValueError:
        await query.edit_message_text("❌ Invalid action. Please try again.")
        return

    overdue_posts = await asyncio.to_thread(Database.get_overdue_posts, user.id)
    candidates = [post['id'] for post in _old_overdue_posts(overdue_posts, hours)]
    skipped = await asyncio.to_thread(unschedule_old_overdue_posts, user.id, candidates, hours)

    scheduler = get_shared_scheduler(context)
    if scheduler:
        for post_id in skipped:
            try:
                await scheduler.cancel_post_job(post_id)
            except Exception as e:
                # The job sends nothing for a post that has no time any more
                logger.warning(f"Could not cancel job of skipped post {post_id}: {e}")

    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("🔄 Refresh Overdue", callback_data="overdue_refresh")],
        [InlineKeyboardButton("🔙 Back to Menu", callback_data="back_to_main")]
    ])
    if not skipped:
        await query.edit_message_text(
            f"✅ No posts are overdue by more than {hours} hours.", reply_markup=keyboard)
        return

    count = f"{len(skipped)} post" + ("s" if len(skipped) != 1 else "")
    await query.edit_message_text(
        f"⏭ <b>Skipped {count}</b>\n\n"
        f"Posts overdue by more than {hours} hours are back in the queue with their files. "
        f"Schedule them again whenever you like.",
        reply_markup=keyboard,
        parse_mode='HTML'
    )


async def handle_main_overdue_callback(query, user):
    """Handle main menu overdue callback"""
    # Check for overdue posts
    overdue_posts = Database.get_overdue_posts(user.id)
    
    if not overdue_posts:
        keyboard = [
            [InlineKeyboardButton("🔙 Back to Menu", callback_data="back_to_main")]
        ]
        reply_markup = InlineKeyboardMarkup(keyboard)
        
        await query.edit_message_text(
            "✅ <b>No Overdue Posts</b>\n\n"
            "All your scheduled posts are on time! There are no posts that have missed their scheduled time.",
            reply_markup=reply_markup,
            parse_mode='HTML'
        )
        return
    
    message, reply_markup = build_overdue_summary(user, overdue_posts)
    await query.edit_message_text(message, reply_markup=reply_markup, parse_mode='HTML')


# Reschedule handlers
async def handle_reschedule_callback(query, user):
    """Handle reschedule all posts callback"""
    from bot.database import Database
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    
    # Check if user has channels configured
    channels = Database.get_user_channels(user.id)
    
    if not channels:
        await query.edit_message_text(
            "❌ <b>No channels configured!</b>\n\n"
            "Please add a channel first using /channels command before rescheduling.",
            parse_mode='HTML'
        )
        return
    
    # Check for pending posts
    pending_posts = Database.get_pending_posts(user.id)
    
    if not pending_posts:
        keyboard = [
            [InlineKeyboardButton("🔙 Back to Menu", callback_data="back_to_main")]
        ]
        reply_markup = InlineKeyboardMarkup(keyboard)
        
        await query.edit_message_text(
            "📅 <b>No Pending Posts</b>\n\n"
            "You dont have any pending posts to reschedule.\n\n"
            "Upload some posts first, then come back to reschedule them!",
            reply_markup=reply_markup,
            parse_mode='HTML'
        )
        return
    
    start_hour, end_hour, interval_hours = Database.get_scheduling_config(user.id)

    # Show reschedule options
    keyboard = [
        [InlineKeyboardButton("🔁 All Posts", callback_data="reschedule_all")],
        [InlineKeyboardButton("⚙️ Custom Hours", callback_data="reschedule_custom")],
        [InlineKeyboardButton("🔙 Back to Menu", callback_data="back_to_main")]
    ]
    
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    message = f"""
🔁 <b>Reschedule All Posts</b>

<b>Current Status:</b>
• <b>Pending Posts:</b> {len(pending_posts)}
• <b>Channels:</b> {len(channels)}

<b>Reschedule Options:</b>

🔁 <b>All Posts</b> - Reschedule all pending posts starting from today using your schedule ({start_hour}:00 - {end_hour}:00, {_every(interval_hours).lower()})

⚙️ <b>Custom Hours</b> - Set custom start time, end time, and intervals for rescheduling

<b>Note:</b> This will reschedule ALL pending posts starting from today with the new schedule. Current scheduled times will be replaced; recurring posts keep their times.
"""
    
    await query.edit_message_text(message, reply_markup=reply_markup, parse_mode='HTML')



async def handle_reschedule_action_callback(query, user, data, context):
    """Handle reschedule action callbacks"""
    from bot.database import Database
    
    action = data.replace("reschedule_", "")
    
    if action == "all":
        # Reschedule all posts with default settings
        try:
            settings = await asyncio.to_thread(Database.get_scheduling_config, user.id)
            start_hour, end_hour, interval_hours = settings
            valid, problem = validate_schedule_params(start_hour, end_hour, interval_hours)
            if not valid:
                await query.edit_message_text(
                    f"❌ Your schedule settings can't be used: {html.escape(problem)}.\n\n"
                    f"Use Custom Hours instead.",
                    reply_markup=InlineKeyboardMarkup([
                        [InlineKeyboardButton("⚙️ Custom Hours", callback_data="reschedule_custom")],
                        [InlineKeyboardButton("🔙 Back to Menu", callback_data="back_to_main")]]),
                )
                return

            rescheduled_count = await reschedule_all_posts(context, user.id, settings)

            if rescheduled_count > 0:
                logger.info(f"Rescheduled {rescheduled_count} posts for user {user.id} with their settings")
                
                keyboard = [
                    [InlineKeyboardButton("📊 View Stats", callback_data="main_stats")],
                    [InlineKeyboardButton("🔙 Back to Menu", callback_data="back_to_main")]
                ]
                reply_markup = InlineKeyboardMarkup(keyboard)
                
                message = f"""
✅ <b>Rescheduling Complete!</b>

<b>Results:</b>
• <b>Posts Rescheduled:</b> {rescheduled_count}
• <b>New Schedule:</b> {start_hour}:00 - {end_hour}:00 (Kyiv time)
• <b>Interval:</b> {_every(interval_hours)}
• <b>Start Date:</b> Today or tomorrow

All your pending posts have been rescheduled with the new times starting from today!
"""
            else:
                keyboard = [
                    [InlineKeyboardButton("🔙 Back to Menu", callback_data="back_to_main")]
                ]
                reply_markup = InlineKeyboardMarkup(keyboard)
                
                message = """
❌ <b>No Posts to Reschedule</b>

No pending posts were found to reschedule.
"""
            
            await query.edit_message_text(message, reply_markup=reply_markup, parse_mode='HTML')
            
        except Exception as e:
            logger.error(f"Error during reschedule: {e}")
            keyboard = [
                [InlineKeyboardButton("🔙 Back to Menu", callback_data="back_to_main")]
            ]
            reply_markup = InlineKeyboardMarkup(keyboard)
            
            await query.edit_message_text(
                f"❌ <b>Error during rescheduling:</b>\n\n{html.escape(str(e))}",
                reply_markup=reply_markup,
                parse_mode='HTML'
            )
            
    elif action == "custom":
        # Set user state for custom reschedule input  
        Database.update_user_session(user.id, BotStates.AWAITING_RESCHEDULE_SETTINGS, {})
        
        keyboard = [
            [InlineKeyboardButton("🔙 Cancel", callback_data="main_reschedule")]
        ]
        reply_markup = InlineKeyboardMarkup(keyboard)
        
        message = """
⚙️ <b>Custom Reschedule Settings</b>

Please enter your custom schedule settings in this format:

<code>start_hour end_hour interval_hours</code>

<b>Examples:</b>
• <code>9 18 3</code> - 9 AM to 6 PM, every 3 hours
• <code>8 22 1</code> - 8 AM to 10 PM, every hour  
• <code>12 16 2</code> - 12 PM to 4 PM, every 2 hours

<b>Send your settings now:</b>
"""
        
        await query.edit_message_text(message, reply_markup=reply_markup, parse_mode='HTML')



async def handle_reschedule_settings_input(update, user, text, context):
    """Handle custom reschedule settings input"""
    from bot.database import Database
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    
    try:
        # Parse the input (start_hour end_hour interval_hours)
        parts = text.strip().split()
        
        if len(parts) != 3:
            await update.message.reply_text(
                "❌ <b>Invalid format!</b>\n\n"
                "Please use format: <code>start_hour end_hour interval_hours</code>\n\n"
                "<b>Example:</b> <code>9 18 3</code>",
                parse_mode='HTML'
            )
            return
        
        start_hour = int(parts[0])
        end_hour = int(parts[1])
        interval_hours = int(parts[2])
        
        # Validate input
        if not (0 <= start_hour <= 23):
            await update.message.reply_text("❌ Start hour must be between 0-23")
            return
            
        if not (0 <= end_hour <= 23):
            await update.message.reply_text("❌ End hour must be between 0-23")
            return
            
        if start_hour >= end_hour:
            await update.message.reply_text("❌ Start hour must be less than end hour")
            return
        
        # Calculate the time window
        time_window = end_hour - start_hour
        
        if not (1 <= interval_hours <= time_window):
            await update.message.reply_text(
                f"❌ Interval must be between 1-{time_window} hours for your time window ({start_hour}:00-{end_hour}:00)"
            )
            return
        
        # Clear user session
        Database.update_user_session(user.id, BotStates.IDLE, {})
        
        rescheduled_count = await reschedule_all_posts(
            context, user.id, (start_hour, end_hour, interval_hours))

        if rescheduled_count > 0:
            logger.info(f"Rescheduled {rescheduled_count} posts for user {user.id} with custom settings {start_hour}-{end_hour}/{interval_hours}h")
        
        keyboard = [
            [InlineKeyboardButton("📊 View Stats", callback_data="main_stats")],
            [InlineKeyboardButton("🔙 Back to Menu", callback_data="back_to_main")]
        ]
        reply_markup = InlineKeyboardMarkup(keyboard)
        
        if rescheduled_count > 0:
            message = f"""
✅ <b>Custom Rescheduling Complete!</b>

<b>Results:</b>
• <b>Posts Rescheduled:</b> {rescheduled_count}
• <b>New Schedule:</b> {start_hour}:00 - {end_hour}:00 (Kyiv time)
• <b>Interval:</b> Every {interval_hours} hour(s)
• <b>Start Date:</b> Today or tomorrow

All your pending posts have been rescheduled with your custom settings!
"""
        else:
            message = """
❌ <b>No Posts to Reschedule</b>

No pending posts were found to reschedule.
"""
        
        await update.message.reply_text(message, reply_markup=reply_markup, parse_mode='HTML')
        
    except ValueError:
        await update.message.reply_text(
            "❌ <b>Invalid numbers!</b>\n\n"
            "Please enter valid numbers for hours.\n\n"
            "<b>Example:</b> <code>9 18 3</code>",
            parse_mode='HTML'
        )
    except Exception as e:
        # Clear user session
        Database.update_user_session(user.id, BotStates.IDLE, {})
        
        keyboard = [
            [InlineKeyboardButton("🔙 Back to Menu", callback_data="back_to_main")]
        ]
        reply_markup = InlineKeyboardMarkup(keyboard)
        
        await update.message.reply_text(
            f"❌ <b>Error during rescheduling:</b>\n\n{html.escape(str(e))}",
            reply_markup=reply_markup,
            parse_mode='HTML'
        )


async def handle_mode3_schedule(query, user):
    """Handle Mode 3 scheduling - use same scheduling logic as Mode 2"""
    mode, session_data = Database.get_user_session(user.id)
    
    selected_channel_id = session_data.get('selected_channel_id')
    
    # Get pending posts for this channel (unscheduled only)
    pending_posts = Database.get_pending_posts(user.id, channel_id=selected_channel_id, unscheduled_only=True)
    
    if not pending_posts:
        await query.answer("No posts to schedule.")
        await query.edit_message_text(
            "❌ <b>No Posts to Schedule</b>\n\n"
            "All posts may have already been scheduled.",
            parse_mode='HTML'
        )
        return
    
    # Use same scheduling interface as other modes
    keyboard = [
        [InlineKeyboardButton("✅ Schedule All Posts", callback_data="schedule_current")],
        [InlineKeyboardButton("⏭️ Next Available Slot", callback_data="schedule_next_slot")],
        [InlineKeyboardButton("⚙️ Change Settings", callback_data="schedule_custom")],
        [InlineKeyboardButton("📅 Custom Date", callback_data="schedule_custom_date")],
        [InlineKeyboardButton("❌ Cancel", callback_data="schedule_cancel")]
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    await query.answer()
    await query.edit_message_text(
        f"📅 <b>Schedule {len(pending_posts)} Posts</b>\n\n"
        f"Choose scheduling option:\n\n"
        f"• <b>Schedule All:</b> Use default settings\n"
        f"• <b>Next Available Slot:</b> Start from next time slot\n"
        f"• <b>Change Settings:</b> Adjust interval and hours\n"
        f"• <b>Custom Date:</b> Pick a specific start date",
        reply_markup=reply_markup,
        parse_mode='HTML'
    )


# The handler modules call one another in cycles, so imports from sibling
# handler modules come last: when they run, everything above is defined.
from .channels import (
    handle_bulk_edit_mode_channel_selection, show_channel_overdue_posts,
    show_channel_selection_menu,
)
from .menu import build_main_menu
from .misc import (
    handle_individual_post_edit, handle_mode_all_selection, handle_mode_selection,
    show_mode_selection_menu,
)
