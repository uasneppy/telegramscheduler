"""Auto-split from the former bot/handlers.py - see __init__.py."""

import asyncio
import html
import os
from datetime import datetime

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from ..database import Database
from ..utils import get_kyiv_timezone, get_media_icon
from ..states import BotStates
from .common import BOT_STARTED_AT, logger


def build_main_menu(user):
    """Build the main menu as a live dashboard: (message, reply_markup).

    Shared by /start and every "back to menu" navigation so both stay in sync.
    """
    stats = Database.get_dashboard_stats(user.id)

    # First run: no channels yet - show guided onboarding instead of the menu
    if stats['channels'] == 0:
        keyboard = [
            [InlineKeyboardButton("➕ Add my first channel", callback_data="channels_add")],
            [InlineKeyboardButton("❓ Help", callback_data="main_help")]
        ]
        message = (
            f"👋 <b>Welcome,</b> {html.escape(user.first_name or 'there')}!\n\n"
            "I schedule posts to your Telegram channels - bulk uploads, "
            "captions, albums, recurring posts and more.\n\n"
            "<b>Let's set up your first channel:</b>\n\n"
            "<b>1.</b> Add this bot as an <b>administrator</b> to your channel "
            "(with permission to post)\n"
            "<b>2.</b> Tap the button below\n"
            "<b>3.</b> Forward me any post from the channel - or send its "
            "<code>@name</code> / <code>-100...</code> ID\n\n"
            "I'll verify you're an admin and send a quick self-deleting "
            "test post to confirm everything works."
        )
        return message, InlineKeyboardMarkup(keyboard)

    # Dashboard summary line(s)
    summary = (
        f"📺 <b>{stats['channels']}</b> channels · "
        f"📥 <b>{stats['queued']}</b> queued · "
        f"📅 <b>{stats['scheduled']}</b> scheduled"
    )
    if stats['next_post']:
        np = stats['next_post']
        summary += (f"\n⏭ Next post: <b>{np['time'].strftime('%d.%m %H:%M')}</b> → "
                    f"{html.escape(np['channel_name'])}")

    keyboard = [
        [InlineKeyboardButton("📤 Bulk upload", callback_data="main_mode1"),
         InlineKeyboardButton("📝 With captions", callback_data="main_mode2")],
        [InlineKeyboardButton("🎯 Guided captioning", callback_data="main_mode3"),
         InlineKeyboardButton("📦 Batches", callback_data="main_multibatch")],
        [InlineKeyboardButton("🔄 Recurring posts", callback_data="main_recurring"),
         InlineKeyboardButton("♻️ Manage recurring", callback_data="recurring_manage_menu")],
    ]
    # Alert rows appear only when there is something to act on
    if stats['failed']:
        keyboard.append([InlineKeyboardButton(
            f"⚠️ {stats['failed']} failed - review & retry", callback_data="main_retry")])
    if stats['overdue']:
        keyboard.append([InlineKeyboardButton(
            f"⏰ {stats['overdue']} overdue - manage", callback_data="main_overdue")])
    keyboard.extend([
        [InlineKeyboardButton("👁 Preview", callback_data="main_preview"),
         InlineKeyboardButton("📅 Calendar", callback_data="main_calendar")],
        [InlineKeyboardButton("✏️ Edit posts", callback_data="main_editposts"),
         InlineKeyboardButton("🔁 Reschedule all", callback_data="main_reschedule")],
        [InlineKeyboardButton("🔀 Shuffle scheduled", callback_data="shuffle_scheduled")],
        [InlineKeyboardButton("📺 Channels", callback_data="main_channels"),
         InlineKeyboardButton("📊 Statistics", callback_data="main_stats")],
        [InlineKeyboardButton("⚙️ Settings", callback_data="main_settings"),
         InlineKeyboardButton("❓ Help", callback_data="main_help")],
    ])

    message = (
        f"👋 <b>Hi,</b> {html.escape(user.first_name or 'there')}!\n\n"
        f"{summary}\n\n"
        "Choose an action:"
    )
    return message, InlineKeyboardMarkup(keyboard)

