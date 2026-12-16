"""Auto-split from the former bot/handlers.py - see __init__.py."""

import html
import os
import re
from datetime import datetime, timedelta

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, MessageEntity, Update

from ..database import Database, serialize_dt
from ..utils import (
    TOO_FAR_AHEAD_MESSAGE, explain_bad_date, get_current_kyiv_time, get_kyiv_timezone, is_too_far_ahead,
)
from ..states import BotStates, RecurringSetup
from .common import caption_length_error, logger


async def recurring_mode_handler(query, user):
    """Handle the recurring posts mode"""
    # Check if user has channels configured
    channels = Database.get_user_channels(user.id)
    
    if not channels:
        await query.edit_message_text(
            "❌ <b>No channels configured!</b>\n\n"
            "Please add a channel first using /channels command before using Recurring Mode.",
            parse_mode='HTML'
        )
        return
    
    # Always ask user to select a channel
    await prompt_channel_selection_for_recurring_mode(query, user.id, channels)

async def prompt_channel_selection_for_recurring_mode(query, user_id, channels):
    """Prompt user to select channel for recurring mode"""
    keyboard = []
    
    for channel in channels:
        # Channels are dictionaries with channel_id and channel_name
        channel_id, channel_name = channel['channel_id'], channel['channel_name']
        display_text = f"📺 {channel_name}"
        if len(display_text) > 30:
            display_text = f"📺 {channel_name[:27]}..."
        callback_data = f"recurring_channel_{channel_id}"
        keyboard.append([InlineKeyboardButton(display_text, callback_data=callback_data)])
    
    keyboard.append([InlineKeyboardButton("🔙 Back to Menu", callback_data="back_to_main")])
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    message = """
🔄 <b>Recurring Posts Mode</b>

This mode is perfect for creating posts that repeat automatically!

<b>How it works:</b>
1. Select a target channel
2. Upload ONE photo/media file
3. Add a custom description  
4. Set up recurring schedule (daily, weekly, etc.)
5. The post will repeat automatically

<b>Select your target channel:</b>
"""
    
    await query.edit_message_text(message, reply_markup=reply_markup, parse_mode='HTML')

