"""Auto-split from the former bot/handlers.py - see __init__.py."""

import asyncio
import html
import random
from datetime import datetime, timedelta

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from ..database import Database, parse_dt
from ..slots import (
    SlotRules, format_clock, format_interval, next_slots, parse_window_input, spread_slots, stepped_slots,
)
from ..utils import (
    format_daily_schedule, format_schedule_summary,
    generate_mini_calendar, get_calendar_navigation_dates, get_current_kyiv_time, get_kyiv_timezone,
    get_media_icon, parse_bulk_edit_input, parse_date_input,
    TOO_FAR_AHEAD_MESSAGE, is_too_far_ahead,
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

def _as_kyiv(when):
    return when if when is None or when.tzinfo else get_kyiv_timezone().localize(when)


def slot_rng(user_id, key, post_ids):
    """A seeded random source for a random spread: the preview of a schedule and the
    scheduling that follows give the same posts the same times."""
    return random.Random(f"slots:{user_id}:{key}:{','.join(str(i) for i in post_ids)}")


def channel_timelines(user_id, posts, extra_channels=()):
    """Group posts by the slot timeline they follow.

    Channels without a schedule of their own share the user's default timeline
    (key None), as every channel did before per-channel schedules; a channel with
    its own schedule (key: its id) gets its own slots. Returns
    ({key: (rules, [index into posts, ...])}, {channel_id: (rules, has_own)}),
    the second also covering extra_channels.
    """
    rules_by_channel = Database.get_channel_slot_rules(
        user_id, {post['channel_id'] for post in posts} | set(extra_channels))
    timelines = {}
    for index, post in enumerate(posts):
        rules, own = rules_by_channel[post['channel_id']]
        key = post['channel_id'] if own else None
        timelines.setdefault(key, (rules, []))[1].append(index)
    return timelines, rules_by_channel


def _latest_in(latest_by_channel, channel_ids):
    times = [_as_kyiv(latest_by_channel[c]) for c in set(channel_ids) if latest_by_channel.get(c) is not None]
    return max(times) if times else None


def next_free_slot(user_id, channel_id, after=None, ignore_post_id=None):
    """The channel's first slot after `after` (default now) that no other pending
    post of the channel already takes, or None. Used to suggest a start time."""
    rules = Database.get_slot_rules(user_id, channel_id)
    taken = {_as_kyiv(post['scheduled_time']).replace(second=0, microsecond=0)
             for post in Database.get_pending_posts(user_id, channel_id=channel_id)
             if post['scheduled_time'] is not None and post['id'] != ignore_post_id}
    after = after or get_current_kyiv_time()
    for slot in next_slots(rules, len(taken) + 1, after=after):
        if slot not in taken:
            return slot
    return None


def plan_queue_times(user_id, posts, next_slot=False):
    """New times for queued posts, one per post in the same order (None if no slot).

    next_slot=False ("Schedule all", batches): from tomorrow's window at the
    earliest, after the latest post already scheduled in the same channels, so
    separate runs continue the timeline instead of stacking on the same times.
    next_slot=True ("Next available slot"): the first free slots after now and
    after the latest scheduled post of the timeline.
    Each channel with its own posting schedule gets slots by its own rules.
    Returns (times, latest) - latest is the scheduled post the plan continues
    after, when it is in the future.
    """
    latest_by_channel = Database.get_latest_scheduled_times(user_id)
    timelines, rules_by_channel = channel_timelines(user_id, posts, latest_by_channel)
    now = get_current_kyiv_time()
    times = [None] * len(posts)
    latest_overall = None
    for key, (rules, indexes) in timelines.items():
        if not next_slot:
            channels = [posts[i]['channel_id'] for i in indexes]
        elif key is not None:
            channels = [key]
        else:
            channels = [c for c in latest_by_channel if not rules_by_channel[c][1]]
        latest = _latest_in(latest_by_channel, channels)
        if latest is not None and latest > now and (latest_overall is None or latest > latest_overall):
            latest_overall = latest
        rng = slot_rng(user_id, key, [posts[i]['id'] for i in indexes])
        if next_slot:
            slots = next_slots(rules, len(indexes), after=max(now, latest) if latest else now, rng=rng)
        else:
            tomorrow = now.replace(tzinfo=None, hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
            slots = next_slots(rules, len(indexes), earliest=tomorrow, after=latest, rng=rng)
        for index, when in zip(indexes, slots):
            times[index] = when
    return times, latest_overall


def describe_schedule_html(user_id, channel_ids, channels):
    """HTML lines describing the rules posts to these channels follow: the user's
    default, then each channel with its own posting schedule."""
    default = Database.get_slot_rules(user_id)
    lines = [f"• Window: {default.describe_window()} (Kyiv time)",
             f"• Interval: {_every(default.interval)}"]
    if default.jitter:
        lines.append(f"• Random spread: up to {default.jitter} min later")
    rules_by_channel = Database.get_channel_slot_rules(user_id, channel_ids)
    own = [(channel_id, rules) for channel_id, (rules, has_own) in rules_by_channel.items() if has_own]
    if own:
        lines.append("<b>Channels with their own schedule:</b>")
        for channel_id, rules in sorted(own, key=lambda item: _channel_label(channels, item[0])):
            line = f"• {_channel_label(channels, channel_id)}: {html.escape(rules.describe())}"
            if rules.blackouts:
                line += f"; no posts on {html.escape(rules.describe_blackouts())}"
            lines.append(line)
    return "\n".join(lines)


def save_default_rules(user_id, rules):
    """Store the user's default window and interval (whole hours keep the old columns)."""
    whole = rules.start % 60 == 0 and rules.end % 60 == 0 and rules.interval % 60 == 0
    if whole and rules.start < rules.end:
        Database.update_scheduling_config(user_id, rules.start // 60, rules.end // 60, rules.interval // 60)
    else:
        Database.set_default_slot_rules(user_id, rules.start, rules.end, rules.interval)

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

def plan_reschedule_all(user_id, window=None, channel_id=None, post_ids_first=()):
    """New times for the user's pending posts, recurring ones left out: [(post_id, time)].

    Runs in a worker thread with its own connection. Posts keep their current
    order (scheduled ones by time, then the queue by upload); each channel gets
    fresh slots from now by its own rules, so channels post side by side.
    window: (start, end, interval) in minutes to use instead of each channel's
    window and interval (weekdays, blackout dates and spread still apply).
    post_ids_first: posts (overdue ones, recurring allowed) that go to the front
    of their channel's queue; with them, only their channels are planned.
    """
    sql = ("SELECT id, channel_id, scheduled_time FROM posts "
           "WHERE user_id = ? AND status = 'pending' AND COALESCE(is_recurring, 0) = 0")
    params = [user_id]
    if channel_id:
        sql += " AND channel_id = ?"
        params.append(channel_id)
    first = list(dict.fromkeys(post_ids_first))
    conn = Database.get_connection()
    try:
        rows = conn.execute(sql + " ORDER BY created_at ASC, id ASC", params).fetchall()
        front = []
        for post_id in first:
            row = conn.execute("SELECT id, channel_id FROM posts WHERE id = ? AND user_id = ? AND status = 'pending'",
                               (post_id, user_id)).fetchone()
            if row:
                front.append(row)
    finally:
        conn.close()

    now = get_current_kyiv_time()

    def order(row):
        when = parse_dt(row[2]) if row[2] else None
        return (0, when.timestamp()) if when else (1, 0)

    by_channel = {}
    if first:
        # Overdue posts first, then the channel's upcoming posts (the queue moves back)
        for post_id, post_channel in front:
            by_channel.setdefault(post_channel, []).append(post_id)
        front_ids = {row[0] for row in front}
        for post_id, post_channel, stored in sorted(rows, key=order):
            when = parse_dt(stored) if stored else None
            if post_channel in by_channel and post_id not in front_ids and when is not None and when > now:
                by_channel[post_channel].append(post_id)
    else:
        for post_id, post_channel, _ in sorted(rows, key=order):  # sorted() keeps upload order on ties
            by_channel.setdefault(post_channel, []).append(post_id)
    if not by_channel:
        return []

    rules_by_channel = Database.get_channel_slot_rules(user_id, by_channel)
    plan = []
    for post_channel, ids in by_channel.items():
        rules = rules_by_channel[post_channel][0]
        if window is not None:
            rules = rules.with_window(*window)
            if rules.jitter >= rules.interval:
                rules = rules.with_(jitter=0)
        slots = next_slots(rules, len(ids), after=now, rng=slot_rng(user_id, post_channel, ids))
        plan.extend(zip(ids, slots))
    return sorted(plan, key=lambda item: item[1])


async def reschedule_all_posts(context, user_id, window=None, channel_id=None):
    """Move the user's pending non-recurring posts onto fresh slots from now.

    window is (start, end, interval) in minutes for every channel; None uses
    each channel's own rules (the user's default for most). Database work runs
    off the event loop. Returns the number of posts moved.
    """
    plan = await asyncio.to_thread(plan_reschedule_all, user_id, window, channel_id)
    if not plan:
        return 0
    post_ids = [post_id for post_id, _ in plan]
    times = [when for _, when in plan]
    return len(await store_and_arm_posts(context, post_ids, times))


async def reschedule_overdue_posts(context, user_id, post_ids):
    """Put overdue posts on the next free slots of their channels, the channel's
    upcoming posts moving back to make room. Returns how many overdue posts moved."""
    if not post_ids:
        return 0
    plan = await asyncio.to_thread(plan_reschedule_all, user_id, None, None, list(post_ids))
    if not plan:
        return 0
    stored = await store_and_arm_posts(context, [p for p, _ in plan], [t for _, t in plan])
    return len(set(stored) & set(post_ids))


def _every(interval_minutes):
    return "Every " + format_interval(interval_minutes, long=True)


def _posts_by_channel(posts):
    """{channel_id: [post, ...]} in the order the posts come."""
    grouped = {}
    for post in posts:
        grouped.setdefault(post['channel_id'], []).append(post)
    return grouped

def schedule_all_times(user_id, posts):
    """Slots for "Schedule all" and batch scheduling, one per post (see plan_queue_times)."""
    return plan_queue_times(user_id, posts)[0]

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

    # Group posts by their assigned channels
    posts_by_channel = {}
    for post in pending_posts:
        channel_id = post['channel_id']
        if channel_id not in posts_by_channel:
            posts_by_channel[channel_id] = []
        posts_by_channel[channel_id].append(post)
    
    queued_channels = list(posts_by_channel)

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
{describe_schedule_html(user.id, queued_channels, channels)}

{channel_info}
<b>Preview Schedule:</b>
{format_schedule_summary(sorted(t for t in schedule_all_times(user.id, pending_posts) if t))}{preview_text}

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
    
    # Calculate schedule times for all posts, continuing after whatever is
    # already scheduled in these channels (by each channel's rules)
    planned = [(post, when) for post, when in zip(pending_posts, schedule_all_times(user.id, pending_posts)) if when]
    post_ids = [post['id'] for post, _ in planned]
    schedule_times = [when for _, when in planned]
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
    schedule_times = sorted(t for post_id, t in zip(post_ids, schedule_times) if post_id in scheduled_ids)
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
    
    # Start at the first free slot strictly after the latest scheduled post
    # (and after now), inside the window - each channel by its own rules
    times, latest_scheduled_time = plan_queue_times(user.id, pending_posts, next_slot=True)
    planned = [(post, when) for post, when in zip(pending_posts, times) if when]
    post_ids = [post['id'] for post, _ in planned]
    schedule_times = [when for _, when in planned]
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
    schedule_times = sorted(t for post_id, t in zip(post_ids, schedule_times) if post_id in scheduled_ids)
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

def _hour_grid(hours, prefix, columns=6, label=None):
    """Build an inline-keyboard grid of hour buttons."""
    label = label or (lambda h: f"{h:02d}")
    rows = []
    for i in range(0, len(hours), columns):
        rows.append([InlineKeyboardButton(label(h), callback_data=f"{prefix}{h}")
                     for h in hours[i:i + columns]])
    return rows

async def prompt_custom_schedule(query, user):
    """Prompt user for custom schedule settings - tap-based picker.

    Typed "start end interval" input still works, and takes minutes too.
    """
    Database.update_user_session(user.id, BotStates.WAITING_SCHEDULE_INPUT)

    keyboard = _hour_grid(list(range(0, 24)), "cfg_s_")
    keyboard.append([InlineKeyboardButton("❌ Cancel", callback_data="cancel")])

    await query.edit_message_text(
        "⚙️ <b>Schedule Settings - Step 1 of 3</b>\n\n"
        "<b>Tap the hour of the first post of the day</b> (Kyiv time):\n\n"
        "<i>Or type all three at once, e.g. <code>10 20 2</code> = 10:00-20:00 every 2 hours, "
        "<code>9:30 21:15 1h30</code> = every 1 h 30 min, "
        "<code>22 2 1</code> = overnight until 02:00.</i>",
        reply_markup=InlineKeyboardMarkup(keyboard),
        parse_mode='HTML'
    )

SPREAD_CHOICES = (0, 5, 10, 15, 30)


def _spread_keyboard(prefix, back, current, extra=()):
    row = [InlineKeyboardButton(("✅ " if minutes == current else "") + (f"{minutes} min" if minutes else "Off"),
                                callback_data=f"{prefix}{minutes}") for minutes in SPREAD_CHOICES]
    return InlineKeyboardMarkup([row[:3], row[3:], *extra, [InlineKeyboardButton("🔙 Back", callback_data=back)]])


async def show_saved_schedule(query, user, rules, title="✅ <b>Schedule saved!</b>"):
    """The user's default schedule with a preview for the queue and a spread button."""
    pending_posts = Database.get_unscheduled_posts(user.id)
    preview = ""
    keyboard = [[InlineKeyboardButton(f"🎲 Random spread: {f'{rules.jitter} min' if rules.jitter else 'off'}",
                                      callback_data="cfg_spread")],
                [InlineKeyboardButton("🏠 Menu", callback_data="back_to_main")]]
    if pending_posts:
        schedule_times = sorted(t for t in schedule_all_times(user.id, pending_posts) if t)
        preview = f"\n<b>Preview for your {len(pending_posts)} queued posts:</b>\n{format_schedule_summary(schedule_times)}\n"
        keyboard.insert(0, [InlineKeyboardButton("✅ Schedule posts now", callback_data="schedule_current")])
    spread = f"<b>Random spread:</b> up to {rules.jitter} min later\n" if rules.jitter else ""
    await query.edit_message_text(
        f"{title}\n\n"
        f"<b>Window:</b> {rules.describe_window()} (Kyiv)\n"
        f"<b>Interval:</b> {rules.describe_interval()}\n"
        f"{spread}"
        f"{preview}",
        reply_markup=InlineKeyboardMarkup(keyboard),
        parse_mode='HTML'
    )


async def handle_schedule_config_callback(query, user, data):
    """Tap-based schedule config: cfg_s_{h} -> cfg_e_{h} -> cfg_i_{hours} / cfg_m_{minutes};
    cfg_spread -> cfg_j_{minutes} sets the random spread."""
    mode, session_data = Database.get_user_session(user.id)

    if data.startswith("cfg_s_"):
        start_hour = int(data.replace("cfg_s_", ""))
        if not 0 <= start_hour <= 23:
            await query.answer("Please pick an hour from the list", show_alert=True)
            return
        session_data['cfg_start'] = start_hour
        Database.update_user_session(user.id, BotStates.WAITING_SCHEDULE_INPUT, session_data)

        # Same-day hours first, then next-morning hours (marked +1) for overnight windows
        hours = list(range(start_hour + 1, 25)) + list(range(1, start_hour))
        keyboard = _hour_grid(hours, "cfg_e_",
                              label=lambda h: f"{h:02d}" if h > start_hour else f"{h:02d} +1")
        keyboard.append([InlineKeyboardButton("🔙 Back", callback_data="schedule_custom"),
                         InlineKeyboardButton("❌ Cancel", callback_data="cancel")])
        await query.edit_message_text(
            f"⚙️ <b>Schedule Settings - Step 2 of 3</b>\n\n"
            f"Daily window starts at <b>{start_hour:02d}:00</b>.\n"
            f"<b>Tap the hour it should end:</b>\n"
            f"<i>+1 = the next morning (an overnight window).</i>",
            reply_markup=InlineKeyboardMarkup(keyboard),
            parse_mode='HTML'
        )

    elif data.startswith("cfg_e_"):
        end_hour = int(data.replace("cfg_e_", ""))
        start_hour = session_data.get('cfg_start')
        if start_hour is None or end_hour == start_hour or not 0 <= end_hour <= 24:
            await query.answer("Please pick the start hour first", show_alert=True)
            return
        session_data['cfg_end'] = end_hour
        Database.update_user_session(user.id, BotStates.WAITING_SCHEDULE_INPUT, session_data)

        window = SlotRules.from_hours(start_hour, end_hour, 1)
        intervals = [i for i in (1, 2, 3, 4, 6, 8, 12) if i * 60 <= window.length]
        keyboard = [[InlineKeyboardButton(f"every {i}h", callback_data=f"cfg_i_{i}")
                     for i in intervals[j:j + 4]] for j in range(0, len(intervals), 4)]
        keyboard.insert(0, [InlineKeyboardButton(f"every {m}m" if m < 60 else "every 1h30", callback_data=f"cfg_m_{m}")
                            for m in (15, 30, 90) if m <= window.length])
        keyboard.append([InlineKeyboardButton("🔙 Back", callback_data=f"cfg_s_{start_hour}"),
                         InlineKeyboardButton("❌ Cancel", callback_data="cancel")])
        await query.edit_message_text(
            f"⚙️ <b>Schedule Settings - Step 3 of 3</b>\n\n"
            f"Daily window: <b>{window.describe_window()}</b>.\n"
            f"<b>Tap the posting interval:</b>",
            reply_markup=InlineKeyboardMarkup(keyboard),
            parse_mode='HTML'
        )

    elif data.startswith("cfg_i_") or data.startswith("cfg_m_"):
        amount = int(data[len("cfg_i_"):])
        interval = amount * 60 if data.startswith("cfg_i_") else amount
        start_hour = session_data.get('cfg_start')
        end_hour = session_data.get('cfg_end')
        if start_hour is None or end_hour is None:
            await query.answer("Please pick the hours first", show_alert=True)
            return
        rules = Database.get_slot_rules(user.id).with_window(start_hour * 60, end_hour * 60, interval)
        if rules.jitter >= rules.interval:
            rules = rules.with_(jitter=0)
            Database.set_default_jitter(user.id, 0)
        problem = rules.problem()
        if problem:
            await query.answer(problem, show_alert=True)
            return

        save_default_rules(user.id, rules)
        session_data.pop('cfg_start', None)
        session_data.pop('cfg_end', None)
        Database.update_user_session(user.id, BotStates.IDLE, session_data)
        await show_saved_schedule(query, user, rules)

    elif data == "cfg_spread":
        rules = Database.get_slot_rules(user.id)
        await query.edit_message_text(
            "🎲 <b>Random spread</b>\n\n"
            "Move each post a random number of minutes later than its slot, so posts "
            "don't always go out on the dot. A post never leaves its window or passes the next slot.\n\n"
            f"<b>Your slots:</b> {rules.describe_window()}, {rules.describe_interval()}\n"
            "<b>Pick the most a post may move:</b>",
            reply_markup=_spread_keyboard("cfg_j_", "cfg_saved", rules.jitter),
            parse_mode='HTML'
        )

    elif data.startswith("cfg_j_"):
        jitter = int(data.replace("cfg_j_", ""))
        rules = Database.get_slot_rules(user.id)
        problem = rules.with_(jitter=jitter).problem()
        if jitter not in SPREAD_CHOICES or problem:
            await query.answer(problem or "Please pick a value from the list", show_alert=True)
            return
        Database.set_default_jitter(user.id, jitter)
        await show_saved_schedule(query, user, rules.with_(jitter=jitter), title="✅ <b>Random spread saved!</b>")

    elif data == "cfg_saved":
        await show_saved_schedule(query, user, Database.get_slot_rules(user.id), title="⚙️ <b>Your schedule</b>")

async def prompt_custom_date_schedule(query, user):
    """Prompt user for custom date settings"""
    Database.update_user_session(user.id, BotStates.WAITING_DATE_INPUT)
    pending = Database.get_unscheduled_posts(user.id)
    channels = Database.get_user_channels(user.id)
    rules_text = describe_schedule_html(user.id, {post['channel_id'] for post in pending}, channels)
    
    await query.edit_message_text(
        "📅 <b>Custom Date Scheduling</b>\n\n"
        "Please send your start date and time settings in this format:\n"
        "<code>YYYY-MM-DD HH:MM interval</code>\n\n"
        "<b>Examples:</b>\n"
        "• <code>2025-07-25 10:00 2</code> - Start July 25th at 10am, every 2 hours\n"
        "• <code>2025-07-30 14:30 3</code> - Start July 30th at 2:30pm, every 3 hours\n"
        "• <code>2025-08-01 09:00 90m</code> - Start August 1st at 9am, every 90 minutes\n\n"
        f"<b>Posting rules:</b>\n{rules_text}\n\n"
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
    valid, start_datetime, interval, message = parse_date_input(text)
    
    if not valid:
        await update.message.reply_text(f"❌ {message}\n\nPlease try again:")
        return
    
    # Get pending posts
    pending_posts = Database.get_unscheduled_posts(user.id)
    
    if not pending_posts:
        await update.message.reply_text("❌ No posts to schedule.")
        Database.update_user_session(user.id, BotStates.IDLE)
        return

    # The start must respect the posting window of every channel it schedules for
    timelines, _rules = channel_timelines(user.id, pending_posts)
    channels = Database.get_user_channels(user.id)
    for key, (rules, _indexes) in timelines.items():
        if not rules.time_in_window(start_datetime):
            whose = (f"{_channel_label(channels, key)}'s window" if key is not None
                     else "Your default window")
            await update.message.reply_text(
                f"❌ <b>Schedule window violation!</b>\n\n"
                f"Your custom time: {start_datetime.strftime('%H:%M')}\n"
                f"{whose}: {rules.describe_window()}\n\n"
                f"<b>Custom schedules must respect your posting window.</b>\n"
                f"Please use a time within that range, or use /schedule to change your defaults.\n\n"
                f"Try again:",
                parse_mode='HTML'
            )
            return

    # Posts are interval apart from the custom start; a time outside the window
    # (or on a day the channel skips) moves to the next window opening
    schedule_times = [None] * len(pending_posts)
    try:
        for rules, indexes in timelines.values():
            for index, when in zip(indexes, stepped_slots(rules, start_datetime, interval, len(indexes))):
                schedule_times[index] = when
    except OverflowError:
        schedule_times = []
    planned = [(post, when) for post, when in zip(pending_posts, schedule_times) if when]
    last = max((when for _, when in planned), default=None)
    if not planned or is_too_far_ahead(last):
        last_text = ""
        if last:
            last_text = (f" The last of your {len(pending_posts)} posts would go out on "
                         f"{last.strftime('%Y-%m-%d')}.")
        await update.message.reply_text(
            f"❌ {TOO_FAR_AHEAD_MESSAGE}{last_text}\n\n"
            f"Use a shorter interval or an earlier date. Please try again:"
        )
        return
    
    # Execute the scheduling with custom dates
    await execute_custom_date_scheduling(update, user, [post for post, _ in planned],
                                         [when for _, when in planned], context)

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
    """Handle custom schedule input: "start end interval" (minutes and overnight windows allowed)."""
    valid, rules, message = parse_window_input(text, base=Database.get_slot_rules(user.id))
    
    if not valid:
        await update.message.reply_text(f"❌ {message}\n\nPlease try again:")
        return
    
    # Update scheduling config
    save_default_rules(user.id, rules)
    if rules.jitter != Database.get_slot_rules(user.id).jitter:
        Database.set_default_jitter(user.id, rules.jitter)
    
    # Settings are saved - stop treating the next message as schedule input
    Database.update_user_session(user.id, BotStates.IDLE)

    # Only queued (not yet scheduled) posts are scheduled by the confirm button
    pending_posts = Database.get_unscheduled_posts(user.id)
    
    if not pending_posts:
        await update.message.reply_text("❌ No posts to schedule.")
        return
    
    # Calculate and show preview - the same slots "Confirm" will use
    schedule_times = sorted(t for t in schedule_all_times(user.id, pending_posts) if t)
    
    # Posts already carry their channel, so confirming schedules them directly
    keyboard = [
        [InlineKeyboardButton("✅ Confirm Schedule", callback_data="schedule_current")],
        [InlineKeyboardButton("❌ Cancel", callback_data="schedule_cancel")]
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    await update.message.reply_text(
        f"✅ <b>Schedule Updated!</b>\n\n"
        f"<b>New Settings:</b>\n"
        f"• Window: {rules.describe_window()} (Kyiv time)\n"
        f"• Interval: {_every(rules.interval)}\n\n"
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
    
    # Current posting rules as the default
    rules = _bulk_edit_base_rules(user.id, posts)
    
    message = f"""
⏰ <b>Bulk Edit:</b> {html.escape(scope_name)}

<b>📊 Posts to redistribute:</b> {len(posts)}

<b>Enter your schedule parameters:</b>
<code>start end [interval] [YYYY-MM-DD]</code>

<b>Examples:</b>
• <code>10 20</code> - 10 AM to 8 PM, auto intervals (starting tomorrow)
• <code>10 20 2</code> - 10 AM to 8 PM, every 2 hours (starting tomorrow)
• <code>10 20 2025-07-25</code> - 10 AM to 8 PM, auto intervals, July 25th
• <code>10 20 2 2025-07-25</code> - 10 AM to 8 PM, every 2 hours, July 25th
• <code>9:30 18:15 45m</code> - 9:30 to 18:15, every 45 minutes (starting tomorrow)

<b>Current default:</b> <code>{format_clock(rules.start)} {format_clock(rules.end)} {format_interval(rules.interval)}</code>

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

def _bulk_edit_base_rules(user_id, posts):
    """The rules bulk-edited posts follow: their channel's when they share one, else the default."""
    channels = {post.get('channel_id') for post in posts}
    if len(channels) == 1:
        return Database.get_slot_rules(user_id, channels.pop())
    return Database.get_slot_rules(user_id)


async def handle_bulk_edit_input(update: Update, user, text: str, session_data: dict, context=None):
    """Handle bulk edit time range, interval, and date input"""
    valid, start, end, interval, start_date, message = parse_bulk_edit_input(text)
    
    if not valid:
        await update.message.reply_text(f"❌ {message}\n\nPlease try again:")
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

    # The typed window must lie inside the posting window these posts follow
    base = _bulk_edit_base_rules(user.id, posts_to_update)
    if not base.covers_window(start, end):
        await update.message.reply_text(
            f"❌ <b>Schedule window violation!</b>\n\n"
            f"Your request: {format_clock(start)} - {format_clock(end)}\n"
            f"Your posting window: {base.describe_window()}\n\n"
            f"<b>All schedules must respect your posting window.</b>\n"
            f"Please enter times within your configured range, or use /schedule to change your defaults.\n\n"
            f"Try again:",
            parse_mode='HTML'
        )
        return
    
    # Calculate the new schedule; slots that are already past (start date of today) are skipped.
    # Weekdays and blackout dates of the channel still apply.
    typed = base.with_window(start, end, interval or 60).with_(jitter=0)
    now = get_current_kyiv_time()
    first_day = start_date or (now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1))
    if interval:
        midnight = first_day.replace(tzinfo=None, hour=0, minute=0, second=0, microsecond=0)
        # From the window that opens on the start date (not the small hours before it)
        new_schedule_times = next_slots(typed, len(posts_to_update),
                                        earliest=midnight + timedelta(minutes=typed.start), after=now)
    else:
        new_schedule_times = spread_slots(typed, len(posts_to_update), first_day=first_day, after=now)
    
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
    interval_info = "auto intervals" if not interval else typed.describe_interval()
    
    success_message = f"""
✅ <b>Bulk Edit Complete!</b>

<b>📊 Scope:</b> {html.escape(scope_name)}
<b>⏰ Time Range:</b> {typed.describe_window()} (Kyiv time)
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
        updated_count = await reschedule_overdue_posts(context, user.id, post_ids)
        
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
        updated_count = await reschedule_overdue_posts(context, user.id, post_ids)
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
        
        overdue_ids = {post['id'] for post in Database.get_overdue_posts(user.id)}
        updated_count = (await reschedule_overdue_posts(context, user.id, [post_id])
                         if post_id in overdue_ids else 0)
        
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
    
    rules = Database.get_slot_rules(user.id)
    own_rules = any(own for _rules, own in Database.get_channel_slot_rules(
        user.id, [ch['channel_id'] for ch in channels]).values())
    own_note = " Channels with their own posting schedule follow it." if own_rules else ""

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

🔁 <b>All Posts</b> - Reschedule all pending posts starting from today using your schedule ({rules.describe_window()}, {rules.describe_interval()}).{own_note}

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
            rules = await asyncio.to_thread(Database.get_slot_rules, user.id)
            problem = rules.problem()
            if problem:
                await query.edit_message_text(
                    f"❌ Your schedule settings can't be used: {html.escape(problem)}.\n\n"
                    f"Use Custom Hours instead.",
                    reply_markup=InlineKeyboardMarkup([
                        [InlineKeyboardButton("⚙️ Custom Hours", callback_data="reschedule_custom")],
                        [InlineKeyboardButton("🔙 Back to Menu", callback_data="back_to_main")]]),
                )
                return

            rescheduled_count = await reschedule_all_posts(context, user.id)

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
• <b>New Schedule:</b> {rules.describe_window()} (Kyiv time)
• <b>Interval:</b> {_every(rules.interval)}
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

<code>start end interval</code>

<b>Examples:</b>
• <code>9 18 3</code> - 9 AM to 6 PM, every 3 hours
• <code>9:30 21:15 90m</code> - every 90 minutes
• <code>22 2 1</code> - overnight until 02:00, every hour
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
        # Parse the input: start end interval (minutes and overnight windows allowed)
        valid, rules, problem = parse_window_input(text)
        if not valid:
            await update.message.reply_text(
                f"❌ <b>Can't use that:</b> {html.escape(problem)}\n\n"
                "Please use format: <code>start end interval</code>\n\n"
                "<b>Example:</b> <code>9 18 3</code>",
                parse_mode='HTML'
            )
            return
        
        # Clear user session
        Database.update_user_session(user.id, BotStates.IDLE, {})
        
        rescheduled_count = await reschedule_all_posts(
            context, user.id, (rules.start, rules.end, rules.interval))

        if rescheduled_count > 0:
            logger.info(f"Rescheduled {rescheduled_count} posts for user {user.id} with custom settings {rules.describe()}")
        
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
• <b>New Schedule:</b> {rules.describe_window()} (Kyiv time)
• <b>Interval:</b> {_every(rules.interval)}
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