async def status_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /status - operational health overview."""
    import shutil
    from config import DATA_DIR, DATABASE_PATH, MAX_USER_STORAGE_MB
    from bot.utils import get_user_disk_usage

    user = update.effective_user

    uptime = datetime.now() - BOT_STARTED_AT
    days, rem = divmod(int(uptime.total_seconds()), 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    uptime_str = (f"{days}d " if days else "") + f"{hours}h {minutes:02d}m"

    scheduler = get_shared_scheduler(context)
    job_count = scheduler.get_scheduled_jobs_count() if scheduler else "unavailable"

    try:
        db_size_mb = os.path.getsize(DATABASE_PATH) / (1024 * 1024)
        db_size_str = f"{db_size_mb:.1f} MB"
    except OSError:
        db_size_str = "unknown"

    try:
        disk = shutil.disk_usage(DATA_DIR)
        disk_str = f"{disk.free / (1024**3):.1f} GB free of {disk.total / (1024**3):.1f} GB"
    except OSError:
        disk_str = "unknown"

    my_usage_mb = get_user_disk_usage(user.id) / (1024 * 1024)
    quota_str = f"{my_usage_mb:.0f} MB" + (f" of {MAX_USER_STORAGE_MB} MB" if MAX_USER_STORAGE_MB else " (no quota)")

    stats = await asyncio.to_thread(Database.get_dashboard_stats, user.id)

    await update.message.reply_text(
        f"🩺 <b>Bot Status</b>\n\n"
        f"<b>Uptime:</b> {uptime_str}\n"
        f"<b>Scheduler jobs:</b> {job_count}\n"
        f"<b>Database:</b> {db_size_str}\n"
        f"<b>Disk:</b> {disk_str}\n"
        f"<b>Your media storage:</b> {quota_str}\n\n"
        f"<b>Your posts:</b> {stats['queued']} queued · {stats['scheduled']} scheduled · "
        f"{stats['failed']} failed · {stats['overdue']} overdue",
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Menu", callback_data="back_to_main")]]),
        parse_mode='HTML'
    )

async def start_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /start command"""
    if not update or not update.effective_user or not update.message:
        logger.error("Invalid update in start_handler")
        return

    user = update.effective_user

    message, reply_markup = build_main_menu(user)
    await update.message.reply_text(message, reply_markup=reply_markup, parse_mode='HTML')

    # Reset user session
    Database.update_user_session(user.id, BotStates.IDLE)

async def help_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /help command"""
    # Create inline keyboard with options
    keyboard = [
        [InlineKeyboardButton("📸 Bulk Upload Help", callback_data="help_mode1"),
         InlineKeyboardButton("📝 Upload-with-Captions Help", callback_data="help_mode2")],
        [InlineKeyboardButton("🔄 Recurring Help", callback_data="help_recurring"),
         InlineKeyboardButton("📺 Channels Help", callback_data="help_channels")],
        [InlineKeyboardButton("🔧 Management Help", callback_data="help_management"),
         InlineKeyboardButton("📊 Batches Help", callback_data="help_batches")],
        [InlineKeyboardButton("📅 View Scheduled Posts", callback_data="help_scheduled_posts")],
        [InlineKeyboardButton("🔙 Back to Menu", callback_data="back_to_main")]
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)

    # /web is listed only when the board is running (main.post_init fills bot_data["web_runner"])
    web_line = "• <code>/web</code> - Open the web board\n" if context.application.bot_data.get("web_runner") else ""

    help_text = f"""
❓ <b>Help &amp; Commands</b>

<b>🎯 Quick Start:</b>
1. Add a channel using 📺 Manage Channels
2. Choose your upload mode (bulk, with captions, or recurring)
3. Upload your media files (photos, videos, audio, documents)
4. Schedule them with flexible timing options

<b>📱 Core Commands:</b>
• <code>/start</code> - Main menu with all options
• <code>/mode1</code> - Bulk media upload (auto descriptions)
• <code>/mode2</code> - Individual media upload (custom descriptions)
• <code>/recurring</code> - Single post recurring scheduler
• <code>/schedule</code> - Schedule uploaded media
• <code>/channels</code> - Manage multiple channels
• <code>/stats</code> - Detailed statistics &amp; post management

<b>🔧 Management Commands:</b>
• <code>/multibatch</code> - Advanced multi-channel batch system
• <code>/bulkedit</code> - Redistribute scheduled posts evenly across time range
• <code>/retry</code> - Retry failed posts (individual/bulk/by channel)
• <code>/recover_captions</code> - Info about caption recovery (list posts missing captions)
• <code>/recover_interactive</code> - Interactive caption recovery with manual input
• <code>/delete_all_captions</code> - Remove all captions from all your posts
• <code>/edit_captions</code> - Edit captions for scheduled posts one by one
• <code>/clearqueue</code> - Clear pending (unscheduled) posts
• <code>/clearscheduled</code> - Clear scheduled posts
{web_line}• <code>/reset</code> - Clear all user data
• <code>/cancel</code> - Leave the current step (queued posts are kept)
• <code>/help</code> - This comprehensive help

<b>🕐 Scheduling Options:</b>
• Immediate posting
• Hourly intervals (10 AM - 8 PM Kyiv time)
• Custom date/time with intervals
• Recurring posts (daily, weekly, custom)
• Multi-channel batch scheduling