async def handle_recurring_channel_selection(query, user, channel_id):
    """Handle channel selection for recurring mode"""
    # SECURITY CHECK: Verify user owns the channel before proceeding
    if not Database.user_has_channel(user.id, channel_id):
        logger.error(f"Security violation: User {user.id} attempted to access channel {channel_id} for recurring mode")
        await query.edit_message_text(
            "❌ <b>Security Error</b>\n\nYou don't have access to this channel.",
            parse_mode='HTML'
        )
        return
    
    # Set the user state to recurring mode. Existing queued posts are left alone:
    # Guided captioning shares mode 3, and entering a mode must never delete anything.
    Database.update_user_session(user.id, BotStates.RECURRING_MODE, {'channel_id': channel_id})
    
    keyboard = [
        [InlineKeyboardButton("🔙 Back to Menu", callback_data="back_to_main")]
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    message = """
🔄 <b>Recurring Mode - Ready!</b>

Perfect! Now upload ONE photo or media file.

<b>Instructions:</b>
1. Send your photo/media file now
2. Add a description when prompted
3. Set up your recurring schedule
4. Your post will repeat automatically

<b>Send your media file now!</b> 📷
"""
    
    await query.edit_message_text(message, reply_markup=reply_markup, parse_mode='HTML')

async def handle_recurring_media(update: Update, user, file_path: str, media_type: str, session_data: dict):
    """Handle media upload in Recurring Mode"""
    
    # Get the selected channel from session data
    selected_channel_id = session_data.get('channel_id')
    
    if not selected_channel_id:
        await update.message.reply_text("❌ No channel selected. Please start again.")
        return
    
    # Store media path and type, ask for description
    session_data['current_media_path'] = file_path
    session_data['current_media_type'] = media_type
    session_data['channel_id'] = selected_channel_id
    Database.update_user_session(user.id, BotStates.RECURRING_DESCRIPTION, session_data)
    
    # Format media type for display
    media_icon = {'photo': '📸', 'video': '🎥', 'audio': '🎵', 'animation': '🎬', 'document': '📄'}.get(media_type, '📁')
    
    await update.message.reply_text(
        f"📝 {media_icon} {media_type.title()} received for recurring posts!\n\n"
        f"Please send a description for this {media_type} (or send 'skip' for no description):"
    )

async def handle_recurring_description(update: Update, user, description: str, session_data: dict):
    """Handle description input in Recurring Mode"""
    
    file_path = session_data.get('current_media_path')
    media_type = session_data.get('current_media_type', 'photo')
    selected_channel_id = session_data.get('channel_id')
    
    if not file_path or not selected_channel_id:
        await update.message.reply_text("❌ No media or channel found. Please start again.")
        return
    
    # Process description
    final_description = None if description.lower() == 'skip' else description
    too_long = caption_length_error(final_description)
    if too_long:
        await update.message.reply_text(too_long, parse_mode='HTML')
        return
    
    # Add the post to database with recurring information
    post_id = Database.add_post(
        user.id, 
        file_path, 
        description=final_description, 
        media_type=media_type, 
        mode=3,  # mode 3 for recurring
        channel_id=selected_channel_id
    )
    
    # Format media type for display
    media_icon = {'photo': '📸', 'video': '🎥', 'audio': '🎵', 'animation': '🎬', 'document': '📄'}.get(media_type, '📁')
    
    # Create scheduling options for recurring posts
    keyboard = [
        [InlineKeyboardButton("📅 Daily", callback_data=f"recurring_schedule_daily_{post_id}")],
        [InlineKeyboardButton("📅 Every 3 Days", callback_data=f"recurring_schedule_3days_{post_id}")],
        [InlineKeyboardButton("📅 Weekly", callback_data=f"recurring_schedule_weekly_{post_id}")],
        [InlineKeyboardButton("📅 Custom Interval", callback_data=f"recurring_schedule_custom_{post_id}")],
        [InlineKeyboardButton("🔙 Back to Menu", callback_data="back_to_main")]
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    # Advance the state before replying: if the reply fails, the next text
    # must not be taken as a description again (that would add a second post)
    session_data['recurring_post_id'] = post_id
    Database.update_user_session(user.id, BotStates.RECURRING_SCHEDULE, session_data)
    
    desc_text = f"<b>Description:</b> {html.escape(final_description)}" if final_description else "<b>No description</b>"
    
    await update.message.reply_text(
        f"✅ {media_icon} <b>Recurring Post Ready!</b>\n\n"
        f"{desc_text}\n\n"
        f"<b>Choose your recurring schedule:</b>",
        reply_markup=reply_markup,
        parse_mode='HTML'
    )

async def prompt_recurring_schedule(query, user):
    """Prompt user for recurring schedule setup"""
    pending_posts = Database.get_unscheduled_posts(user.id)
    
    keyboard = [
        [
            InlineKeyboardButton("📆 Daily (24h)", callback_data="recurring_daily"),
            InlineKeyboardButton("📅 Every 2 Days", callback_data="recurring_2days")
        ],
        [
            InlineKeyboardButton("📆 Weekly (168h)", callback_data="recurring_weekly"),
            InlineKeyboardButton("🕰️ Custom Hours", callback_data="recurring_custom")
        ],
        [InlineKeyboardButton("❌ Cancel", callback_data="schedule_cancel")]
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    message = f"""
🔄 <b>Setup Recurring Schedule</b>

<b>Queued posts:</b> {len(pending_posts)}

<b>Quick Options:</b>
• <b>Daily:</b> Post once every 24 hours
• <b>Every 2 Days:</b> Post every 48 hours  
• <b>Weekly:</b> Post once every 7 days
• <b>Custom:</b> Set your own interval (1-168 hours)

<b>Next:</b> Choose end condition (count or date), then the channel

Select posting frequency:
"""
    
    await query.edit_message_text(message, reply_markup=reply_markup, parse_mode='HTML')

async def handle_recurring_callback(query, user, data, context=None):
    """Handle recurring schedule callbacks"""
    # Strip only the prefix: a channel username inside the data may contain "recurring_"
    action = data[len("recurring_"):] if data.startswith("recurring_") else data
    
    # Handle start time selection for recurring posts
    if action == "start_now":
        await handle_recurring_start_choice(query, user, "now", context)
        return
    elif action == "start_custom":
        await handle_recurring_start_choice(query, user, "custom", context)
        return
    elif action in ("start_in1h", "start_today18", "start_tomorrow10", "start_slot"):
        await handle_recurring_start_choice(query, user, action.replace("start_", ""), context)
        return
    
    # Handle recurring post schedule options (new format with post_id)
    if action.startswith("schedule_"):
        # Extract schedule type and post_id from callback data like "schedule_daily_123"
        parts = action.split("_", 2)  # Split into ["schedule", "daily", "123"]
        if len(parts) >= 3:
            schedule_type = parts[1]  # "daily", "3days", "weekly", "custom"
            post_id = int(parts[2])   # The post ID
            
            if schedule_type == "daily":
                interval_hours = 24
            elif schedule_type == "3days":
                interval_hours = 72
            elif schedule_type == "weekly":
                interval_hours = 168
            elif schedule_type == "custom":
                # Handle custom interval for specific recurring post
                Database.update_user_session(user.id, BotStates.WAITING_RECURRING_HOURS, {
                    "action": "schedule_custom", 
                    "post_id": post_id
                })
                await query.edit_message_text(
                    "🕰️ <b>Custom Interval for Recurring Post</b>\n\n"
                    "Enter the number of hours between posts (1-168):\n\n"
                    "<b>Examples:</b>\n"
                    "• <code>6</code> - Every 6 hours\n"
                    "• <code>12</code> - Twice daily\n"
                    "• <code>72</code> - Every 3 days\n\n"
                    "<b>Send the number of hours:</b>",
                    parse_mode='HTML'
                )
                return
            else:
                await query.answer("❌ Invalid schedule type!", show_alert=True)
                return
            
            # Show end condition options for this specific post
            keyboard = [
                [
                    InlineKeyboardButton("🔢 End after X posts", callback_data=f"recurring_count_{interval_hours}_{post_id}"),
                    InlineKeyboardButton("📅 End on date", callback_data=f"recurring_date_{interval_hours}_{post_id}")
                ],
                [
                    InlineKeyboardButton("∞ Never end", callback_data=f"recurring_never_{interval_hours}_{post_id}")
                ],
                [InlineKeyboardButton("🔙 Back", callback_data="back_to_main")]
            ]
            reply_markup = InlineKeyboardMarkup(keyboard)
            
            interval_text = f"{interval_hours} hours"
            if interval_hours == 24:
                interval_text = "24 hours (daily)"
            elif interval_hours == 72:
                interval_text = "72 hours (every 3 days)"
            elif interval_hours == 168:
                interval_text = "168 hours (weekly)"
            
            await query.edit_message_text(
                f"🔄 <b>Recurring Schedule Setup</b>\n\n"
                f"<b>Interval:</b> Every {interval_text}\n"
                f"<b>Post ID:</b> {post_id}\n\n"
                f"<b>How should it end?</b>",
                reply_markup=reply_markup,
                parse_mode='HTML'
            )
            return
    
    # Handle new format end conditions with post_id
    elif action.startswith("count_"):
        # Parse "count_{interval_hours}" or "count_{interval_hours}_{post_id}"
        parts = action.split("_")
        if len(parts) >= 2:
            interval_hours = int(parts[1])
            
            if len(parts) >= 3:
                # Has post_id
                post_id = int(parts[2])
                Database.update_user_session(user.id, BotStates.WAITING_RECURRING_COUNT, {
                    "interval_hours": interval_hours, 
                    "post_id": post_id,
                    "mode": RecurringSetup.INDIVIDUAL_WITH_ID
                })
                await query.edit_message_text(
                    f"🔢 <b>Set Post Count Limit</b>\n\n"
                    f"<b>Interval:</b> Every {interval_hours} hours\n"
                    f"<b>Post ID:</b> {post_id}\n\n"
                    f"How many times should this post be repeated?\n\n"
                    f"<b>Examples:</b>\n"
                    f"• <code>5</code> - Post will be shared 5 times\n"
                    f"• <code>10</code> - Post will be shared 10 times\n"
                    f"• <code>30</code> - Post will be shared 30 times\n\n"
                    f"<b>Send the number of repetitions:</b>",
                    parse_mode='HTML'
                )
            else:
                # No post_id - bulk recurring for the queue (from /schedule)
                Database.update_user_session(user.id, BotStates.WAITING_RECURRING_COUNT, {
                    "interval_hours": interval_hours, 
                    "mode": RecurringSetup.BULK
                })
                await query.edit_message_text(
                    f"🔢 <b>Set Post Count Limit</b>\n\n"
                    f"<b>Interval:</b> Every {interval_hours} hours\n\n"
                    f"How many times should each post be repeated?\n\n"
                    f"<b>Examples:</b>\n"
                    f"• <code>5</code> - Each post will be shared 5 times\n"
                    f"• <code>10</code> - Each post will be shared 10 times\n"
                    f"• <code>30</code> - Each post will be shared 30 times\n\n"
                    f"<b>Send the number of repetitions:</b>",
                    parse_mode='HTML'
                )
            return
    
    elif action.startswith("date_"):
        # Parse "date_{interval_hours}" or "date_{interval_hours}_{post_id}"
        parts = action.split("_")
        if len(parts) >= 2:
            interval_hours = int(parts[1])
            
            if len(parts) >= 3:
                # Has post_id
                post_id = int(parts[2])
                Database.update_user_session(user.id, BotStates.WAITING_RECURRING_DATE, {
                    "interval_hours": interval_hours, 
                    "post_id": post_id,
                    "mode": RecurringSetup.INDIVIDUAL_WITH_ID
                })
                await query.edit_message_text(
                    f"📅 <b>Set End Date</b>\n\n"
                    f"<b>Interval:</b> Every {interval_hours} hours\n"
                    f"<b>Post ID:</b> {post_id}\n\n"
                    f"When should the recurring posts stop?\n\n"
                    f"<b>Format:</b> YYYY-MM-DD HH:MM\n"
                    f"<b>Examples:</b>\n"
                    f"• <code>2025-08-01 12:00</code> - Stop on August 1st at noon\n"
                    f"• <code>2025-12-31 23:59</code> - Stop on New Year's Eve\n\n"
                    f"<b>Send the end date and time (Kyiv timezone):</b>",
                    parse_mode='HTML'
                )
            else:
                # No post_id - bulk recurring for the queue (from /schedule)
                Database.update_user_session(user.id, BotStates.WAITING_RECURRING_DATE, {
                    "interval_hours": interval_hours, 
                    "mode": RecurringSetup.BULK
                })
                await query.edit_message_text(
                    f"📅 <b>Set End Date</b>\n\n"
                    f"<b>Interval:</b> Every {interval_hours} hours\n\n"
                    f"When should the recurring posts stop?\n\n"
                    f"<b>Format:</b> YYYY-MM-DD HH:MM\n"
                    f"<b>Examples:</b>\n"
                    f"• <code>2025-08-01 12:00</code> - Stop on August 1st at noon\n"
                    f"• <code>2025-12-31 23:59</code> - Stop on New Year's Eve\n\n"
                    f"<b>Send the end date and time (Kyiv timezone):</b>",
                    parse_mode='HTML'
                )
            return
    
    elif action.startswith("never_"):
        # Parse "never_{interval_hours}" or "never_{interval_hours}_{post_id}"
        parts = action.split("_")
        if len(parts) >= 2:
            interval_hours = int(parts[1])
            
            if len(parts) >= 3:
                # Has post_id
                post_id = int(parts[2])
                await show_recurring_start_time_options(query, user, {
                    'interval_hours': interval_hours,
                    'post_id': post_id,
                    'end_type': 'never',
                    'recurring_count': None,
                    'recurring_end_date': None,
                    'mode': RecurringSetup.INDIVIDUAL_WITH_ID
                })
            else:
                # No post_id - bulk recurring for the queue (from /schedule)
                await show_bulk_recurring_channel_choice(
                    query.edit_message_text, user, interval_hours, None, None)
            return
        
    if action.startswith("channel_"):
        # Bulk recurring channel pick: channel_<channel_id>_<hours>_<never|count|date>
        match = BULK_RECURRING_CHANNEL_RE.fullmatch(action[len("channel_"):])
        if not match:
            await query.answer("❌ Invalid selection.", show_alert=True)
            return
        await handle_bulk_recurring_channel_pick(
            query, user, match.group(1), int(match.group(2)), match.group(3), context)
        return
    
    # Handle initial options - extract interval from action type
    if action == "daily":
        interval_hours = 24
        interval_text = "24 hours (daily)"
    elif action == "2days":
        interval_hours = 48
        interval_text = "48 hours (every 2 days)"
    elif action == "weekly":
        interval_hours = 168
        interval_text = "168 hours (weekly)"
    elif action == "custom":
        session_data = {"action": "recurring_setup"}
        Database.update_user_session(user.id, BotStates.WAITING_RECURRING_HOURS, session_data)
        await query.edit_message_text(
            "🕰️ <b>Custom Interval</b>\n\n"
            "Enter the number of hours between posts (1-168):\n\n"
            "<b>Examples:</b>\n"
            "• <code>6</code> - Every 6 hours\n"
            "• <code>12</code> - Twice daily\n"
            "• <code>72</code> - Every 3 days\n\n"
            "<b>Send the number of hours:</b>",
            parse_mode='HTML'
        )
        return
    else:
        # Fallback for unknown actions
        interval_hours = 24
        interval_text = "24 hours (daily)"
    
    # Show end condition options
    keyboard = [
        [
            InlineKeyboardButton("🔢 End after X posts", callback_data=f"recurring_count_{interval_hours}"),
            InlineKeyboardButton("📅 End on specific date", callback_data=f"recurring_date_{interval_hours}")
        ],
        [
            InlineKeyboardButton("∞ Never end (manual stop)", callback_data=f"recurring_never_{interval_hours}")
        ],
        [InlineKeyboardButton("🔙 Back", callback_data="schedule_recurring")]
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    message = f"""
🔄 <b>Recurring Schedule Setup</b>

<b>Interval:</b> {interval_text}
<b>Posts:</b> Your queued posts, each repeating on this interval

<b>How should it end?</b>

• <b>Count:</b> Stop after a specific number of posts
• <b>Date:</b> Stop on a specific date  
• <b>Never:</b> Continue until manually stopped

Choose end condition:
"""
    
    await query.edit_message_text(message, reply_markup=reply_markup, parse_mode='HTML')

# Bulk recurring channel buttons: <channel_id>_<hours>_<end>. The count or end
# date stays in the session so the button fits Telegram's 64-byte limit.
BULK_RECURRING_CHANNEL_RE = re.compile(r"(.+)_(\d+)_(never|count|date)")


def _interval_label(interval_hours):
    """Human-readable interval for confirmation messages."""
    return {24: "24 hours (daily)", 48: "48 hours (every 2 days)",
            72: "72 hours (every 3 days)", 168: "168 hours (weekly)"}.get(
        interval_hours, f"{interval_hours} hours")


def _as_kyiv_datetime(value):
    """Session data holds dates as ISO strings; turn one back into an aware datetime."""
    if value is None or isinstance(value, datetime):
        return value
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        parsed = get_kyiv_timezone().localize(parsed)
    return parsed


def end_before_start_notice(recurring_end_date, start_time, what="first post"):
    """Refusal text when a recurring end date is not after its start, else None."""
    end = _as_kyiv_datetime(recurring_end_date)
    if end is None or start_time is None or end > start_time:
        return None
    relation = "before" if end < start_time else "at the same time as"
    return (f"❌ The end date ({end.strftime('%Y-%m-%d %H:%M')}) is {relation} the {what} "
            f"({start_time.strftime('%Y-%m-%d %H:%M')}).")


def setup_recurring_posts_direct(user, interval_hours, recurring_count=None, recurring_end_date=None,
                                 channel_id=None):
    """Turn the user's queued (unscheduled) posts for one channel into recurring posts.

    Rows are converted in place, so each keeps its media type, album bundle,
    caption entities and channel, and no file is ever deleted. Only this user's
    unscheduled pending posts in channel_id are touched.
    Returns (post_ids, first_post_times); both empty if nothing was converted.
    """
    if not channel_id or not Database.user_has_channel(user.id, channel_id):
        return [], []

    queued = Database.get_pending_posts(user.id, channel_id=channel_id, unscheduled_only=True)
    if not queued:
        return [], []

    kyiv_tz = get_kyiv_timezone()
    first_post_time = (get_current_kyiv_time() + timedelta(minutes=1)).astimezone(kyiv_tz)

    post_ids, times = [], []
    conn = Database.get_connection()
    try:
        cursor = conn.cursor()
        for i, post in enumerate(queued):
            # Stagger the first run by a minute per post, as before
            post_start_time = (first_post_time + timedelta(minutes=i)).astimezone(kyiv_tz)
            cursor.execute('''
                UPDATE posts SET
                    is_recurring = 1,
                    recurring_interval_hours = ?,
                    recurring_count = ?,
                    recurring_end_date = ?,
                    recurring_posted_count = 0,
                    scheduled_time = ?
                WHERE id = ? AND user_id = ? AND channel_id = ?
                  AND status = 'pending' AND scheduled_time IS NULL
            ''', (interval_hours, recurring_count, serialize_dt(recurring_end_date),
                  serialize_dt(post_start_time), post['id'], user.id, channel_id))
            if cursor.rowcount:
                post_ids.append(post['id'])
                times.append(post_start_time)
        conn.commit()
    finally:
        conn.close()

    return post_ids, times


async def show_bulk_recurring_channel_choice(send, user, interval_hours, recurring_count=None,
                                             recurring_end_date=None):
    """Ask which channel's queue to turn into recurring posts.

    send is query.edit_message_text or update.message.reply_text. The final
    step is a button press so the posts can be handed to the running scheduler.
    """
    queued = Database.get_unscheduled_posts(user.id)
    channels = Database.get_user_channels(user.id)
    counts = {}
    for post in queued:
        if post['channel_id'] and any(ch['channel_id'] == post['channel_id'] for ch in channels):
            counts[post['channel_id']] = counts.get(post['channel_id'], 0) + 1

    if not counts:
        Database.update_user_session(user.id, BotStates.IDLE)
        await send("❌ No queued posts to make recurring.")
        return

    if recurring_count:
        end_token = "count"
        end_text = f"After {recurring_count} posts each"
    elif recurring_end_date:
        end_token = "date"
        end_text = f"On {_as_kyiv_datetime(recurring_end_date).strftime('%Y-%m-%d %H:%M')} (Kyiv)"
    else:
        end_token = "never"
        end_text = "Never (manual stop)"

    Database.update_user_session(user.id, BotStates.RECURRING_BULK_CHANNEL, {
        'interval_hours': interval_hours,
        'recurring_count': recurring_count,
        'recurring_end_date': serialize_dt(recurring_end_date),
    })

    keyboard = []
    for channel in channels:
        if channel['channel_id'] in counts:
            keyboard.append([InlineKeyboardButton(
                f"📺 {channel['channel_name']} ({counts[channel['channel_id']]} posts)",
                callback_data=f"recurring_channel_{channel['channel_id']}_{interval_hours}_{end_token}"
            )])
    keyboard.append([InlineKeyboardButton("❌ Cancel", callback_data="schedule_cancel")])

    await send(
        f"📺 <b>Which channel's queue should repeat?</b>\n\n"
        f"<b>Interval:</b> Every {_interval_label(interval_hours)}\n"
        f"<b>End condition:</b> {end_text}\n\n"
        f"All queued posts for the channel you pick become recurring posts.",
        reply_markup=InlineKeyboardMarkup(keyboard),
        parse_mode='HTML'
    )


async def handle_bulk_recurring_channel_pick(query, user, channel_id, interval_hours, end_token, context=None):
    """Convert the chosen channel's queue to recurring posts and schedule them."""
    if not Database.user_has_channel(user.id, channel_id):
        logger.error(f"Security violation: User {user.id} attempted bulk recurring for channel {channel_id}")
        await query.edit_message_text(
            "❌ <b>Security Error</b>\n\nYou don't have access to this channel.",
            parse_mode='HTML'
        )
        return

    recurring_count = None
    recurring_end_date = None
    if end_token != "never":
        mode, session_data = Database.get_user_session(user.id)
        if mode != BotStates.RECURRING_BULK_CHANNEL or session_data.get('interval_hours') != interval_hours:
            await query.answer("Session expired. Please start again.", show_alert=True)
            return
        recurring_count = session_data.get('recurring_count')
        recurring_end_date = _as_kyiv_datetime(session_data.get('recurring_end_date'))
        if (end_token == "count" and not recurring_count) or (end_token == "date" and not recurring_end_date):
            await query.answer("Session expired. Please start again.", show_alert=True)
            return

    notice = end_before_start_notice(recurring_end_date, get_current_kyiv_time() + timedelta(minutes=1))
    if notice:
        Database.update_user_session(user.id, BotStates.IDLE)
        await query.edit_message_text(f"{notice}\n\nPlease start again with a later end date.")
        return

    post_ids, times = setup_recurring_posts_direct(
        user, interval_hours, recurring_count, recurring_end_date, channel_id=channel_id)
    Database.update_user_session(user.id, BotStates.IDLE)

    if not post_ids:
        await query.edit_message_text("❌ No queued posts for this channel.")
        return

    scheduler = get_shared_scheduler(context)
    if scheduler:
        try:
            await scheduler.schedule_posts(post_ids, times)
        except Exception as e:
            # Times are saved; the monitor job registers any missing jobs
            logger.warning(f"Scheduler registration for recurring posts failed: {e}")

    channels = Database.get_user_channels(user.id)
    channel_name = next((ch['channel_name'] for ch in channels if ch['channel_id'] == channel_id), channel_id)

    if recurring_count:
        end_info = f"• <b>Repetitions:</b> {recurring_count} times per post\n"
    elif recurring_end_date:
        end_info = f"• <b>End Date:</b> {recurring_end_date.strftime('%Y-%m-%d %H:%M')} (Kyiv)\n"
    else:
        end_info = "• <b>Duration:</b> Infinite (manual stop required)\n"

    await query.edit_message_text(
        f"✅ <b>Recurring Schedule Activated!</b>\n\n"
        f"<b>🔄 Posts:</b> {len(post_ids)}\n"
        f"<b>📺 Channel:</b> {html.escape(channel_name)}\n"
        f"<b>⏰ Interval:</b> Every {_interval_label(interval_hours)}\n"
        f"<b>🚀 First post:</b> {times[0].strftime('%Y-%m-%d %H:%M')} (Kyiv)\n"
        f"{end_info}\n"
        f"Use ♻️ Manage recurring in the menu to change or stop them.",
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back to Menu", callback_data="back_to_main")]]),
        parse_mode='HTML'
    )

def recurring_slot_suggestion(user_id, session_data):
    """The next free slot of the recurring post's channel, by its posting schedule, or None."""
    config = (session_data or {}).get('recurring_config') or {}
    channel_id = session_data.get('channel_id')
    post = Database.get_post_by_id(config['post_id']) if config.get('post_id') else None
    if post and post.get('user_id') == user_id:
        channel_id = post.get('channel_id') or channel_id
    if not channel_id:
        return None
    return next_free_slot(user_id, channel_id, ignore_post_id=config.get('post_id'))


def _start_time_keyboard(user_id, session_data):
    keyboard = [[InlineKeyboardButton("🚀 Start Now (in 1 minute)", callback_data="recurring_start_now")]]
    slot = recurring_slot_suggestion(user_id, session_data)
    if slot is not None:
        keyboard.append([InlineKeyboardButton(f"⏭ Next free slot ({slot.strftime('%a %d %b %H:%M')})",
                                              callback_data="recurring_start_slot")])
    keyboard += [
        [InlineKeyboardButton("⏱ In 1 hour", callback_data="recurring_start_in1h"),
         InlineKeyboardButton("🌆 Today 18:00", callback_data="recurring_start_today18")],
        [InlineKeyboardButton("🌅 Tomorrow 10:00", callback_data="recurring_start_tomorrow10"),
         InlineKeyboardButton("📅 Custom...", callback_data="recurring_start_custom")],
        [InlineKeyboardButton("🔙 Back", callback_data="back_to_main")]
    ]
    return keyboard


async def show_recurring_start_time_options(query, user, config: dict, notice: str = ""):
    """Show start time options for recurring posts, optionally under a notice line."""
    
    # Get current session data to preserve media info
    current_mode, current_session = Database.get_user_session(user.id)
    
    # Merge the recurring config with existing session data (preserve media info)
    merged_session = {**current_session, 'recurring_config': config}
    
    # Store the merged session
    Database.update_user_session(user.id, BotStates.RECURRING_START_TIME, merged_session)
    
    current_time = get_current_kyiv_time()
    interval_hours = config.get('interval_hours', 24)
    
    interval_text = _interval_label(interval_hours)
    
    end_type = config.get('end_type', 'never')
    if end_type == 'never':
        end_text = "Never (manual stop)"
    elif config.get('recurring_count'):
        end_text = f"After {config['recurring_count']} posts"
    elif config.get('recurring_end_date'):
        # Handle both string and datetime objects
        end_date = config['recurring_end_date']
        if isinstance(end_date, str):
            from datetime import datetime
            end_date = datetime.fromisoformat(end_date)
        end_text = f"On {end_date.strftime('%Y-%m-%d %H:%M')}"
    else:
        end_text = "Never"
    
    keyboard = _start_time_keyboard(user.id, merged_session)
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    await query.edit_message_text(
        (f"{notice}\n\n" if notice else "") +
        f"⏰ <b>When should the first post be sent?</b>\n\n"
        f"<b>Interval:</b> Every {interval_text}\n"
        f"<b>End condition:</b> {end_text}\n"
        f"<b>Current time:</b> {current_time.strftime('%Y-%m-%d %H:%M')} (Kyiv)\n\n"
        f"Choose when to start:",
        reply_markup=reply_markup,
        parse_mode='HTML'
    )


async def show_recurring_start_time_options_from_message(update: Update, user, config: dict):
    """Show start time options for recurring posts (from text message input)"""
    
    # Get current session data to preserve media info
    current_mode, current_session = Database.get_user_session(user.id)
    
    # Merge the recurring config with existing session data (preserve media info)
    merged_session = {**current_session, 'recurring_config': config}
    
    # Store the merged session
    Database.update_user_session(user.id, BotStates.RECURRING_START_TIME, merged_session)
    
    current_time = get_current_kyiv_time()
    interval_hours = config.get('interval_hours', 24)
    
    interval_text = _interval_label(interval_hours)
    
    end_type = config.get('end_type', 'never')
    if end_type == 'never':
        end_text = "Never (manual stop)"
    elif config.get('recurring_count'):
        end_text = f"After {config['recurring_count']} posts"
    elif config.get('recurring_end_date'):
        # Handle both string and datetime objects
        end_date = config['recurring_end_date']
        if isinstance(end_date, str):
            from datetime import datetime
            end_date = datetime.fromisoformat(end_date)
        end_text = f"On {end_date.strftime('%Y-%m-%d %H:%M')}"
    else:
        end_text = "Never"
    
    keyboard = _start_time_keyboard(user.id, merged_session)
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    await update.message.reply_text(
        f"⏰ <b>When should the first post be sent?</b>\n\n"
        f"<b>Interval:</b> Every {interval_text}\n"
        f"<b>End condition:</b> {end_text}\n"
        f"<b>Current time:</b> {current_time.strftime('%Y-%m-%d %H:%M')} (Kyiv)\n\n"
        f"Choose when to start:",
        reply_markup=reply_markup,
        parse_mode='HTML'
    )


def recurring_preset_start_time(start_type: str, now):
    """First-post time for a start preset, given the current Kyiv time.

    "now" and "in1h" are elapsed time. "today18" and "tomorrow10" are wall-clock
    times: they are computed on the naive Kyiv time and localized at the end,
    because timedelta/replace on a pytz-aware datetime keeps the old UTC offset
    and would land an hour off across a DST change.
    """
    kyiv_tz = get_kyiv_timezone()
    if start_type == "now":
        return (now + timedelta(minutes=1)).astimezone(kyiv_tz)
    if start_type == "in1h":
        return (now + timedelta(hours=1)).astimezone(kyiv_tz)

    local_now = now.astimezone(kyiv_tz).replace(tzinfo=None)
    if start_type == "today18":
        target = local_now.replace(hour=18, minute=0, second=0, microsecond=0)
        if target <= local_now:
            target += timedelta(days=1)
    else:  # tomorrow10
        target = (local_now + timedelta(days=1)).replace(hour=10, minute=0, second=0, microsecond=0)
    return kyiv_tz.localize(target)


async def handle_recurring_start_choice(query, user, start_type: str, context=None):
    """Handle when user selects start time option"""
    from datetime import timedelta
    
    mode, session_data = Database.get_user_session(user.id)
    if mode != BotStates.RECURRING_START_TIME:
        await query.answer("Session expired. Please start again.")
        return
    
    # Extract recurring config from merged session
    recurring_config = session_data.get('recurring_config', {})
    
    if start_type in ("now", "in1h", "today18", "tomorrow10"):
        # Quick presets - no typing needed
        first_post_time = recurring_preset_start_time(start_type, get_current_kyiv_time())
        await finalize_recurring_post(query, user, session_data, recurring_config, first_post_time, context)

    elif start_type == "slot":
        # The next free slot of the channel's posting schedule
        first_post_time = recurring_slot_suggestion(user.id, session_data)
        if first_post_time is None:
            await query.answer("No free posting slot found. Pick another start.", show_alert=True)
            return
        await finalize_recurring_post(query, user, session_data, recurring_config, first_post_time, context)

    elif start_type == "custom":
        # Ask for custom datetime input
        current_time = get_current_kyiv_time()
        Database.update_user_session(user.id, BotStates.WAITING_RECURRING_START_TIME, session_data)
        
        await query.edit_message_text(
            f"📅 <b>Set Start Date &amp; Time</b>\n\n"
            f"<b>Current time:</b> {current_time.strftime('%Y-%m-%d %H:%M')} (Kyiv)\n\n"
            f"Enter when the first post should be sent:\n\n"
            f"<b>Format:</b> <code>YYYY-MM-DD HH:MM</code>\n\n"
            f"<b>Examples:</b>\n"
            f"• <code>{(current_time + timedelta(hours=2)).strftime('%Y-%m-%d %H:%M')}</code> - In 2 hours\n"
            f"• <code>{(current_time + timedelta(days=1)).strftime('%Y-%m-%d')} 10:00</code> - Tomorrow at 10 AM\n"
            f"• <code>{(current_time + timedelta(days=7)).strftime('%Y-%m-%d')} 14:00</code> - Next week at 2 PM\n\n"
            f"<b>Send the date and time (Kyiv timezone):</b>",
            parse_mode='HTML'
        )


async def handle_recurring_start_time_input(update: Update, user, text: str, session_data: dict, context=None):
    """Handle custom start time input for recurring posts"""
    from datetime import datetime
    
    text = text.strip()
    current_time = get_current_kyiv_time()
    kyiv_tz = get_kyiv_timezone()
    
    try:
        # Parse the datetime input
        if ' ' in text:
            start_time = datetime.strptime(text, '%Y-%m-%d %H:%M')
        else:
            # If only date provided, default to current hour
            start_time = datetime.strptime(text, '%Y-%m-%d')
            start_time = start_time.replace(hour=current_time.hour, minute=0)
        
        # Make it timezone-aware
        start_time = kyiv_tz.localize(start_time)

        if is_too_far_ahead(start_time, current_time):
            await update.message.reply_text(f"❌ {TOO_FAR_AHEAD_MESSAGE}\n\nTry again:")
            return True
        
        # Validate it's in the future
        if start_time <= current_time:
            await update.message.reply_text(
                f"❌ Start time must be in the future.\n\n"
                f"<b>Current time:</b> {current_time.strftime('%Y-%m-%d %H:%M')} (Kyiv)\n\n"
                f"Please enter a future date and time:",
                parse_mode='HTML'
            )
            return True
        
        # Finalize the recurring post
        await finalize_recurring_post_from_message(update, user, session_data, start_time, context)
        return True
        
    except ValueError:
        bad_date = explain_bad_date(text.split(' ')[0], "")
        if bad_date:
            await update.message.reply_text(f"❌ {bad_date}\n\nTry again:")
            return True
        await update.message.reply_text(
            f"❌ Invalid date format.\n\n"
            f"Please use: <code>YYYY-MM-DD HH:MM</code>\n"
            f"Example: <code>{current_time.strftime('%Y-%m-%d %H:%M')}</code>\n\n"
            f"Try again:",
            parse_mode='HTML'
        )
        return True


def _make_post_recurring(user, post_id, interval_hours, recurring_count, recurring_end_date, first_post_time):
    """Turn one of the user's pending posts into a recurring post, in place."""
    conn = Database.get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute('''
            UPDATE posts SET
                is_recurring = 1,
                recurring_interval_hours = ?,
                recurring_count = ?,
                recurring_end_date = ?,
                scheduled_time = ?
            WHERE id = ? AND user_id = ? AND status = 'pending'
        ''', (interval_hours, recurring_count, serialize_dt(recurring_end_date),
              serialize_dt(first_post_time), post_id, user.id))
        conn.commit()
        return cursor.rowcount > 0
    finally:
        conn.close()


def _arm_recurring_job(context, post_id, first_post_time):
    """Give the running scheduler the post's first run now.

    Without it the post waits for the 5-minute monitor, and a start sooner than
    that is already overdue when the monitor finds it.
    """
    scheduler = get_shared_scheduler(context)
    if scheduler is None:
        logger.error(f"Shared scheduler unavailable - recurring post {post_id} waits for the monitor")
        return
    try:
        scheduler._schedule_single_post(post_id, first_post_time)
        logger.info(f"Scheduled recurring post {post_id} via shared scheduler")
    except Exception as e:
        # The time is saved; the monitor registers a missing job
        logger.warning(f"Could not arm recurring post {post_id}: {e}")


async def finalize_recurring_post(query, user, session_data: dict, recurring_config: dict, first_post_time, context=None):
    """Finalize and create the recurring post"""
    
    post_id = recurring_config.get('post_id')
    interval_hours = recurring_config.get('interval_hours')
    recurring_count = recurring_config.get('recurring_count')
    recurring_end_date = recurring_config.get('recurring_end_date')
    mode = recurring_config.get('mode')
    
    # Handle existing post (from individual mode with post_id)
    if post_id and mode == RecurringSetup.INDIVIDUAL_WITH_ID:
        notice = end_before_start_notice(recurring_end_date, first_post_time)
        if notice:
            await show_recurring_start_time_options(
                query, user, recurring_config, notice=f"{notice} Pick an earlier start:")
            return
        try:
            recurring_end_date = _as_kyiv_datetime(recurring_end_date)
            if not _make_post_recurring(user, post_id, interval_hours, recurring_count,
                                        recurring_end_date, first_post_time):
                raise ValueError(f"post {post_id} is not a pending post of user {user.id}")
            Database.update_user_session(user.id, BotStates.IDLE)
            
            _arm_recurring_job(context, post_id, first_post_time)
            
            interval_text = f"{interval_hours} hours"
            if interval_hours == 24:
                interval_text = "24 hours (daily)"
            elif interval_hours == 48:
                interval_text = "48 hours (every 2 days)"
            elif interval_hours == 168:
                interval_text = "168 hours (weekly)"
            
            end_info = ""
            if recurring_count:
                end_info = f"<b>End Condition:</b> After {recurring_count} posts\n"
            elif recurring_end_date:
                end_info = f"<b>End Condition:</b> On {recurring_end_date.strftime('%Y-%m-%d %H:%M')}\n"
            else:
                end_info = "<b>End Condition:</b> Never (runs until manually stopped)\n"
            
            keyboard = [[InlineKeyboardButton("🔙 Back to Menu", callback_data="back_to_main")]]
            reply_markup = InlineKeyboardMarkup(keyboard)
            
            await query.edit_message_text(
                f"✅ <b>Recurring Post Scheduled!</b>\n\n"
                f"<b>Post ID:</b> {post_id}\n"
                f"<b>Interval:</b> Every {interval_text}\n"
                f"{end_info}"
                f"<b>First Post:</b> {first_post_time.strftime('%Y-%m-%d %H:%M')} (Kyiv time)\n\n"
                f"Your recurring post will start at the scheduled time!",
                reply_markup=reply_markup,
                parse_mode='HTML'
            )
            return
            
        except Exception as e:
            logger.error(f"Failed to set up recurring post {post_id}: {e}", exc_info=True)
            await query.edit_message_text(
                "❌ <b>Error Setting Up Recurring Post</b>\n\n"
                "Failed to configure the recurring schedule. Please try again.",
                parse_mode='HTML'
            )
            return
    
    # Default: show error
    await query.edit_message_text("❌ Error: Unknown recurring mode. Please try again.")
    Database.update_user_session(user.id, BotStates.IDLE)


async def finalize_recurring_post_from_message(update: Update, user, session_data: dict, first_post_time,
                                               context=None):
    """Finalize recurring post creation from text message (custom start time)"""
    
    # Extract recurring config from session_data
    recurring_config = session_data.get('recurring_config', {})
    
    post_id = recurring_config.get('post_id')
    interval_hours = recurring_config.get('interval_hours')
    recurring_count = recurring_config.get('recurring_count')
    recurring_end_date = recurring_config.get('recurring_end_date')
    mode = recurring_config.get('mode')
    
    # Handle existing post (from individual mode with post_id)
    if post_id and mode == RecurringSetup.INDIVIDUAL_WITH_ID:
        notice = end_before_start_notice(recurring_end_date, first_post_time)
        if notice:
            await update.message.reply_text(f"{notice}\n\nPlease enter an earlier start time:")
            return
        try:
            recurring_end_date = _as_kyiv_datetime(recurring_end_date)
            if not _make_post_recurring(user, post_id, interval_hours, recurring_count,
                                        recurring_end_date, first_post_time):
                raise ValueError(f"post {post_id} is not a pending post of user {user.id}")
            Database.update_user_session(user.id, BotStates.IDLE)
            _arm_recurring_job(context, post_id, first_post_time)
            
            interval_text = f"{interval_hours} hours"
            if interval_hours == 24:
                interval_text = "24 hours (daily)"
            elif interval_hours == 48:
                interval_text = "48 hours (every 2 days)"
            elif interval_hours == 168:
                interval_text = "168 hours (weekly)"
            
            end_info = ""
            if recurring_count:
                end_info = f"<b>End Condition:</b> After {recurring_count} posts\n"
            elif recurring_end_date:
                end_info = f"<b>End Condition:</b> On {recurring_end_date.strftime('%Y-%m-%d %H:%M')}\n"
            else:
                end_info = "<b>End Condition:</b> Never (runs until manually stopped)\n"
            
            keyboard = [[InlineKeyboardButton("🔙 Back to Menu", callback_data="back_to_main")]]
            reply_markup = InlineKeyboardMarkup(keyboard)
            
            await update.message.reply_text(
                f"✅ <b>Recurring Post Scheduled!</b>\n\n"
                f"<b>Post ID:</b> {post_id}\n"
                f"<b>Interval:</b> Every {interval_text}\n"
                f"{end_info}"
                f"<b>First Post:</b> {first_post_time.strftime('%Y-%m-%d %H:%M')} (Kyiv time)\n\n"
                f"Your recurring post will start at the scheduled time!",
                reply_markup=reply_markup,
                parse_mode='HTML'
            )
            return
            
        except Exception as e:
            logger.error(f"Failed to set up recurring post {post_id}: {e}", exc_info=True)
            await update.message.reply_text(
                "❌ <b>Error Setting Up Recurring Post</b>\n\n"
                "Failed to configure the recurring schedule. Please try again.",
                parse_mode='HTML'
            )
            return
    
    await update.message.reply_text("❌ Error: Unknown recurring mode. Please try again.")
    Database.update_user_session(user.id, BotStates.IDLE)


async def handle_recurring_hours_input(update: Update, user, text: str, session_data: dict):
    """Handle custom recurring hours input"""
    try:
        hours = int(text.strip())
        if hours < 1 or hours > 168:
            await update.message.reply_text(
                "❌ Invalid hours. Please enter a number between 1 and 168 hours.\n\n"
                "<b>Examples:</b>\n"
                "• <code>6</code> - Every 6 hours\n"
                "• <code>24</code> - Daily\n"
                "• <code>168</code> - Weekly\n\n"
                "Try again:",
                parse_mode='HTML'
            )
            return
        
        # Get post_id if present (from schedule_custom flow)
        post_id = session_data.get('post_id')
        
        # Check if this is for a specific post (has post_id from schedule_custom)
        if session_data.get('action') == 'schedule_custom' and post_id:
            # Show end condition options with post_id preserved
            keyboard = [
                [
                    InlineKeyboardButton("🔢 End after X posts", callback_data=f"recurring_count_{hours}_{post_id}"),
                    InlineKeyboardButton("📅 End on date", callback_data=f"recurring_date_{hours}_{post_id}")
                ],
                [
                    InlineKeyboardButton("∞ Never end", callback_data=f"recurring_never_{hours}_{post_id}")
                ],
                [InlineKeyboardButton("🔙 Back", callback_data="back_to_main")]
            ]
            reply_markup = InlineKeyboardMarkup(keyboard)
            
            message = f"""
🔄 <b>Recurring Schedule Setup</b>

<b>Post ID:</b> {post_id}
<b>Interval:</b> Every {hours} hours

<b>How should it end?</b>

• <b>Count:</b> Stop after a specific number of posts
• <b>Date:</b> Stop on a specific date  
• <b>Never:</b> Continue until manually stopped

Choose end condition:
"""
            
            await update.message.reply_text(message, reply_markup=reply_markup, parse_mode='HTML')
            # Keep session with post_id for the flow
            Database.update_user_session(user.id, BotStates.RECURRING_END_CONDITION, {
                "post_id": post_id,
                "interval_hours": hours
            })
        else:
            # Show end condition options for bulk posts
            keyboard = [
                [
                    InlineKeyboardButton("🔢 End after X posts", callback_data=f"recurring_count_{hours}"),
                    InlineKeyboardButton("📅 End on specific date", callback_data=f"recurring_date_{hours}")
                ],
                [
                    InlineKeyboardButton("∞ Never end (manual stop)", callback_data=f"recurring_never_{hours}")
                ],
                [InlineKeyboardButton("🔙 Back", callback_data="schedule_recurring")]
            ]
            reply_markup = InlineKeyboardMarkup(keyboard)
            
            message = f"""
🔄 <b>Recurring Schedule Setup</b>

<b>Interval:</b> Every {hours} hours
<b>Posts:</b> Your queued posts, each repeating on this interval

<b>How should it end?</b>

• <b>Count:</b> Stop after a specific number of posts
• <b>Date:</b> Stop on a specific date  
• <b>Never:</b> Continue until manually stopped

Choose end condition:
"""
            
            await update.message.reply_text(message, reply_markup=reply_markup, parse_mode='HTML')
            Database.update_user_session(user.id, BotStates.IDLE)
        
    except ValueError:
        await update.message.reply_text(
            "❌ Please enter a valid number of hours (1-168).\n\n"
            "Examples: 6, 12, 24, 48, 168\n\n"
            "Try again:"
        )

async def handle_recurring_count_input(update: Update, user, text: str, session_data: dict):
    """Handle recurring count input"""
    try:
        count = int(text.strip())
    except ValueError:
        await update.message.reply_text(
            "❌ Please enter a valid number.\n\n"
            "Examples: 5, 10, 20, 30\n\n"
            "Try again:"
        )
        return

    if count < 1 or count > 1000:
        await update.message.reply_text(
            "❌ Invalid count. Please enter a number between 1 and 1000.\n\n"
            "<b>Examples:</b>\n"
            "• <code>5</code> - Each post shared 5 times\n"
            "• <code>10</code> - Each post shared 10 times\n"
            "• <code>30</code> - Each post shared 30 times\n\n"
            "Try again:",
            parse_mode='HTML'
        )
        return

    interval_hours = session_data.get('interval_hours')
    mode = session_data.get('mode')

    if mode == RecurringSetup.INDIVIDUAL_WITH_ID:
        # One post: ask when it should start (it is scheduled from that button)
        config = {
            'interval_hours': interval_hours,
            'end_type': 'count',
            'recurring_count': count,
            'recurring_end_date': None,
            'mode': mode,
            'post_id': session_data.get('post_id'),
        }
        await show_recurring_start_time_options_from_message(update, user, config)
    else:
        # Bulk recurring for the queue: pick the channel next
        await show_bulk_recurring_channel_choice(update.message.reply_text, user, interval_hours, count, None)

async def handle_recurring_date_input(update: Update, user, text: str, session_data: dict):
    """Handle recurring end date input"""
    from datetime import datetime

    # Parse the date string
    date_str = text.strip()

    # Try different date formats
    date_formats = [
        "%Y-%m-%d %H:%M",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d",
        "%m/%d/%Y %H:%M",
        "%d.%m.%Y %H:%M"
    ]

    end_date = None
    for fmt in date_formats:
        try:
            end_date = datetime.strptime(date_str, fmt)
            break
        except ValueError:
            continue

    if not end_date:
        await update.message.reply_text(
            "❌ Invalid date format. Please use one of these formats:\n\n"
            "• <code>YYYY-MM-DD HH:MM</code> (recommended)\n"
            "• <code>YYYY-MM-DD</code> (will use 00:00)\n"
            "• <code>MM/DD/YYYY HH:MM</code>\n\n"
            "<b>Examples:</b>\n"
            "• <code>2025-08-01 12:00</code>\n"
            "• <code>2025-12-31 23:59</code>\n\n"
            "Try again:",
            parse_mode='HTML'
        )
        return

    # Add timezone info
    end_date = get_kyiv_timezone().localize(end_date)

    # Check if date is in the future
    current_time = get_current_kyiv_time()
    if end_date <= current_time:
        await update.message.reply_text(
            "❌ End date must be in the future.\n\n"
            f"Current time: {current_time.strftime('%Y-%m-%d %H:%M')} (Kyiv)\n"
            f"Your date: {end_date.strftime('%Y-%m-%d %H:%M')} (Kyiv)\n\n"
            "Please enter a future date:"
        )
        return

    interval_hours = session_data.get('interval_hours')
    mode = session_data.get('mode')

    if mode == RecurringSetup.INDIVIDUAL_WITH_ID:
        # One post: ask when it should start (it is scheduled from that button)
        config = {
            'interval_hours': interval_hours,
            'end_type': 'date',
            'recurring_count': None,
            'recurring_end_date': end_date.isoformat(),
            'mode': mode,
            'post_id': session_data.get('post_id'),
        }
        await show_recurring_start_time_options_from_message(update, user, config)
    else:
        # Bulk recurring for the queue: pick the channel next
        await show_bulk_recurring_channel_choice(update.message.reply_text, user, interval_hours, None, end_date)


# ==================== RECURRING POSTS MANAGEMENT ====================

async def show_recurring_posts_menu(query, user):
    """Show the main recurring posts management menu"""
    try:
        recurring_posts = Database.get_user_recurring_posts(user.id)
        
        if not recurring_posts:
            keyboard = [[InlineKeyboardButton("🔙 Back to Menu", callback_data="back_to_main")]]
            reply_markup = InlineKeyboardMarkup(keyboard)
            
            await query.edit_message_text(
                "🔄 <b>No Recurring Posts</b>\n\n"
                "You don't have any active recurring posts.\n\n"
                "Use <b>Recurring Mode</b> from the main menu to create one!",
                reply_markup=reply_markup,
                parse_mode='HTML'
            )
            return
        
        channels = {}
        for post in recurring_posts:
            channel_id = post['channel_id']
            channel_name = post.get('channel_name', channel_id)
            if channel_id not in channels:
                channels[channel_id] = {'name': channel_name, 'count': 0}
            channels[channel_id]['count'] += 1
        
        keyboard = []
        for channel_id, info in channels.items():
            keyboard.append([InlineKeyboardButton(
                f"📺 {info['name']} ({info['count']} recurring)",
                callback_data=f"recur_manage_ch_{channel_id}"
            )])
        
        keyboard.append([InlineKeyboardButton("🔙 Back to Menu", callback_data="back_to_main")])
        reply_markup = InlineKeyboardMarkup(keyboard)
        
        await query.edit_message_text(
            f"🔄 <b>Manage Recurring Posts</b>\n\n"
            f"You have <b>{len(recurring_posts)}</b> active recurring post(s).\n\n"
            f"Select a channel to view and manage recurring posts:",
            reply_markup=reply_markup,
            parse_mode='HTML'
        )
        
    except Exception as e:
        logger.error(f"Error in show_recurring_posts_menu: {e}", exc_info=True)
        await query.edit_message_text(f"❌ Error: {html.escape(str(e))}", parse_mode='HTML')


async def handle_recurring_channel_posts(query, user, channel_id: str):
    """Show recurring posts for a specific channel with navigation"""
    try:
        posts = Database.get_user_recurring_posts(user.id, channel_id)
        
        if not posts:
            keyboard = [[InlineKeyboardButton("🔙 Back", callback_data="recurring_manage_menu")]]
            reply_markup = InlineKeyboardMarkup(keyboard)
            
            await query.edit_message_text(
                "❌ No recurring posts found for this channel.",
                reply_markup=reply_markup
            )
            return
        
        session_data = {
            'recurring_posts': [p['id'] for p in posts],
            'current_index': 0,
            'channel_id': channel_id
        }
        Database.update_user_session(user.id, BotStates.RECURRING_MANAGE, session_data)
        
        await show_recurring_post_detail(query, user, posts[0], 0, len(posts))
        
    except Exception as e:
        logger.error(f"Error in handle_recurring_channel_posts: {e}", exc_info=True)
        await query.edit_message_text(f"❌ Error: {html.escape(str(e))}", parse_mode='HTML')


async def show_recurring_post_detail(query, user, post: dict, index: int, total: int):
    """Show details of a recurring post with edit/delete options"""
    try:
        post_id = post['id']
        interval = post.get('recurring_interval_hours', 24)
        end_date = post.get('recurring_end_date')
        count_limit = post.get('recurring_count')
        posted_count = post.get('recurring_posted_count', 0)
        description = post.get('description', '')
        media_type = post.get('media_type', 'photo')
        next_post = post.get('scheduled_time')
        channel_name = post.get('channel_name', post.get('channel_id', 'Unknown'))
        
        interval_text = f"{interval} hours"
        if interval == 24:
            interval_text = "Daily (24h)"
        elif interval == 48:
            interval_text = "Every 2 days"
        elif interval == 168:
            interval_text = "Weekly"
        
        if count_limit:
            remaining = count_limit - posted_count
            end_text = f"{remaining} posts remaining (of {count_limit})"
        elif end_date:
            end_text = f"Until {end_date.strftime('%Y-%m-%d %H:%M')}"
        else:
            end_text = "Never (infinite)"
        
        caption_text = html.escape(description[:100] + "..." if len(description) > 100 else description) if description else "<i>No caption</i>"
        next_text = next_post.strftime('%Y-%m-%d %H:%M') if next_post else "Not scheduled"
        
        media_icons = {'photo': '📸', 'video': '🎥', 'audio': '🎵', 'animation': '🎬', 'document': '📄'}
        media_icon = media_icons.get(media_type, '📁')
        
        nav_buttons = []
        if index > 0:
            nav_buttons.append(InlineKeyboardButton("⬅️ Prev", callback_data=f"recur_nav_{index-1}"))
        if index < total - 1:
            nav_buttons.append(InlineKeyboardButton("Next ➡️", callback_data=f"recur_nav_{index+1}"))
        
        keyboard = []
        if nav_buttons:
            keyboard.append(nav_buttons)
        
        keyboard.extend([
            [
                InlineKeyboardButton("👁️ Preview", callback_data=f"recur_preview_{post_id}"),
                InlineKeyboardButton("✏️ Caption", callback_data=f"recur_editcap_{post_id}")
            ],
            [
                InlineKeyboardButton("⏱️ Interval", callback_data=f"recur_editint_{post_id}"),
                InlineKeyboardButton("🔚 End Condition", callback_data=f"recur_editend_{post_id}")
            ],
            [InlineKeyboardButton("🗑️ Delete", callback_data=f"recur_delete_{post_id}")],
            [InlineKeyboardButton("🔙 Back to Channels", callback_data="recurring_manage_menu")]
        ])
        
        reply_markup = InlineKeyboardMarkup(keyboard)
        
        await query.edit_message_text(
            f"🔄 <b>Recurring Post #{post_id}</b> ({index+1}/{total})\n\n"
            f"<b>📺 Channel:</b> {html.escape(channel_name)}\n"
            f"<b>{media_icon} Type:</b> {media_type.capitalize()}\n"
            f"<b>⏱️ Interval:</b> {interval_text}\n"
            f"<b>📊 Posted:</b> {posted_count} times\n"
            f"<b>🔚 Ends:</b> {end_text}\n"
            f"<b>📅 Next Post:</b> {next_text}\n\n"
            f"<b>📝 Caption:</b>\n{caption_text}",
            reply_markup=reply_markup,
            parse_mode='HTML'
        )
        
    except Exception as e:
        logger.error(f"Error in show_recurring_post_detail: {e}", exc_info=True)
        await query.edit_message_text(f"❌ Error: {html.escape(str(e))}", parse_mode='HTML')


async def handle_recurring_navigation(query, user, new_index: int):
    """Handle navigation between recurring posts"""
    try:
        mode, session_data = Database.get_user_session(user.id)
        if mode != BotStates.RECURRING_MANAGE:
            await query.answer("Session expired. Please start again.")
            return
        
        post_ids = session_data.get('recurring_posts', [])
        
        if not post_ids or new_index < 0 or new_index >= len(post_ids):
            await query.answer("Invalid navigation")
            return
        
        session_data['current_index'] = new_index
        Database.update_user_session(user.id, BotStates.RECURRING_MANAGE, session_data)
        
        post_id = post_ids[new_index]
        posts = Database.get_user_recurring_posts(user.id, session_data.get('channel_id'))
        post = next((p for p in posts if p['id'] == post_id), None)
        
        if not post:
            await query.answer("Post not found")
            return
        
        await show_recurring_post_detail(query, user, post, new_index, len(post_ids))
        
    except Exception as e:
        logger.error(f"Error in handle_recurring_navigation: {e}", exc_info=True)
        await query.answer(f"Error: {str(e)[:50]}")


async def handle_recurring_preview(query, user, post_id: int):
    """Preview the media of a recurring post"""
    try:
        posts = Database.get_user_recurring_posts(user.id)
        post = next((p for p in posts if p['id'] == post_id), None)
        
        if not post:
            await query.answer("Post not found")
            return
        
        file_path = post.get('file_path')
        media_type = post.get('media_type', 'photo')
        description = post.get('description', '')
        caption_entities_json = post.get('caption_entities')
        
        if not file_path or not os.path.exists(file_path):
            await query.answer("Media file not found")
            return
        
        caption_entities = None
        if caption_entities_json:
            import json
            try:
                entities_data = json.loads(caption_entities_json)
                caption_entities = [
                    MessageEntity(
                        type=e['type'],
                        offset=e['offset'],
                        length=e['length'],
                        url=e.get('url'),
                        language=e.get('language')
                    ) for e in entities_data
                ]
            except:
                pass
        
        keyboard = [[InlineKeyboardButton("🔙 Back", callback_data=f"recur_back_{post_id}")]]
        reply_markup = InlineKeyboardMarkup(keyboard)
        
        with open(file_path, 'rb') as f:
            if media_type == 'photo':
                await query.message.chat.send_photo(
                    photo=f,
                    caption=description if description else None,
                    caption_entities=caption_entities,
                    reply_markup=reply_markup
                )
            elif media_type == 'video':
                await query.message.chat.send_video(
                    video=f,
                    caption=description if description else None,
                    caption_entities=caption_entities,
                    reply_markup=reply_markup
                )
            elif media_type == 'audio':
                await query.message.chat.send_audio(
                    audio=f,
                    caption=description if description else None,
                    caption_entities=caption_entities,
                    reply_markup=reply_markup
                )
            elif media_type == 'animation':
                await query.message.chat.send_animation(
                    animation=f,
                    caption=description if description else None,
                    caption_entities=caption_entities,
                    reply_markup=reply_markup
                )
            else:
                await query.message.chat.send_document(
                    document=f,
                    caption=description if description else None,
                    caption_entities=caption_entities,
                    reply_markup=reply_markup
                )
        
        await query.answer("Preview sent!")
        
    except Exception as e:
        logger.error(f"Error in handle_recurring_preview: {e}", exc_info=True)
        await query.answer(f"Error: {str(e)[:50]}")


async def handle_recurring_edit_caption(query, user, post_id: int):
    """Start editing the caption of a recurring post"""
    try:
        session_data = {
            'editing_recurring_id': post_id,
            'editing_type': 'caption'
        }
        Database.update_user_session(user.id, BotStates.RECURRING_EDIT_CAPTION, session_data)
        
        keyboard = [[InlineKeyboardButton("❌ Cancel", callback_data=f"recur_back_{post_id}")]]
        reply_markup = InlineKeyboardMarkup(keyboard)
        
        await query.edit_message_text(
            f"✏️ <b>Edit Caption for Recurring Post #{post_id}</b>\n\n"
            f"Send the new caption with formatting (bold, italic, etc.).\n\n"
            f"Send <code>skip</code> to remove the caption.\n\n"
            f"<b>Formatting Tips:</b>\n"
            f"• Use Telegram's built-in formatting\n"
            f"• Bold, italic, underline, strikethrough all work\n"
            f"• Links and code blocks are preserved",
            reply_markup=reply_markup,
            parse_mode='HTML'
        )
        
    except Exception as e:
        logger.error(f"Error in handle_recurring_edit_caption: {e}", exc_info=True)
        await query.answer(f"Error: {str(e)[:50]}")


async def handle_recurring_edit_interval(query, user, post_id: int):
    """Show interval editing options"""
    try:
        keyboard = [
            [
                InlineKeyboardButton("6h", callback_data=f"recur_setint_{post_id}_6"),
                InlineKeyboardButton("12h", callback_data=f"recur_setint_{post_id}_12"),
                InlineKeyboardButton("24h", callback_data=f"recur_setint_{post_id}_24")
            ],
            [
                InlineKeyboardButton("48h", callback_data=f"recur_setint_{post_id}_48"),
                InlineKeyboardButton("72h", callback_data=f"recur_setint_{post_id}_72"),
                InlineKeyboardButton("168h (weekly)", callback_data=f"recur_setint_{post_id}_168")
            ],
            [InlineKeyboardButton("🔙 Cancel", callback_data=f"recur_back_{post_id}")]
        ]
        reply_markup = InlineKeyboardMarkup(keyboard)
        
        await query.edit_message_text(
            f"⏱️ <b>Change Interval for Post #{post_id}</b>\n\n"
            f"Select new posting interval:",
            reply_markup=reply_markup,
            parse_mode='HTML'
        )
        
    except Exception as e:
        logger.error(f"Error in handle_recurring_edit_interval: {e}", exc_info=True)
        await query.answer(f"Error: {str(e)[:50]}")


async def handle_recurring_set_interval(query, user, post_id: int, interval_hours: int):
    """Apply new interval to recurring post"""
    try:
        success = Database.update_recurring_post_interval(post_id, interval_hours, user_id=user.id)
        
        if success:
            await query.answer(f"Interval updated to {interval_hours}h!")
            
            posts = Database.get_user_recurring_posts(user.id)
            post = next((p for p in posts if p['id'] == post_id), None)
            if post:
                await show_recurring_post_detail(query, user, post, 0, 1)
        else:
            await query.answer("Failed to update interval")
        
    except Exception as e:
        logger.error(f"Error in handle_recurring_set_interval: {e}", exc_info=True)
        await query.answer(f"Error: {str(e)[:50]}")


async def handle_recurring_edit_end(query, user, post_id: int):
    """Show end condition editing options"""
    try:
        keyboard = [
            [InlineKeyboardButton("🔄 Never (Infinite)", callback_data=f"recur_setend_{post_id}_never")],
            [
                InlineKeyboardButton("5 times", callback_data=f"recur_setend_{post_id}_count_5"),
                InlineKeyboardButton("10 times", callback_data=f"recur_setend_{post_id}_count_10")
            ],
            [
                InlineKeyboardButton("20 times", callback_data=f"recur_setend_{post_id}_count_20"),
                InlineKeyboardButton("50 times", callback_data=f"recur_setend_{post_id}_count_50")
            ],
            [InlineKeyboardButton("📅 Custom Date", callback_data=f"recur_setend_{post_id}_date")],
            [InlineKeyboardButton("🔙 Cancel", callback_data=f"recur_back_{post_id}")]
        ]
        reply_markup = InlineKeyboardMarkup(keyboard)
        
        await query.edit_message_text(
            f"🔚 <b>Change End Condition for Post #{post_id}</b>\n\n"
            f"Select when this recurring post should stop:",
            reply_markup=reply_markup,
            parse_mode='HTML'
        )
        
    except Exception as e:
        logger.error(f"Error in handle_recurring_edit_end: {e}", exc_info=True)
        await query.answer(f"Error: {str(e)[:50]}")


async def handle_recurring_set_end(query, user, post_id: int, end_type: str, context=None):
    """Apply new end condition to recurring post"""
    try:
        if end_type == "never":
            success = Database.update_recurring_post_end_condition(post_id, None, None, user_id=user.id)
            msg = "End condition set to: Never"
        elif end_type.startswith("count_"):
            count = int(end_type.replace("count_", ""))
            success = Database.update_recurring_post_end_condition(post_id, count, None, user_id=user.id)
            msg = f"End condition set to: {count} times"
        elif end_type == "date":
            session_data = {
                'editing_recurring_id': post_id,
                'editing_type': 'end_date'
            }
            Database.update_user_session(user.id, BotStates.RECURRING_EDIT_END_DATE, session_data)
            
            keyboard = [[InlineKeyboardButton("❌ Cancel", callback_data=f"recur_back_{post_id}")]]
            reply_markup = InlineKeyboardMarkup(keyboard)
            
            await query.edit_message_text(
                f"📅 <b>Set End Date for Post #{post_id}</b>\n\n"
                f"Enter the end date in format:\n"
                f"<code>YYYY-MM-DD HH:MM</code>\n\n"
                f"Example: <code>2026-02-15 18:00</code>",
                reply_markup=reply_markup,
                parse_mode='HTML'
            )
            return
        else:
            await query.answer("Invalid end type")
            return
        
        if success:
            await query.answer(msg)
            
            posts = Database.get_user_recurring_posts(user.id)
            post = next((p for p in posts if p['id'] == post_id), None)
            if post:
                await show_recurring_post_detail(query, user, post, 0, 1)
        else:
            await query.answer("Failed to update end condition")
        
    except Exception as e:
        logger.error(f"Error in handle_recurring_set_end: {e}", exc_info=True)
        await query.answer(f"Error: {str(e)[:50]}")


async def handle_recurring_delete(query, user, post_id: int):
    """Confirm deletion of recurring post"""
    try:
        keyboard = [
            [
                InlineKeyboardButton("✅ Yes, Delete", callback_data=f"recur_confirmdel_{post_id}"),
                InlineKeyboardButton("❌ Cancel", callback_data=f"recur_back_{post_id}")
            ]
        ]
        reply_markup = InlineKeyboardMarkup(keyboard)
        
        await query.edit_message_text(
            f"🗑️ <b>Delete Recurring Post #{post_id}?</b>\n\n"
            f"This will stop all future posts and remove the media file.\n\n"
            f"<b>This action cannot be undone!</b>",
            reply_markup=reply_markup,
            parse_mode='HTML'
        )
        
    except Exception as e:
        logger.error(f"Error in handle_recurring_delete: {e}", exc_info=True)
        await query.answer(f"Error: {str(e)[:50]}")


async def handle_recurring_confirm_delete(query, user, post_id: int, context=None):
    """Actually delete the recurring post"""
    try:
        posts = Database.get_user_recurring_posts(user.id)
        post = next((p for p in posts if p['id'] == post_id), None)
        
        if not post:
            await query.answer("Post not found")
            return
        
        if context and context.application.bot_data.get('scheduler'):
            try:
                scheduler = context.application.bot_data['scheduler']
                await scheduler.cancel_post_job(post_id)
            except Exception as e:
                logger.warning(f"Could not cancel job for post {post_id}: {e}")

        success = Database.delete_post(post_id, user.id)
        
        if success:
            # The row is only marked deleted: its media file stays until the daily
            # purge, which also keeps files that another post still uses
            await query.answer("Recurring post deleted!")
            await show_recurring_posts_menu(query, user)
        else:
            await query.answer("Failed to delete post")
        
    except Exception as e:
        logger.error(f"Error in handle_recurring_confirm_delete: {e}", exc_info=True)
        await query.answer(f"Error: {str(e)[:50]}")


async def handle_recurring_back_to_post(query, user, post_id: int):
    """Go back to viewing a specific recurring post"""
    try:
        posts = Database.get_user_recurring_posts(user.id)
        post = next((p for p in posts if p['id'] == post_id), None)
        
        if not post:
            await query.answer("Post not found")
            await show_recurring_posts_menu(query, user)
            return
        
        Database.update_user_session(user.id, BotStates.IDLE)
        await show_recurring_post_detail(query, user, post, 0, 1)
        
    except Exception as e:
        logger.error(f"Error in handle_recurring_back_to_post: {e}", exc_info=True)
        await query.answer(f"Error: {str(e)[:50]}")


async def handle_recurring_caption_input(update: Update, user, text: str, session_data: dict):
    """Handle caption input for recurring post editing"""
    import json
    
    post_id = session_data.get('editing_recurring_id')
    
    if not post_id:
        return False
    
    if text.lower() == 'skip':
        new_caption = None
        caption_entities_json = None
    else:
        too_long = caption_length_error(text)
        if too_long:
            await update.message.reply_text(too_long, parse_mode='HTML')
            return True
        new_caption = text
        caption_entities = update.message.entities
        caption_entities_json = None
        if caption_entities:
            caption_entities_json = json.dumps([
                {'type': e.type, 'offset': e.offset, 'length': e.length, 
                 'url': e.url, 'user': e.user.id if e.user else None, 'language': e.language,
                     'custom_emoji_id': e.custom_emoji_id}
                for e in caption_entities
            ])
    
    success = Database.update_post_description(post_id, new_caption, caption_entities_json, user_id=user.id)

    if success:
        Database.update_user_session(user.id, BotStates.IDLE)
        
        keyboard = [[InlineKeyboardButton("🔙 Back to Post", callback_data=f"recur_back_{post_id}")]]
        reply_markup = InlineKeyboardMarkup(keyboard)
        
        await update.message.reply_text(
            f"✅ <b>Caption Updated!</b>\n\n"
            f"Recurring post #{post_id} caption has been changed.",
            reply_markup=reply_markup,
            parse_mode='HTML'
        )
    else:
        await update.message.reply_text("❌ Failed to update caption. Please try again.")
    
    return True


async def handle_recurring_end_date_input(update: Update, user, text: str, session_data: dict):
    """Handle end date input for recurring post editing"""
    from datetime import datetime
    
    post_id = session_data.get('editing_recurring_id')
    
    if not post_id:
        return False
    
    date_str = text.strip()
    
    date_formats = [
        "%Y-%m-%d %H:%M",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d",
        "%m/%d/%Y %H:%M",
        "%d.%m.%Y %H:%M"
    ]
    
    end_date = None
    for fmt in date_formats:
        try:
            end_date = datetime.strptime(date_str, fmt)
            break
        except ValueError:
            continue
    
    if not end_date:
        await update.message.reply_text(
            "❌ Invalid date format. Please use:\n\n"
            "<code>YYYY-MM-DD HH:MM</code>\n\n"
            "Example: <code>2026-02-15 18:00</code>",
            parse_mode='HTML'
        )
        return True
    
    kyiv_tz = get_kyiv_timezone()
    end_date = kyiv_tz.localize(end_date)
    
    current_time = get_current_kyiv_time()
    if end_date <= current_time:
        await update.message.reply_text(
            f"❌ End date must be in the future.\n\n"
            f"Current time: {current_time.strftime('%Y-%m-%d %H:%M')} (Kyiv)",
            parse_mode='HTML'
        )
        return True
    
    post = Database.get_post_by_id(post_id)
    next_run = post['scheduled_time'] if post and post['user_id'] == user.id else None
    notice = end_before_start_notice(end_date, next_run, what="next post")
    if notice:
        await update.message.reply_text(f"{notice}\n\nPlease enter a later end date:")
        return True
    
    success = Database.update_recurring_post_end_condition(post_id, None, end_date, user_id=user.id)
    
    if success:
        Database.update_user_session(user.id, BotStates.IDLE)
        
        keyboard = [[InlineKeyboardButton("🔙 Back to Post", callback_data=f"recur_back_{post_id}")]]
        reply_markup = InlineKeyboardMarkup(keyboard)
        
        await update.message.reply_text(
            f"✅ <b>End Date Updated!</b>\n\n"
            f"Recurring post #{post_id} will now end on:\n"
            f"<b>{end_date.strftime('%Y-%m-%d %H:%M')}</b> (Kyiv time)",
            reply_markup=reply_markup,
            parse_mode='HTML'
        )
    else:
        await update.message.reply_text("❌ Failed to update end date. Please try again.")
    
    return True


# The handler modules call one another in cycles, so imports from sibling
# handler modules come last: when they run, everything above is defined.
from .scheduling import get_shared_scheduler, next_free_slot