<b>📱 Supported Media:</b>
Photos 📸, Videos 🎥, Audio 🎵, GIFs 🎬, Documents 📄

Choose a topic for detailed help:
"""
    
    await update.message.reply_text(help_text, reply_markup=reply_markup, parse_mode='HTML')

async def stats_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /stats command - show user statistics (same as View Statistics button)"""
    user = update.effective_user
    stats = await asyncio.to_thread(Database.get_user_stats, user.id)
    
    # Get user channels for channel-specific buttons
    channels = Database.get_user_channels(user.id)
    
    keyboard = []
    
    # Add channel-specific buttons if channels exist
    if channels:
        keyboard.append([InlineKeyboardButton("📺 View Channel Details", callback_data="stats_channels")])
    
    keyboard.extend([
        [InlineKeyboardButton("🔄 Refresh Stats", callback_data="main_stats")],
        [InlineKeyboardButton("🔙 Back to Menu", callback_data="back_to_main")]
    ])
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    # Format post statistics
    post_stats = stats['posts']
    queued = post_stats.get('queued', 0)
    scheduled = post_stats.get('scheduled', 0)
    posted = post_stats.get('posted', 0)
    failed = post_stats.get('failed', 0)
    
    # Build compact channel breakdown
    channel_breakdown = {}
    for row in stats['channel_details']:
        channel_name, channel_id, status, mode, count = row
        channel_key = f"{channel_name}"
        
        if channel_key not in channel_breakdown:
            channel_breakdown[channel_key] = {'total': 0, 'scheduled': 0}
        
        channel_breakdown[channel_key]['total'] += count
        if status == 'scheduled':
            channel_breakdown[channel_key]['scheduled'] += count
    
    # Build channel summary (compact)
    channel_summary = ""
    if channel_breakdown:
        channel_summary = "\n📺 Channels:\n"
        for channel, data in channel_breakdown.items():
            channel_summary += f"• {channel}: {data['total']} posts ({data['scheduled']} scheduled)\n"
    
    # Build next posts preview (compact - only first 2)
    next_posts_text = ""
    if stats['next_posts']:
        next_posts_text = "\n⏰ Next Posts:\n"
        for post in stats['next_posts'][:2]:
            scheduled_time, channel_name, channel_id, media_type = post
            try:
                from datetime import datetime
                dt = datetime.fromisoformat(scheduled_time)
                time_str = dt.strftime("%m/%d %H:%M")
                media_icon = {'photo': '📸', 'video': '🎥', 'audio': '🎵', 'animation': '🎬', 'document': '📄', 'text': '📝'}.get(media_type, '📁')
                channel_display = channel_name if channel_name != 'Unknown Channel' else channel_id
                next_posts_text += f"• {time_str} - {media_icon} {channel_display}\n"
            except (ValueError, TypeError, AttributeError):
                next_posts_text += f"• {scheduled_time} - {media_type} {channel_name or channel_id}\n"
    
    # Build message without any markdown formatting to avoid parsing errors
    message = "📊 Statistics Summary\n\n"
    message += "📈 Posts Overview:\n"
    message += f"• Queued: {queued} | Scheduled: {scheduled}\n"
    message += f"• Posted: {posted} | Failed: {failed}\n"
    
    # Add channel summary if available (without markdown)
    if channel_summary:
        clean_summary = channel_summary.strip()
        if clean_summary:
            message += f"\n{clean_summary}\n"
    
    # Add next posts if available (without markdown)
    if next_posts_text:
        clean_next_posts = next_posts_text.strip()
        if clean_next_posts:
            message += f"\n{clean_next_posts}\n"
    
    # Add current mode (without markdown)
    message += f"\n💡 Current Mode: {stats['current_mode']}"

    await update.message.reply_text(message, reply_markup=reply_markup)

async def handle_main_menu_callback(query, user, data):
    """Handle main menu button callbacks"""
    action = data.replace("main_", "")
    
    # Handle "main_menu" specifically - return to main menu
    if action == "menu":
        logger.info(f"Processing main_menu (from handle_main_menu_callback) for user {user.id}")
        Database.update_user_session(user.id, BotStates.IDLE)
        await show_main_menu(query, user)
        return
    
    if action == "mode1":
        # Check if user has channels configured
        channels = Database.get_user_channels(user.id)
        
        if not channels:
            await query.edit_message_text(
                "❌ <b>No channels configured!</b>\n\n"
                "Please add a channel first before uploading.",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("➕ Add a channel", callback_data="channels_add")],
                    [InlineKeyboardButton("🏠 Menu", callback_data="back_to_main")]
                ]),
                parse_mode='HTML'
            )
            return
        
        # Always ask user to select a channel
        await prompt_channel_selection_for_mode_inline(query, user.id, channels, mode=1)
        
    elif action == "mode2":
        # Check if user has channels configured
        channels = Database.get_user_channels(user.id)
        
        if not channels:
            await query.edit_message_text(
                "❌ <b>No channels configured!</b>\n\n"
                "Please add a channel first before uploading.",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("➕ Add a channel", callback_data="channels_add")],
                    [InlineKeyboardButton("🏠 Menu", callback_data="back_to_main")]
                ]),
                parse_mode='HTML'
            )
            return
        
        # Always ask user to select a channel
        await prompt_channel_selection_for_mode_inline(query, user.id, channels, mode=2)
    
    elif action == "mode3":
        # Check if user has channels configured
        channels = Database.get_user_channels(user.id)
        
        if not channels:
            await query.edit_message_text(
                "❌ <b>No channels configured!</b>\n\n"
                "Please add a channel first before uploading.",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("➕ Add a channel", callback_data="channels_add")],
                    [InlineKeyboardButton("🏠 Menu", callback_data="back_to_main")]
                ]),
                parse_mode='HTML'
            )
            return
        
        # Always ask user to select a channel
        await prompt_channel_selection_for_mode_inline(query, user.id, channels, mode=3)
        
    elif action == "channels":
        # Show channels management
        await channels_handler_inline(query, user)
        
    elif action == "stats":
        # Show statistics
        await stats_handler_inline(query, user)
        
    elif action == "reschedule":
        # Show reschedule options
        await handle_reschedule_callback(query, user)
        
    elif action == "help":
        # Show help
        await help_handler_inline(query, user)
        
    elif action == "recurring":
        # Start Recurring Mode
        await recurring_mode_handler(query, user)
        
    elif action == "calendar":
        # Show calendar view
        await calendar_view_handler(query, user)
        
    elif action == "overdue":
        # Show overdue posts management
        await handle_main_overdue_callback(query, user)
    
    elif action == "preview":
        # Show post previews
        await main_preview_handler(query, user)
    
    elif action == "editposts":
        # Show edit posts menu
        await show_editposts_menu(query, user)

    elif action == "multibatch":
        # Multi-channel batch scheduler
        await show_multibatch_menu(query, user)

    elif action == "retry":
        # Failed posts recovery (dashboard alert button / digest link)
        message, reply_markup = build_retry_menu(user)
        await query.edit_message_text(message, reply_markup=reply_markup, parse_mode='HTML')

    elif action == "settings":
        message, reply_markup = build_settings_view(user)
        await query.edit_message_text(message, reply_markup=reply_markup, parse_mode='HTML')

async def stats_handler_inline(query, user):
    """Handle inline statistics display"""
    stats = await asyncio.to_thread(Database.get_user_stats, user.id)
    
    # Get user channels for channel-specific buttons
    channels = Database.get_user_channels(user.id)
    
    keyboard = []
    
    # Add channel-specific buttons if channels exist
    if channels:
        keyboard.append([InlineKeyboardButton("📺 View Channel Details", callback_data="stats_channels")])
    
    keyboard.extend([
        [InlineKeyboardButton("🔄 Refresh Stats", callback_data="main_stats")],
        [InlineKeyboardButton("🔙 Back to Menu", callback_data="back_to_main")]
    ])
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    # Format post statistics
    post_stats = stats['posts']
    queued = post_stats.get('queued', 0)
    scheduled = post_stats.get('scheduled', 0)
    posted = post_stats.get('posted', 0)
    failed = post_stats.get('failed', 0)
    
    # Build compact channel breakdown
    channel_breakdown = {}
    for row in stats['channel_details']:
        channel_name, channel_id, status, mode, count = row
        channel_key = f"{channel_name}"
        
        if channel_key not in channel_breakdown:
            channel_breakdown[channel_key] = {'total': 0, 'scheduled': 0}
        
        channel_breakdown[channel_key]['total'] += count
        if status == 'scheduled':
            channel_breakdown[channel_key]['scheduled'] += count
    
    # Build channel summary (compact)
    channel_summary = ""
    if channel_breakdown:
        channel_summary = "\n📺 Channels:\n"
        for channel, data in channel_breakdown.items():
            channel_summary += f"• {channel}: {data['total']} posts ({data['scheduled']} scheduled)\n"
    
    # Build next posts preview (compact - only first 2)
    next_posts_text = ""
    if stats['next_posts']:
        next_posts_text = "\n⏰ Next Posts:\n"
        for post in stats['next_posts'][:2]:
            scheduled_time, channel_name, channel_id, media_type = post
            try:
                from datetime import datetime
                dt = datetime.fromisoformat(scheduled_time)
                time_str = dt.strftime("%m/%d %H:%M")
                media_icon = {'photo': '📸', 'video': '🎥', 'audio': '🎵', 'animation': '🎬', 'document': '📄', 'text': '📝'}.get(media_type, '📁')
                channel_display = channel_name if channel_name != 'Unknown Channel' else channel_id
                next_posts_text += f"• {time_str} - {media_icon} {channel_display}\n"
            except (ValueError, TypeError, AttributeError):
                next_posts_text += f"• {scheduled_time} - {media_type} {channel_name or channel_id}\n"
    
    # Build message without any markdown formatting to avoid parsing errors
    message = "📊 Statistics Summary\n\n"
    message += "📈 Posts Overview:\n"
    message += f"• Queued: {queued} | Scheduled: {scheduled}\n"
    message += f"• Posted: {posted} | Failed: {failed}\n"
    message += f"• Total: {stats['total_posts']}\n"
    
    # Add channel summary if available (without markdown)
    if channel_summary:
        clean_summary = channel_summary.strip()
        if clean_summary:
            message += f"\n{clean_summary}\n"
    
    # Add next posts if available (without markdown)
    if next_posts_text:
        clean_next_posts = next_posts_text.strip()
        if clean_next_posts:
            message += f"\n{clean_next_posts}\n"
    
    # Add mode information (without markdown)
    message += f"\n🔄 Mode: {stats['current_mode'].replace('_', ' ').title()}\n"
    message += f"🔄 Recurring: {stats['recurring_count']}\n"
    message += f"📦 Batches: {stats['batches_count']}"
    
    await query.edit_message_text(message, reply_markup=reply_markup)

async def help_handler_inline(query, user):
    """Handle inline help display"""
    keyboard = [
        [InlineKeyboardButton("📸 Bulk Upload Help", callback_data="help_mode1")],
        [InlineKeyboardButton("📝 Upload-with-Captions Help", callback_data="help_mode2")],
        [InlineKeyboardButton("📺 Channels Help", callback_data="help_channels")],
        [InlineKeyboardButton("🔄 Recurring Help", callback_data="help_recurring")],
        [InlineKeyboardButton("📅 View Scheduled Posts", callback_data="help_scheduled_posts")],
        [InlineKeyboardButton("🔙 Back to Menu", callback_data="back_to_main")]
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    message = """
❓ <b>Help &amp; Commands</b>

<b>🎯 Quick Start:</b>
1. Add a channel using 📺 Manage Channels
2. Choose Mode 1 (bulk) or Mode 2 (individual)
3. Upload your photos
4. Schedule them automatically

<b>📱 Commands:</b>
• <code>/start</code> - Main menu
• <code>/mode1</code> - Bulk photo upload
• <code>/mode2</code> - Individual photo upload
• <code>/schedule</code> - Schedule uploaded photos
• <code>/channels</code> - Manage channels
• <code>/stats</code> - View statistics
• <code>/reset</code> - Clear all data
• <code>/cancel</code> - Leave the current step (queued posts are kept)
• <code>/help</code> - Show help

Choose a topic for detailed help:
"""
    
    await query.edit_message_text(message, reply_markup=reply_markup, parse_mode='HTML')

async def show_main_menu(query, user):
    """Show the main menu (live dashboard)"""
    message, reply_markup = build_main_menu(user)

    try:
        await query.edit_message_text(message, reply_markup=reply_markup, parse_mode='HTML')
        logger.info(f"Main menu successfully displayed for user {user.id}")
    except Exception as e:
        logger.error(f"Failed to edit message in show_main_menu for user {user.id}: {e}")
        # Try sending a new message instead
        try:
            await query.message.reply_text(message, reply_markup=reply_markup, parse_mode='HTML')
            logger.info(f"Sent new main menu message for user {user.id}")
        except Exception as e2:
            logger.error(f"Failed to send new message in show_main_menu for user {user.id}: {e2}")
            raise e2


async def help_delete_post_handler(query, user, channel_id, page: int = 0):
    """Display paginated scheduled posts for deletion"""
    # SECURITY CHECK: Verify user owns the channel before showing posts
    if not Database.user_has_channel(user.id, channel_id):
        logger.error(
            f"Security violation: User {user.id} attempted to access delete menu for channel {channel_id} they don't own"
        )
        await query.edit_message_text(
            "❌ <b>Security Error</b>\n\nYou don't have access to this channel.",
            parse_mode='HTML'
        )
        return

    scheduled_posts = Database.get_scheduled_posts_for_channel(user.id, channel_id)

    if not scheduled_posts:
        keyboard = [
            [InlineKeyboardButton("🔙 Back to Channel", callback_data=f"help_channel_posts_{channel_id}")],
            [InlineKeyboardButton("🏠 Back to Help", callback_data="main_help")]
        ]
        message = (
            "📅 <b>No Scheduled Posts</b>\n\n"
            "There are no scheduled posts to delete for this channel."
        )
        await query.edit_message_text(
            message,
            reply_markup=InlineKeyboardMarkup(keyboard),
            parse_mode='HTML'
        )
        return

    kyiv_tz = get_kyiv_timezone()

    def sort_key(post):
        dt = post.get('scheduled_time')
        if not dt:
            return float('inf')
        if dt.tzinfo is None:
            dt = kyiv_tz.localize(dt)
        else:
            dt = dt.astimezone(kyiv_tz)
        return dt.timestamp()

    scheduled_posts.sort(key=sort_key)

    page_size = 5
    total_pages = (len(scheduled_posts) + page_size - 1) // page_size
    page = max(0, min(page, max(total_pages - 1, 0)))
    start_index = page * page_size
    end_index = start_index + page_size
    page_posts = scheduled_posts[start_index:end_index]

    channels = Database.get_user_channels(user.id)
    channel_info = next((ch for ch in channels if ch['channel_id'] == channel_id), {})
    channel_name = html.escape(channel_info.get('channel_name', channel_id))

    keyboard = []
    for post in page_posts:
        scheduled_time = post.get('scheduled_time')
        if scheduled_time:
            if scheduled_time.tzinfo is None:
                scheduled_time = kyiv_tz.localize(scheduled_time)
            else:
                scheduled_time = scheduled_time.astimezone(kyiv_tz)
            time_str = scheduled_time.strftime("%b %d %H:%M")
        else:
            time_str = "Not scheduled"

        media_icon = get_media_icon(post.get('media_type'))
        button_text = f"{media_icon} #{post['id']} • {time_str}"
        keyboard.append([
            InlineKeyboardButton(button_text, callback_data=f"help_delete_confirm|{channel_id}|{post['id']}")
        ])

    nav_row = []
    if page > 0:
        nav_row.append(InlineKeyboardButton("⬅️ Previous", callback_data=f"help_delete_post|{channel_id}|{page - 1}"))
    if page < total_pages - 1:
        nav_row.append(InlineKeyboardButton("➡️ Next", callback_data=f"help_delete_post|{channel_id}|{page + 1}"))
    if nav_row:
        keyboard.append(nav_row)

    keyboard.append([InlineKeyboardButton("🔙 Back to Channel", callback_data=f"help_channel_posts_{channel_id}")])
    keyboard.append([InlineKeyboardButton("🏠 Back to Help", callback_data="main_help")])

    message = (
        "🗑 <b>Delete Scheduled Post</b>\n\n"
        f"<b>Channel:</b> {channel_name}\n"
        f"<b>Scheduled Posts:</b> {len(scheduled_posts)}\n"
        f"<b>Page:</b> {page + 1}/{total_pages}\n\n"
        "Select a post to delete. This will remove the scheduled post and its media file."
    )

    await query.edit_message_text(message, reply_markup=InlineKeyboardMarkup(keyboard), parse_mode='HTML')


async def help_delete_post_confirm(query, user, channel_id, post_id: int):
    """Confirm deletion of a scheduled post"""
    post = Database.get_post_by_id(post_id)

    if not post or post['user_id'] != user.id or post.get('channel_id') != channel_id or not post.get('scheduled_time'):
        await query.edit_message_text(
            "❌ <b>Post Not Found</b>\n\nThe scheduled post could not be found. It may have already been deleted.",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🔙 Back", callback_data=f"help_delete_post|{channel_id}|0")]
            ]),
            parse_mode='HTML'
        )
        return

    kyiv_tz = get_kyiv_timezone()
    scheduled_time = post.get('scheduled_time')
    if scheduled_time:
        if scheduled_time.tzinfo is None:
            scheduled_time = kyiv_tz.localize(scheduled_time)
        else:
            scheduled_time = scheduled_time.astimezone(kyiv_tz)
        scheduled_str = scheduled_time.strftime("%Y-%m-%d %H:%M Kyiv")
    else:
        scheduled_str = "Not scheduled"

    description = html.escape(post.get('description') or 'No description')

    channels = Database.get_user_channels(user.id)
    channel_info = next((ch for ch in channels if ch['channel_id'] == channel_id), {})
    channel_name = html.escape(channel_info.get('channel_name', channel_id))

    media_icon = get_media_icon(post.get('media_type'))

    message = (
        "🗑 <b>Confirm Deletion</b>\n\n"
        f"Are you sure you want to delete scheduled post #{post_id}?\n\n"
        f"<b>Channel:</b> {channel_name}\n"
        f"<b>Scheduled:</b> {scheduled_str}\n"
        f"<b>Type:</b> {media_icon}\n\n"
        "<b>Caption:</b>\n"
        f"{description}\n\n"
        "This action permanently removes the post and its media file from the schedule."
    )

    keyboard = [
        [InlineKeyboardButton("✅ Yes, Delete", callback_data=f"help_delete_execute|{channel_id}|{post_id}")],
        [InlineKeyboardButton("🔙 Back", callback_data=f"help_delete_post|{channel_id}|0")]
    ]

    await query.edit_message_text(message, reply_markup=InlineKeyboardMarkup(keyboard), parse_mode='HTML')


async def help_delete_post_execute(query, user, channel_id, post_id: int):
    """Execute deletion of a scheduled post"""
    post = Database.get_post_by_id(post_id)

    if not post or post['user_id'] != user.id or post.get('channel_id') != channel_id or not post.get('scheduled_time'):
        await query.edit_message_text(
            "❌ <b>Delete Failed</b>\n\nThe post could not be deleted because it was not found.",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🔙 Back", callback_data=f"help_delete_post|{channel_id}|0")]
            ]),
            parse_mode='HTML'
        )
        return

    scheduler = None
    try:
        bot = query.get_bot()
        if bot and bot.application and bot.application.bot_data:
            scheduler = bot.application.bot_data.get('scheduler')
    except AttributeError:
        scheduler = None

    if scheduler:
        try:
            await scheduler.cancel_post_job(post_id)
        except Exception as e:
            logger.error(f"Error cancelling scheduler job for post {post_id}: {e}")

    deleted = Database.delete_scheduled_post(user.id, post_id)

    if deleted:
        try:
            await query.answer("Post deleted", show_alert=False)
        except Exception:
            pass

        await help_delete_post_handler(query, user, channel_id, page=0)
    else:
        await query.edit_message_text(
            "❌ <b>Delete Failed</b>\n\nAn unexpected error occurred while deleting the post.",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🔙 Back", callback_data=f"help_delete_post|{channel_id}|0")]
            ]),
            parse_mode='HTML'
        )


async def handle_help_callback(query, user, data):
    """Handle help topic callbacks"""
    topic = data.replace("help_", "")

    if topic.startswith("delete_post|"):
        _, channel_id, page = topic.split("|", 2)
        await help_delete_post_handler(query, user, channel_id, int(page))
        return
    if topic.startswith("delete_confirm|"):
        _, channel_id, post_id = topic.split("|", 2)
        await help_delete_post_confirm(query, user, channel_id, int(post_id))
        return
    if topic.startswith("delete_execute|"):
        _, channel_id, post_id = topic.split("|", 2)
        await help_delete_post_execute(query, user, channel_id, int(post_id))
        return

    if topic == "scheduled_posts":
        await help_scheduled_posts_handler(query, user)
        return
    elif topic.startswith("channel_posts_"):
        channel_id = topic.replace("channel_posts_", "")
        await help_channel_posts_handler(query, user, channel_id)
        return
    
    keyboard = [
        [InlineKeyboardButton("🔙 Back to Help", callback_data="main_help")]
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    if topic == "mode1":
        message = """
📸 <b>Bulk Upload Help</b>

<b>Perfect for:</b> Multiple photos without descriptions

<b>📋 Steps:</b>
1. Use <code>/mode1</code> or click Mode 1 button
2. Send photos one by one (just send, no text)
3. When done, use <code>/schedule</code> command
4. Choose your scheduling options
5. Select target channel

<b>⚡ Features:</b>
• Fast bulk uploading
• Automatic time distribution
• One-click scheduling
• Perfect for photo dumps

<b>💡 Tips:</b>
• Send photos in the order you want them posted
• Use /cancel to stop uploading (photos already received stay queued)
• Maximum file size: 10MB per photo
"""
        
    elif topic == "mode2":
        message = """
📝 <b>Upload with Captions Help</b>

<b>Perfect for:</b> Photos with custom descriptions

<b>📋 Steps:</b>
1. Use <code>/mode2</code> or click Mode 2 button
2. Send a photo
3. Type description for that photo
4. Repeat for more photos
5. Use <code>/finish</code> when done uploading
6. Use <code>/schedule</code> to set posting times

<b>⚡ Features:</b>
• Custom descriptions per photo
• Review each post individually
• Edit descriptions before scheduling
• Perfect for curated content

<b>💡 Tips:</b>
• Descriptions can be any length
• Use /finish before scheduling
• Can mix photos with/without descriptions
"""
        
    elif topic == "channels":
        message = """
📺 <b>Channels Management Help</b>

<b>🔧 Setup:</b>
1. Go to your Telegram channel
2. Add your bot as administrator
3. Give it "Post Messages" permission
4. Use <code>/channels</code> to add the channel

<b>📝 Channel ID Formats:</b>
• <b>Public:</b> @channelname
• <b>Private:</b> -1001234567890 (get from web.telegram.org)

<b>⚙️ Features:</b>
• Multiple channels per user
• Set default channel
• Switch between channels
• Remove unused channels

<b>💡 Tips:</b>
• First channel is auto-set as default
• Bot needs admin rights to post
• Can post to groups too (same setup)
"""
        
    elif topic == "recurring":
        message = """
🔄 <b>Recurring Posts Help</b>

<b>🎯 Two Recurring Modes:</b>
• <b>Bulk recurring:</b> Upload multiple posts, schedule as recurring set
• <b>Individual recurring:</b> <code>/recurring</code> command for single post repeating

<b>📋 How to set up bulk recurring:</b>
1. Upload photos (Mode 1 or 2)
2. Use <code>/schedule</code> command
3. Choose "Recurring Schedule" option
4. Set interval (hours between posts)
5. Set end condition (count or date)

<b>📋 How to set up individual recurring:</b>
1. Use <code>/recurring</code> command
2. Upload one media file with description
3. Choose frequency (daily, weekly, custom)
4. Set end condition

<b>⚙️ Options:</b>
• <b>Interval:</b> 1-168 hours (1 week max)
• <b>End by count:</b> Stop after X posts
• <b>End by date:</b> Stop on specific date
• <b>No end:</b> Continue until manually stopped

<b>💡 Use cases:</b>
• Daily motivational quotes
• Weekly product showcases
• Regular announcements
• Automated content feeds
"""
        
    elif topic == "management":
        message = """
🔧 <b>Management Commands Help</b>

<b>📊 Statistics &amp; Monitoring:</b>
• <code>/stats</code> - Detailed statistics with channel breakdowns
• View queued, scheduled, posted, and failed posts
• Access individual post editing and management

<b>🔄 Post Recovery:</b>
• <code>/retry</code> - Retry failed posts (individual/bulk/by channel)
• Smart retry logic resets failed posts to pending

<b>🗑️ Clearing Commands:</b>
• <code>/clearqueue</code> - Clear pending (unscheduled) posts
• <code>/clearscheduled</code> - Clear scheduled posts (all or by channel)
• <code>/reset</code> - Clear ALL user data (complete reset)

<b>⚙️ Advanced Features:</b>
• Custom date scheduling (YYYY-MM-DD HH:MM format)
• Multi-channel post management
• Timezone-aware scheduling (Kyiv time)
• Failed post automatic detection and recovery

<b>💡 Pro Tips:</b>
• Use <code>/stats</code> regularly to monitor post performance
• <code>/retry</code> is perfect for network failures or API issues
• Clear commands have confirmation dialogs for safety
"""
        
    elif topic == "batches":
        message = """
📊 <b>Batch System Help</b>

<b>🎯 What are batches?</b>
Advanced multi-channel posting system for complex campaigns

<b>📋 How to use <code>/multibatch</code>:</b>
1. Create new batch with name
2. Add posts using Mode 1 or Mode 2 workflows
3. Assign posts to different channels
4. Schedule entire batch with unified timing

<b>⚡ Batch Features:</b>
• Multiple channels in one batch
• Mixed Mode 1 and Mode 2 content
• Independent scheduling per batch
• Batch-wide management and editing

<b>🔧 Batch Management:</b>
• View all batches with post counts
• Edit batch contents before scheduling
• Delete unused batches
• Schedule batches independently

<b>💡 Perfect for:</b>
• Multi-channel marketing campaigns
• Coordinated product launches
• Event announcements across channels
• Complex content distribution strategies

<b>⚙️ Advanced:</b>
• Batches are completely isolated from regular modes
• Can run multiple batches simultaneously
• Each batch maintains its own scheduling queue
"""
    
    await query.edit_message_text(message, reply_markup=reply_markup, parse_mode='HTML')


# The handler modules call one another in cycles, so imports from sibling
# handler modules come last: when they run, everything above is defined.
from .batches import show_multibatch_menu
from .channels import (
    channels_handler_inline, help_channel_posts_handler, prompt_channel_selection_for_mode_inline,
)
from .editing import main_preview_handler, show_editposts_menu
from .misc import build_retry_menu, build_settings_view
from .recurring import recurring_mode_handler
from .scheduling import (
    calendar_view_handler, get_shared_scheduler, handle_main_overdue_callback,
    handle_reschedule_callback, help_scheduled_posts_handler,
)
