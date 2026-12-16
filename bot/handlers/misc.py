"""Auto-split from the former bot/handlers.py - see __init__.py."""


import asyncio
import html

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from ..database import Database
from ..utils import get_current_kyiv_time
from ..states import BotStates
from .common import (
    discard_session_uploads, logger, NOTIFY_MODE_LABELS, post_text_error,
    signature_skip_note,
)


async def handle_delete_post_callback(query, user, post_id: int):
    """Handle delete post callback"""
    
    # Delete the post
    deleted = await delete_post_from_preview(post_id, user.id)
    
    if deleted:
        await query.edit_message_text(
            f"🗑️ <b>Post Deleted</b>\n\n"
            f"Post #{post_id} has been deleted successfully.\n\n"
            f"Use /preview to see your remaining posts.",
            parse_mode='HTML'
        )
    else:
        # Published, being sent, already deleted or not the user's: say which
        await query.answer(stale_post_refusal(user.id, post_id, deleting=True), show_alert=True)

async def handle_text_message(update: Update, context: ContextTypes.DEFAULT_TYPE,
                            user, mode: str, session_data: dict):
    """Handle text messages based on current mode"""
    
    text = update.message.text.strip()
    
    # MODE2_DESCRIPTION is no longer used since we do instant saving with captions
    # However, we need to handle album captions in MODE2_PHOTOS state
    if mode == BotStates.MODE2_PHOTOS and album_upload_in_progress(context):
        # The caption arrived before the album finished downloading
        await handle_early_album_caption(update, context, text)
    elif mode == BotStates.MODE2_PHOTOS and session_data.get('pending_album_post_id'):
        await handle_album_caption_input(update, user, text, session_data)
    elif mode == BotStates.BATCH_MODE2_DESCRIPTION:
        await handle_batch_mode2_description(update, user, text, session_data)
    elif mode == BotStates.RECURRING_DESCRIPTION:
        await handle_recurring_description(update, user, text, session_data)
    elif mode == BotStates.WAITING_BATCH_NAME:
        await handle_batch_name_input(update, user, text, session_data)
    elif mode == BotStates.WAITING_SCHEDULE_INPUT:
        await handle_schedule_input(update, user, text, session_data)
    elif mode == BotStates.WAITING_DATE_INPUT:
        await handle_date_input(update, user, text, session_data, context)
    elif mode == BotStates.WAITING_DESCRIPTION_INPUT:
        await handle_description_input(update, user, text, session_data, context)
    elif mode in [BotStates.WAITING_CHANNEL_ID, BotStates.WAITING_CHANNEL_NAME]:
        await handle_channel_input(update, user, text, session_data)
    elif mode == BotStates.WAITING_CHANNEL_SIGNATURE:
        await handle_channel_signature_input(update, user, text, session_data)
    elif mode == BotStates.WAITING_AUTODELETE_CUSTOM:
        await handle_autodelete_custom_input(update, user, text, session_data)
    elif mode == BotStates.EDIT_PUBLISHED_CAPTION:
        await handle_published_caption_input(update, context, user, text, session_data)
    elif mode == BotStates.WAITING_CHANNEL_SCHEDULE:
        await handle_channel_schedule_input(update, user, text, session_data)
    elif mode == BotStates.WAITING_CHANNEL_BLACKOUTS:
        await handle_channel_blackouts_input(update, user, text, session_data)
    elif mode == BotStates.WAITING_RECURRING_HOURS:
        await handle_recurring_hours_input(update, user, text, session_data)
    elif mode == BotStates.WAITING_RECURRING_COUNT:
        await handle_recurring_count_input(update, user, text, session_data)
    elif mode == BotStates.WAITING_RECURRING_DATE:
        await handle_recurring_date_input(update, user, text, session_data)
    elif mode == BotStates.WAITING_RECURRING_START_TIME:
        handled = await handle_recurring_start_time_input(update, user, text, session_data, context)
        if handled:
            return
    elif mode == BotStates.RECURRING_EDIT_CAPTION:
        handled = await handle_recurring_caption_input(update, user, text, session_data)
        if handled:
            return
    elif mode == BotStates.RECURRING_EDIT_END_DATE:
        handled = await handle_recurring_end_date_input(update, user, text, session_data)
        if handled:
            return
    elif mode == BotStates.WAITING_BULK_EDIT_INPUT:
        await handle_bulk_edit_input(update, user, text, session_data, context)
    elif mode == BotStates.WAITING_BACKUP_NAME:
        await handle_backup_name_input(update, user, text)
    elif mode == BotStates.AWAITING_RESCHEDULE_SETTINGS:
        await handle_reschedule_settings_input(update, user, text, context)
    elif mode == BotStates.WAITING_CAPTION_EDIT:
        await handle_caption_edit_input(update, user, text, session_data)
    elif mode == BotStates.AWAITING_CAPTION_INPUT:
        await handle_new_caption_input(update, user, text, session_data)
    elif mode in [BotStates.EDIT_POST_CAPTION, BotStates.EDIT_POST_SCHEDULE]:
        # Handle comprehensive post editing inputs
        handled = await handle_editposts_input(update, user, session_data, context)
        if not handled:
            await update.message.reply_text(
                "I'm not sure what to do with this message. Use /help for available commands."
            )
    elif mode == BotStates.MODE3_CAPTIONING:
        # Handle Mode 3 caption input
        await handle_mode3_caption_input(update, user, session_data, context)
    elif mode in (BotStates.MODE1_PHOTOS, BotStates.MODE2_PHOTOS):
        # Offer to queue the message as a text post (one tap; nothing is queued yet)
        await offer_text_post(update, user, mode, session_data)
    elif mode == BotStates.WAITING_POST_BUTTONS:
        await handle_buttons_input(update, user, text, session_data)
    else:
        await update.message.reply_text(
            "I'm not sure what to do with this message. Use /help for available commands."
        )

async def handle_individual_post_edit(update: Update, user, text: str, post_id: int, context=None):
    """Handle editing of individual post schedule"""
    # Parse the date/time input (simpler format for individual posts)
    try:
        from datetime import datetime
        from bot.utils import get_kyiv_timezone
        
        # Expected format: YYYY-MM-DD HH:MM
        if len(text.strip()) != 16 or text.count('-') != 2 or text.count(':') != 1:
            await update.message.reply_text(
                "❌ Invalid format. Please use: <code>YYYY-MM-DD HH:MM</code>\n\n"
                "Example: <code>2025-07-25 14:30</code>",
                parse_mode='HTML'
            )
            return
        
        # Parse the datetime
        naive_dt = datetime.strptime(text.strip(), "%Y-%m-%d %H:%M")
        kyiv_tz = get_kyiv_timezone()
        scheduled_dt = kyiv_tz.localize(naive_dt)
        
        # Validate future date
        from bot.utils import get_current_kyiv_time
        current_time = get_current_kyiv_time()
        
        if scheduled_dt <= current_time:
            await update.message.reply_text(
                "❌ The scheduled time must be in the future.\n\n"
                "Please enter a future date and time."
            )
            return
        
        # The time must follow the posting rules of the post's channel
        post = Database.get_post_by_id(post_id)
        rules = Database.get_slot_rules(user.id, post['channel_id'] if post else None)
        problem = rules.explain_outside(scheduled_dt)
        if problem:
            days = "" if rules.weekdays == frozenset(range(7)) else f", {rules.describe_days()}"
            await update.message.reply_text(
                f"❌ <b>Schedule window violation!</b>\n\n"
                f"{html.escape(problem)}.\n"
                f"Posting window: {rules.describe_window()}{days}\n\n"
                f"<b>All schedules must respect your posting rules.</b>\n"
                f"Please use a time within your configured range, or use /schedule to change your defaults.",
                parse_mode='HTML'
            )
            return
        
        # Update the post schedule in database, only while the post is still queued
        if not update_pending_post(user.id, post_id, scheduled_time=scheduled_dt):
            await refuse_stale_edit_input(update.message, user, post_id)
            return
        
        # Update the scheduler
        scheduler = None
        if context and context.application and context.application.bot_data:
            scheduler = context.application.bot_data.get('scheduler')
        
        if scheduler:
            try:
                await scheduler.schedule_posts([post_id], [scheduled_dt])
            except Exception as e:
                logger.error(f"Failed to reschedule post {post_id}: {e}")
        
        # Reset user session before replying, so a failed reply cannot leave the state behind
        Database.update_user_session(user.id, BotStates.IDLE)
        
        # Get post details for confirmation
        conn = Database.get_connection()
        cursor = conn.cursor()
        cursor.execute('''
            SELECT description, channel_id FROM posts 
            WHERE id = ? AND user_id = ?
        ''', (post_id, user.id))
        row = cursor.fetchone()
        conn.close()
        
        if row:
            description, channel_id = row
            
            # Get channel name
            channels = Database.get_user_channels(user.id)
            channel = next((ch for ch in channels if ch['channel_id'] == channel_id), None)
            channel_name = channel['channel_name'] if channel else channel_id
            
            desc_text = description[:50] + "..." if description and len(description) > 50 else description or "No description"
            
            await update.message.reply_text(
                f"✅ <b>Post Updated Successfully!</b>\n\n"
                f"<b>Post #{post_id}:</b> {html.escape(desc_text)}\n"
                f"<b>Channel:</b> {html.escape(channel_name or '')}\n"
                f"<b>New Schedule:</b> {scheduled_dt.strftime('%Y-%m-%d %H:%M')} (Kyiv)\n\n"
                "The post will be published at the new time.",
                parse_mode='HTML'
            )
        else:
            await update.message.reply_text(
                f"✅ Post #{post_id} schedule updated to {scheduled_dt.strftime('%Y-%m-%d %H:%M')} (Kyiv)!"
            )
        
    except ValueError:
        await update.message.reply_text(
            "❌ Invalid date/time format. Please use: <code>YYYY-MM-DD HH:MM</code>\n\n"
            "Example: <code>2025-07-25 14:30</code>",
            parse_mode='HTML'
        )
    except Exception as e:
        logger.error(f"Error updating post schedule: {e}")
        await update.message.reply_text(
            "❌ Error updating post schedule. Please try again."
        )

async def cancel_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /cancel: leave the current step without touching saved posts.

    Queued and scheduled posts (and their jobs) are kept - /clearqueue and
    /clearscheduled are the commands that delete them. Only uploads the
    current step never saved as a post (Guided uploads not yet captioned, a
    recurring upload still waiting for its description) are discarded.
    """
    user = update.effective_user
    mode, session_data = Database.get_user_session(user.id)
    
    if mode == BotStates.IDLE:
        await update.message.reply_text("Nothing to cancel.")
        return
    
    # Reset first so a failed reply can never leave the user stuck in the step
    Database.update_user_session(user.id, BotStates.IDLE)
    discarded = discard_session_uploads(session_data)
    
    discarded_text = ""
    if discarded:
        discarded_text = f"{discarded} unsaved upload{'s' if discarded != 1 else ''} from this step {'were' if discarded != 1 else 'was'} discarded.\n"
    
    await update.message.reply_text(
        "❌ <b>Cancelled</b>\n\n"
        "You're out of the current step.\n"
        f"{discarded_text}"
        "Your queued and scheduled posts were not touched - use /clearqueue or /clearscheduled to remove them.",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("📤 Bulk upload", callback_data="main_mode1"),
             InlineKeyboardButton("📝 With captions", callback_data="main_mode2")],
            [InlineKeyboardButton("🏠 Menu", callback_data="back_to_main")]
        ]),
        parse_mode='HTML'
    )

async def clearqueue_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /clearqueue command - clear all queued posts"""
    user = update.effective_user
    
    # Get count of pending posts
    pending_posts = Database.get_pending_posts(user.id)
    
    if not pending_posts:
        await update.message.reply_text(
            "📭 <b>No queued posts found!</b>\n\n"
            "You don't have any photos waiting to be scheduled.",
            parse_mode='HTML'
        )
        return
    
    # Show confirmation with inline keyboard
    keyboard = [
        [InlineKeyboardButton("✅ Yes, Clear All", callback_data="clearqueue_confirm")],
        [InlineKeyboardButton("❌ No, Keep Them", callback_data="clearqueue_cancel")]
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    await update.message.reply_text(
        f"🗑️ <b>Clear Queue Confirmation</b>\n\n"
        f"You have <b>{len(pending_posts)} photos</b> waiting to be scheduled.\n\n"
        f"⚠️ <b>Are you sure you want to clear all queued posts?</b>\n"
        f"This action cannot be undone!",
        reply_markup=reply_markup,
        parse_mode='HTML'
    )

async def reset_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /reset command - clear all user data"""
    keyboard = [
        [InlineKeyboardButton("⚠️ Yes, Clear Everything", callback_data="reset_confirm")],
        [InlineKeyboardButton("❌ Cancel", callback_data="reset_cancel")]
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    message = """
⚠️ <b>Reset All Data</b>

This will permanently delete:
• All your uploaded photos
• All scheduled posts
• Your channel configurations
• Your scheduling settings
• Your session data

<b>This action cannot be undone!</b>

Are you sure you want to continue?
"""
    
    await update.message.reply_text(message, reply_markup=reply_markup, parse_mode='HTML')

async def handle_reset_callback(query, user):
    """Handle reset confirmation callbacks"""
    if query.data == "reset_confirm":
        # Cancel all scheduled posts first - this will be handled differently
        # We'll clear database posts and let scheduler handle cleanup
        
        # Clear all user data
        await asyncio.to_thread(Database.clear_all_user_data, user.id)
        
        await query.edit_message_text(
            "✅ <b>All your data has been cleared!</b>\n\n"
            "You can start fresh by using /start command.",
            parse_mode='HTML'
        )
        
    elif query.data == "reset_cancel":
        await query.edit_message_text("❌ Reset cancelled. Your data is safe.")

async def handle_clearqueue_callback(query, user, data):
    """Handle clearqueue confirmation callbacks"""
    action = data.replace("clearqueue_", "")
    
    nav = InlineKeyboardMarkup([
        [InlineKeyboardButton("📤 Upload more", callback_data="main_mode1"),
         InlineKeyboardButton("🏠 Menu", callback_data="back_to_main")]
    ])

    if action == "confirm":
        # Clear all queued posts
        cleared_count = await asyncio.to_thread(Database.clear_queued_posts, user.id)

        if cleared_count > 0:
            await query.edit_message_text(
                f"✅ <b>Queue Cleared Successfully!</b>\n\n"
                f"Removed <b>{cleared_count} posts</b> from your queue.",
                reply_markup=nav,
                parse_mode='HTML'
            )
        else:
            await query.edit_message_text(
                "📭 <b>No posts to clear.</b>\n\n"
                "Your queue was already empty.",
                reply_markup=nav,
                parse_mode='HTML'
            )

    elif action == "cancel":
        await query.edit_message_text("❌ Queue clearing cancelled.", reply_markup=nav)

async def handle_description_input(update: Update, user, text: str, session_data: dict, context=None):
    """Handle description input for post editing"""
    
    # Check if we're editing a specific post
    editing_post_id = session_data.get('editing_post_id')
    
    if editing_post_id:
        # Handle individual post description editing
        await handle_individual_post_description_edit(update, user, text, editing_post_id, context)
        return

async def handle_individual_post_description_edit(update: Update, user, text: str, post_id: int, context=None):
    """Handle editing of individual post description"""
    try:
        # Process description input
        new_description = text.strip() if text.strip().lower() != 'skip' else None
        
        too_long = post_text_error(Database.get_post_by_id(post_id), new_description)
        if too_long:
            # Keep waiting for a shorter description
            await update.message.reply_text(too_long, parse_mode='HTML')
            return
        
        # Update the post description in database, only while the post is still queued
        if not update_pending_post(user.id, post_id, description=new_description, caption_entities=None):
            await refuse_stale_edit_input(update.message, user, post_id)
            return
        
        # Reset user session before replying, so a failed reply cannot leave the state behind
        Database.update_user_session(user.id, BotStates.IDLE)
        
        # Get post details for confirmation
        conn = Database.get_connection()
        cursor = conn.cursor()
        cursor.execute('''
            SELECT description, channel_id FROM posts 
            WHERE id = ? AND user_id = ?
        ''', (post_id, user.id))
        row = cursor.fetchone()
        conn.close()
        
        if row:
            description, channel_id = row
            
            # Get channel name
            channels = Database.get_user_channels(user.id)
            channel = next((ch for ch in channels if ch['channel_id'] == channel_id), None)
            channel_name = channel['channel_name'] if channel else channel_id
            
            desc_text = description or 'No description'
            
            await update.message.reply_text(
                f"✅ <b>Post Description Updated Successfully!</b>\n\n"
                f"<b>Post #{post_id}:</b> {html.escape(channel_name)}\n"
                f"<b>New Description:</b> {html.escape(desc_text)}\n\n"
                "The post description has been updated."
                f"{signature_skip_note(user.id, channel_id, description)}",
                parse_mode='HTML'
            )
        else:
            await update.message.reply_text(
                f"✅ Post #{post_id} description updated successfully!"
            )
        
    except Exception as e:
        logger.error(f"Error updating post description: {e}")
        await update.message.reply_text(
            "❌ Error updating post description. Please try again."
        )

async def retry_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /retry command to retry failed posts"""
    user = update.effective_user

    message, reply_markup = build_retry_menu(user)
    await update.message.reply_text(message, reply_markup=reply_markup, parse_mode='HTML')

def build_retry_menu(user):
    """Build the failed-posts recovery menu: (message, reply_markup).

    Shared by the /retry command, the dashboard alert button, and the digest.
    """
    failed_posts = Database.get_failed_posts(user.id)

    if not failed_posts:
        keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Menu", callback_data="back_to_main")]])
        return (
            "✅ <b>No Failed Posts</b>\n\n"
            "You don't have any failed posts to retry.\n"
            "All your posts were published successfully!",
            keyboard
        )

    # Group failed posts by channel for better organization
    posts_by_channel = {}
    channels = Database.get_user_channels(user.id)
    channel_names = {ch['channel_id']: ch['channel_name'] for ch in channels}
    
    for post in failed_posts:
        channel_id = post['channel_id']
        channel_name = channel_names.get(channel_id, f"Channel {channel_id}")
        
        if channel_name not in posts_by_channel:
            posts_by_channel[channel_name] = []
        posts_by_channel[channel_name].append(post)
    
    # Create inline keyboard for retry options
    keyboard = []
    
    # Add individual post retry buttons (limit to 10 most recent)
    post_count = 0
    for channel_name, posts in posts_by_channel.items():
        for post in posts[:5]:  # Limit to 5 posts per channel for keyboard space
            if post_count >= 10:  # Total limit of 10 posts
                break
            
            media_type = post['media_type'].capitalize()
            description_preview = (post['description'][:20] + "...") if post['description'] and len(post['description']) > 20 else (post['description'] or "No description")
            
            button_text = f"🔄 {media_type} - {description_preview}"
            keyboard.append([InlineKeyboardButton(
                button_text, 
                callback_data=f"retry_post_{post['id']}"
            )])
            post_count += 1
        
        if post_count >= 10:
            break
    
    # Add "Retry All" option if there are multiple failed posts
    if len(failed_posts) > 1:
        keyboard.append([InlineKeyboardButton(
            f"🔄 Retry All ({len(failed_posts)} posts)", 
            callback_data="retry_all"
        )])
    
    # Add channel-specific retry options if there are multiple channels
    if len(posts_by_channel) > 1:
        keyboard.append([InlineKeyboardButton("📺 Retry by Channel", callback_data="retry_by_channel")])
    
    keyboard.append([InlineKeyboardButton("❌ Cancel", callback_data="cancel")])
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    # Create summary message
    total_failed = len(failed_posts)
    channels_text = ", ".join(posts_by_channel.keys())
    
    message = f"""
🔄 <b>Failed Posts Recovery</b>

Found <b>{total_failed}</b> failed posts across channels:
{html.escape(channels_text)}

<b>Options:</b>
• <b>Individual:</b> Select specific posts to retry
• <b>Bulk:</b> Retry all failed posts at once
• <b>Channel:</b> Retry all posts from specific channels

<b>What happens when you retry:</b>
• Failed posts are reset to pending status
• They will be rescheduled automatically
• Original scheduling time and descriptions are preserved

Choose an option below:
"""

    return message, reply_markup

async def handle_retry_callback(query, user, data):
    """Handle retry-related callback queries"""
    if data == "retry_all":
        # Retry all failed posts for the user
        failed_posts = Database.get_failed_posts(user.id)
        
        if not failed_posts:
            await query.edit_message_text("✅ No failed posts found to retry.")
            return
        
        success_count = 0
        for post in failed_posts:
            if Database.retry_failed_post(post['id'], user.id):
                success_count += 1

        await query.edit_message_text(
            f"✅ <b>Retry Complete</b>\n\n"
            f"Successfully reset <b>{success_count}</b> failed posts to pending status.\n"
            f"They will be automatically rescheduled and posted.\n\n"
            f"Use /stats to monitor their progress.",
            parse_mode='HTML'
        )
        
    elif data.startswith("retry_post_"):
        post_id = int(data.replace("retry_post_", ""))

        if Database.retry_failed_post(post_id, user.id):
            await query.edit_message_text(
                f"✅ <b>Post Retry Successful</b>\n\n"
                f"Post #{post_id} has been reset to pending status and will be rescheduled automatically.\n\n"
                f"Use /stats to monitor its progress.",
                parse_mode='HTML'
            )
        else:
            await query.edit_message_text(
                f"❌ <b>Retry Failed</b>\n\n"
                f"Could not retry post #{post_id}. It may not exist or is not in failed status.",
                parse_mode='HTML'
            )
            
    elif data == "retry_by_channel":
        # Show channel selection for retry
        failed_posts = Database.get_failed_posts(user.id)
        
        if not failed_posts:
            await query.edit_message_text("✅ No failed posts found to retry.")
            return
        
        # Group posts by channel
        posts_by_channel = {}
        channels = Database.get_user_channels(user.id)
        channel_names = {ch['channel_id']: ch['channel_name'] for ch in channels}
        
        for post in failed_posts:
            channel_id = post['channel_id']
            if channel_id not in posts_by_channel:
                posts_by_channel[channel_id] = []
            posts_by_channel[channel_id].append(post)
        
        # Create keyboard for channel selection
        keyboard = []
        for channel_id, posts in posts_by_channel.items():
            channel_name = channel_names.get(channel_id, f"Channel {channel_id}")
            post_count = len(posts)
            keyboard.append([InlineKeyboardButton(
                f"🔄 {channel_name} ({post_count} posts)", 
                callback_data=f"retry_channel_{channel_id}"
            )])
        
        keyboard.append([InlineKeyboardButton("🔙 Back", callback_data="retry_back")])
        reply_markup = InlineKeyboardMarkup(keyboard)
        
        await query.edit_message_text(
            "📺 <b>Select Channel to Retry</b>\n\n"
            "Choose which channel's failed posts to retry:",
            reply_markup=reply_markup,
            parse_mode='HTML'
        )
        
    elif data == "retry_back":
        # Back from the channel list to the failed-posts menu
        message, reply_markup = build_retry_menu(user)
        await query.edit_message_text(message, reply_markup=reply_markup, parse_mode='HTML')

    elif data.startswith("retry_channel_"):
        channel_id = data.replace("retry_channel_", "")
        
        # SECURITY CHECK: Verify user owns the channel before retrying posts
        if not Database.user_has_channel(user.id, channel_id):
            logger.error(f"Security violation: User {user.id} attempted to retry posts for channel {channel_id} they don't own")
            await query.edit_message_text(
                "❌ <b>Security Error</b>\n\nYou don't have access to this channel.",
                parse_mode='HTML'
            )
            return
        
        # Retry all failed posts for specific channel
        failed_posts = Database.get_failed_posts(user.id, channel_id)
        
        if not failed_posts:
            await query.edit_message_text("✅ No failed posts found for this channel.")
            return
        
        success_count = 0
        for post in failed_posts:
            if Database.retry_failed_post(post['id'], user.id):
                success_count += 1

        # Get channel name
        channels = Database.get_user_channels(user.id)
        channel_name = next((ch['channel_name'] for ch in channels if ch['channel_id'] == channel_id), f"Channel {channel_id}")
        
        await query.edit_message_text(
            f"✅ <b>Channel Retry Complete</b>\n\n"
            f"Successfully reset <b>{success_count}</b> failed posts from {html.escape(channel_name)} to pending status.\n"
            f"They will be automatically rescheduled and posted.\n\n"
            f"Use /stats to monitor their progress.",
            parse_mode='HTML'
        )

async def show_mode_selection_menu(query, user):
    """Show mode selection menu for bulk edit"""
    posts = Database.get_scheduled_posts_for_channel(user.id)
    
    # Group posts by mode
    posts_by_mode = {"mode1": [], "mode2": [], "recurring": [], "multibatch": []}
    
    for post in posts:
        if post.get('is_recurring'):
            posts_by_mode["recurring"].append(post)
        elif post.get('batch_id'):
            posts_by_mode["multibatch"].append(post)
        elif post.get('description') and len(post['description']) > 50:
            posts_by_mode["mode2"].append(post)
        else:
            posts_by_mode["mode1"].append(post)
    
    keyboard = []
    
    if posts_by_mode["mode1"]:
        keyboard.append([InlineKeyboardButton(
            f"📸 Mode 1 - Bulk Upload ({len(posts_by_mode['mode1'])} posts)", 
            callback_data="bulkedit_mode_mode1"
        )])
    
    if posts_by_mode["mode2"]:
        keyboard.append([InlineKeyboardButton(
            f"📝 Mode 2 - Custom Descriptions ({len(posts_by_mode['mode2'])} posts)", 
            callback_data="bulkedit_mode_mode2"
        )])
    
    if posts_by_mode["recurring"]:
        keyboard.append([InlineKeyboardButton(
            f"🔄 Recurring Posts ({len(posts_by_mode['recurring'])} posts)", 
            callback_data="bulkedit_mode_recurring"
        )])
    
    if posts_by_mode["multibatch"]:
        keyboard.append([InlineKeyboardButton(
            f"🔧 Multi-batch Posts ({len(posts_by_mode['multibatch'])} posts)", 
            callback_data="bulkedit_mode_multibatch"
        )])
    
    keyboard.append([InlineKeyboardButton("🔙 Back", callback_data="bulkedit_back")])
    keyboard.append([InlineKeyboardButton("❌ Cancel", callback_data="back_to_main")])
    
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    message = """
🔄 <b>Select Posts by Upload Mode</b>

Choose which type of posts you want to redistribute:

<b>📸 Mode 1:</b> Bulk uploaded posts with auto descriptions
<b>📝 Mode 2:</b> Posts with custom descriptions  
<b>🔄 Recurring:</b> Automatically repeating posts
<b>🔧 Multi-batch:</b> Advanced batch scheduled posts
"""
    
    await query.edit_message_text(message, reply_markup=reply_markup, parse_mode='HTML')

async def handle_mode_selection(query, user, mode):
    """Handle selection of posts by mode - show channel options for this mode"""
    # No early query.answer(): a query takes one answer, and the "no posts"
    # alert below must be it. The dispatcher answers when nothing else did.
    posts = Database.get_scheduled_posts_for_channel(user.id)
    channels = Database.get_user_channels(user.id)
    
    # Filter posts by mode
    filtered_posts = []
    mode_name = ""
    
    if mode == "mode1":
        mode_name = "Mode 1 (Bulk Upload)"
        for post in posts:
            if (not post.get('is_recurring') and 
                not post.get('batch_id') and 
                (not post.get('description') or len(post['description']) <= 50)):
                filtered_posts.append(post)
    
    elif mode == "mode2":
        mode_name = "Mode 2 (Custom Descriptions)"
        for post in posts:
            if (not post.get('is_recurring') and 
                not post.get('batch_id') and 
                post.get('description') and len(post['description']) > 50):
                filtered_posts.append(post)
    
    elif mode == "recurring":
        mode_name = "Recurring Posts"
        for post in posts:
            if post.get('is_recurring'):
                filtered_posts.append(post)
    
    elif mode == "multibatch":
        mode_name = "Multi-batch Posts"
        for post in posts:
            if post.get('batch_id'):
                filtered_posts.append(post)
    
    if not filtered_posts:
        await query.answer("❌ No posts found for this mode!", show_alert=True)
        return
    
    # Group the filtered posts by channel
    posts_by_channel = {}
    for post in filtered_posts:
        channel_id = post['channel_id']
        if channel_id not in posts_by_channel:
            posts_by_channel[channel_id] = []
        posts_by_channel[channel_id].append(post)
    
    # Create keyboard with channel options for this mode
    keyboard = []
    
    # Option to redistribute all posts from this mode across all channels
    keyboard.append([InlineKeyboardButton(
        f"🔄 All {mode_name} Posts ({len(filtered_posts)})", 
        callback_data=f"bulkedit_mode_all_{mode}"
    )])
    
    # Individual channel options for this mode
    for channel_id, channel_posts in posts_by_channel.items():
        channel = next((ch for ch in channels if ch['channel_id'] == channel_id), None)
        channel_name = channel['channel_name'] if channel else f"Channel {channel_id}"
        keyboard.append([InlineKeyboardButton(
            f"📺 {channel_name} ({len(channel_posts)} {mode_name.split('(')[0].strip()} posts)", 
            callback_data=f"bulkedit_mode_channel_{mode}_{channel_id}"
        )])
    
    keyboard.append([InlineKeyboardButton("🔙 Back to Modes", callback_data="bulkedit_modes")])
    keyboard.append([InlineKeyboardButton("❌ Cancel", callback_data="back_to_main")])
    
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    message = f"""
🔄 <b>{mode_name} - Select Channel</b>

<b>📊 Total {mode_name.lower()} posts:</b> {len(filtered_posts)}

Choose which posts to redistribute:

<b>🔄 All:</b> Redistribute all {mode_name.lower()} posts across all channels
<b>📺 By Channel:</b> Redistribute {mode_name.lower()} posts from specific channels only
"""
    
    await query.edit_message_text(message, reply_markup=reply_markup, parse_mode='HTML')

async def handle_mode_all_selection(query, user, mode):
    """Handle selection of all posts from a specific mode"""
    posts = Database.get_scheduled_posts_for_channel(user.id)
    
    # Filter posts by mode (same logic as handle_mode_selection)
    filtered_posts = []
    mode_name = ""
    
    if mode == "mode1":
        mode_name = "All Mode 1 (Bulk Upload) Posts"
        for post in posts:
            if (not post.get('is_recurring') and 
                not post.get('batch_id') and 
                (not post.get('description') or len(post['description']) <= 50)):
                filtered_posts.append(post)
    
    elif mode == "mode2":
        mode_name = "All Mode 2 (Custom Descriptions) Posts"
        for post in posts:
            if (not post.get('is_recurring') and 
                not post.get('batch_id') and 
                post.get('description') and len(post['description']) > 50):
                filtered_posts.append(post)
    
    elif mode == "recurring":
        mode_name = "All Recurring Posts"
        for post in posts:
            if post.get('is_recurring'):
                filtered_posts.append(post)
    
    elif mode == "multibatch":
        mode_name = "All Multi-batch Posts"
        for post in posts:
            if post.get('batch_id'):
                filtered_posts.append(post)
    
    if not filtered_posts:
        await query.answer("❌ No posts found for this mode!", show_alert=True)
        return
    
    await prompt_bulk_edit_settings(query, user, filtered_posts, mode_name)

# --- Backups (/backup, /restore) ---------------------------------------------------------
# Buttons name a backup by its id, never by its name: any name works, no prefix can be
# mis-parsed, and callback data stays far below Telegram's 64-byte limit. Buttons from
# before (which carried the name) are answered as out of date.

BACKUP_OUTDATED_TEXT = "⌛ This button is out of date. Use /restore or /backup to see your backups."
BACKUP_NOT_FOUND_TEXT = "❌ Backup not found. It may have been deleted."

# restore_run_<mode>_<id>: mode -> (replace current posts, include posts with missing files)
RESTORE_MODES = {
    'add': (False, False),
    'addm': (False, True),
    'rep': (True, False),
    'repm': (True, True),
}


def _backup_id_from(data: str, prefix: str):
    """The backup id after `prefix` in callback data, or None (an old name-based button)."""
    rest = data[len(prefix):]
    return int(rest) if rest.isascii() and rest.isdigit() else None


def _short_backup_name(name: str, limit: int) -> str:
    return name if len(name) <= limit else name[:limit - 3] + "..."


def _backup_menu_markup():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📦 Create New Backup", callback_data="backup_create")],
        [InlineKeyboardButton("📋 View Existing Backups", callback_data="backup_list")],
        [InlineKeyboardButton("❌ Cancel", callback_data="back_to_main")]
    ])


async def backup_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /backup command - create backup of scheduled posts"""
    user = update.effective_user
    
    # Check if user has scheduled posts
    posts = Database.get_scheduled_posts_for_channel(user.id)
    
    if not posts:
        await update.message.reply_text(
            "❌ <b>No scheduled posts to backup!</b>\n\n"
            "You need to have scheduled posts before creating a backup.",
            parse_mode='HTML'
        )
        return
    
    await update.message.reply_text(
        f"📦 <b>Backup Manager</b>\n\n"
        f"<b>Current Schedule:</b> {len(posts)} posts\n\n"
        f"Choose an option:",
        reply_markup=_backup_menu_markup(),
        parse_mode='HTML'
    )

async def restore_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /restore command - restore posts from backup"""
    user = update.effective_user
    
    # Get user backups
    backups = Database.get_user_backups(user.id)
    
    if not backups:
        await update.message.reply_text(
            "❌ <b>No backups found!</b>\n\n"
            "Create a backup first using /backup command.",
            parse_mode='HTML'
        )
        return
    
    # Show backup list for restoration
    keyboard = []
    for backup in backups:
        keyboard.append([InlineKeyboardButton(
            f"📦 {_short_backup_name(backup['name'], 25)} ({backup['post_count']} posts)",
            callback_data=f"restore_pick_{backup['id']}"
        )])
    
    keyboard.append([InlineKeyboardButton("❌ Cancel", callback_data="back_to_main")])
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    await update.message.reply_text(
        f"🔄 <b>Restore from Backup</b>\n\n"
        f"<b>Available Backups:</b> {len(backups)}\n\n"
        f"Select a backup to restore:",
        reply_markup=reply_markup,
        parse_mode='HTML'
    )

async def handle_backup_callback(query, user, data):
    """Handle backup-related callback queries"""
    try:
        await query.answer()
    except Exception:
        pass
    
    if data == "backup_create":
        # Set state to wait for backup name
        Database.update_user_session(user.id, BotStates.WAITING_BACKUP_NAME)
        await query.edit_message_text(
            "📦 <b>Create New Backup</b>\n\n"
            "Enter a name for your backup:\n\n"
            "<b>Examples:</b>\n"
            "• <code>July Schedule</code>\n"
            "• <code>Vacation Posts</code>\n"
            "• <code>Weekly Backup</code>\n\n"
            "<b>Note:</b> Backup names must be unique. If a backup with the same name exists, it will be replaced.",
            parse_mode='HTML'
        )
    
    elif data == "backup_list":
        # Show existing backups
        backups = Database.get_user_backups(user.id)
        
        if not backups:
            await query.edit_message_text(
                "📭 <b>No Backups Found</b>\n\n"
                "You haven't created any backups yet.",
                parse_mode='HTML'
            )
            return
        
        keyboard = []
        for backup in backups:
            keyboard.append([InlineKeyboardButton(
                f"📦 {_short_backup_name(backup['name'], 20)} - {backup['post_count']} posts "
                f"({backup['created_at'][:10]})",
                callback_data=f"backup_open_{backup['id']}"
            )])
        
        keyboard.append([InlineKeyboardButton("🔙 Back", callback_data="backup_menu")])
        keyboard.append([InlineKeyboardButton("❌ Cancel", callback_data="back_to_main")])
        reply_markup = InlineKeyboardMarkup(keyboard)
        
        await query.edit_message_text(
            f"📋 <b>Your Backups</b>\n\n"
            f"<b>Total Backups:</b> {len(backups)}\n\n"
            f"Click on a backup to view details:",
            reply_markup=reply_markup,
            parse_mode='HTML'
        )
    
    elif data.startswith("backup_open_"):
        backup_id = _backup_id_from(data, "backup_open_")
        if backup_id is None:
            await query.edit_message_text(BACKUP_OUTDATED_TEXT)
            return
        backup = Database.get_backup(user.id, backup_id)
        
        if backup:
            keyboard = [
                [InlineKeyboardButton("🔄 Restore This Backup", callback_data=f"restore_pick_{backup_id}")],
                [InlineKeyboardButton("🗑️ Delete Backup", callback_data=f"backup_rm_{backup_id}")],
                [InlineKeyboardButton("🔙 Back to List", callback_data="backup_list")],
                [InlineKeyboardButton("❌ Cancel", callback_data="back_to_main")]
            ]
            reply_markup = InlineKeyboardMarkup(keyboard)
            
            await query.edit_message_text(
                f"📦 <b>Backup Details</b>\n\n"
                f"<b>Name:</b> {html.escape(backup['name'])}\n"
                f"<b>Created:</b> {backup['created_at']}\n"
                f"<b>Posts:</b> {backup['post_count']}\n\n"
                f"What would you like to do?",
                reply_markup=reply_markup,
                parse_mode='HTML'
            )
        else:
            await query.edit_message_text(BACKUP_NOT_FOUND_TEXT)
    
    elif data.startswith("backup_rm_"):
        backup_id = _backup_id_from(data, "backup_rm_")
        backup = Database.get_backup(user.id, backup_id) if backup_id is not None else None
        if backup is None:
            await query.edit_message_text(BACKUP_OUTDATED_TEXT if backup_id is None else BACKUP_NOT_FOUND_TEXT)
            return
        
        # Show confirmation
        keyboard = [
            [InlineKeyboardButton("✅ Yes, Delete", callback_data=f"backup_rmok_{backup_id}")],
            [InlineKeyboardButton("❌ No, Cancel", callback_data=f"backup_open_{backup_id}")]
        ]
        reply_markup = InlineKeyboardMarkup(keyboard)
        
        await query.edit_message_text(
            f"🗑️ <b>Delete Backup</b>\n\n"
            f"Are you sure you want to delete backup '{html.escape(backup['name'])}'?\n\n"
            f"⚠️ <b>This action cannot be undone!</b>",
            reply_markup=reply_markup,
            parse_mode='HTML'
        )
    
    elif data.startswith("backup_rmok_"):
        backup_id = _backup_id_from(data, "backup_rmok_")
        if backup_id is None:
            await query.edit_message_text(BACKUP_OUTDATED_TEXT)
            return
        backup = Database.get_backup(user.id, backup_id)
        success = backup is not None and Database.delete_backup(user.id, backup_id=backup_id)
        
        if success:
            await query.edit_message_text(
                f"✅ <b>Backup Deleted</b>\n\n"
                f"Backup '{html.escape(backup['name'])}' has been successfully deleted.",
                parse_mode='HTML'
            )
        else:
            await query.edit_message_text(BACKUP_NOT_FOUND_TEXT)
    
    elif data == "backup_menu":
        # Return to main backup menu
        posts = Database.get_scheduled_posts_for_channel(user.id)
        
        await query.edit_message_text(
            f"📦 <b>Backup Manager</b>\n\n"
            f"<b>Current Schedule:</b> {len(posts)} posts\n\n"
            f"Choose an option:",
            reply_markup=_backup_menu_markup(),
            parse_mode='HTML'
        )

    else:
        # backup_view_<name>, backup_delete_<name>, ... from before buttons carried ids
        await query.edit_message_text(BACKUP_OUTDATED_TEXT)


def _run_restore(user_id: int, backup_id: int, replace_existing: bool, restore_missing_files: bool):
    """Restore in a worker thread; returns (result, [(post_id, time) of restored posts to arm])."""
    result = Database.restore_backup_detailed(
        user_id, backup_id=backup_id,
        replace_existing=replace_existing, restore_missing_files=restore_missing_files)
    to_arm = []
    for post_id in result['restored_ids']:
        post = Database.get_post_by_id(post_id)
        if post and post['status'] == 'pending' and post['scheduled_time']:
            to_arm.append((post_id, post['scheduled_time']))
    return result, to_arm


async def _update_jobs_after_restore(context, result, to_arm):
    """Drop the jobs of replaced posts and arm the restored ones that are still ahead."""
    scheduler = context.application.bot_data.get('scheduler') if context and context.application else None
    if scheduler is None:
        return  # the scheduler's monitor arms them within minutes
    try:
        for post_id in result['removed_ids']:
            await scheduler.cancel_post_job(post_id)
        now = get_current_kyiv_time()
        for post_id, when in to_arm:
            if when > now:  # an overdue one is picked up by the overdue check
                await scheduler.schedule_single_post(post_id, when)
    except Exception as e:
        logger.error(f"Could not update jobs after a restore: {e}")


async def handle_restore_callback(query, user, data, context=None):
    """Handle restore-related callback queries"""
    try:
        await query.answer()
    except Exception:
        pass
    
    if data.startswith("restore_pick_"):
        backup_id = _backup_id_from(data, "restore_pick_")
        backup = Database.get_backup(user.id, backup_id) if backup_id is not None else None
        if backup is None:
            await query.edit_message_text(BACKUP_OUTDATED_TEXT if backup_id is None else BACKUP_NOT_FOUND_TEXT)
            return
        
        # Check current scheduled posts
        current_posts = Database.get_scheduled_posts_for_channel(user.id)
        
        keyboard = [
            [InlineKeyboardButton("🔄 Add to Current Schedule", callback_data=f"restore_run_add_{backup_id}")],
            [InlineKeyboardButton("🔄 Add + Include Missing Files", callback_data=f"restore_run_addm_{backup_id}")],
        ]
        
        if current_posts:
            keyboard.insert(0, [InlineKeyboardButton(
                "🔄 Replace Current Schedule", callback_data=f"restore_run_rep_{backup_id}")])
            keyboard.insert(1, [InlineKeyboardButton(
                "🔄 Replace + Include Missing Files", callback_data=f"restore_run_repm_{backup_id}")])
        
        keyboard.append([InlineKeyboardButton("❌ Cancel", callback_data="back_to_main")])
        reply_markup = InlineKeyboardMarkup(keyboard)
        
        current_info = f"{len(current_posts)} posts" if current_posts else "No posts"
        
        await query.edit_message_text(
            f"🔄 <b>Restore Backup:</b> {html.escape(backup['name'])}\n\n"
            f"<b>Current Schedule:</b> {current_info}\n\n"
            f"How would you like to restore?\n\n"
            f"• <b>Replace:</b> Delete current posts (and their media files) and restore the backup\n"
            f"• <b>Add:</b> Keep current posts and add backup posts; posts already in your schedule are skipped\n"
            f"• <b>Include Missing Files:</b> Restore posts even if media files are missing (marked as failed)\n\n"
            f"Choose restoration mode:",
            reply_markup=reply_markup,
            parse_mode='HTML'
        )
    
    elif data.startswith("restore_run_"):
        mode, _, rest = data[len("restore_run_"):].partition("_")
        backup_id = _backup_id_from(rest, "")
        if mode not in RESTORE_MODES or backup_id is None:
            await query.edit_message_text(BACKUP_OUTDATED_TEXT)
            return
        replace_mode, include_missing = RESTORE_MODES[mode]
        
        # The database and file work runs in a worker thread, so the bot keeps answering
        result, to_arm = await asyncio.to_thread(_run_restore, user.id, backup_id, replace_mode, include_missing)
        
        if result['ok']:
            await _update_jobs_after_restore(context, result, to_arm)
            mode_text = "replaced" if replace_mode else "added to"
            
            keyboard = [
                [InlineKeyboardButton("📅 View Calendar", callback_data="main_calendar")],
                [InlineKeyboardButton("📊 View Statistics", callback_data="main_stats")],
                [InlineKeyboardButton("🔙 Back to Menu", callback_data="back_to_main")]
            ]
            reply_markup = InlineKeyboardMarkup(keyboard)
            
            await query.edit_message_text(
                f"✅ <b>Backup Restored Successfully!</b>\n\n"
                f"<b>Backup:</b> {html.escape(result['backup_name'])}\n"
                f"<b>Result:</b> {html.escape(result['message'])}\n"
                f"<b>Mode:</b> Posts {mode_text} your schedule\n\n"
                f"Restored posts go out at their saved times.",
                reply_markup=reply_markup,
                parse_mode='HTML'
            )
        elif result['backup_name'] is None:
            await query.edit_message_text(BACKUP_NOT_FOUND_TEXT)
        else:
            await query.edit_message_text(
                f"❌ <b>Restore Failed</b>\n\n"
                f"<b>Error:</b> {html.escape(result['message'])}\n\n"
                f"Nothing was changed. Please try again.",
                parse_mode='HTML'
            )

    else:
        # restore_select_<name>, restore_add_<name>, ... from before buttons carried ids
        await query.edit_message_text(BACKUP_OUTDATED_TEXT)

async def handle_backup_name_input(update: Update, user, text: str):
    """Handle backup name input"""
    backup_name = text.strip()
    
    if not backup_name:
        await update.message.reply_text(
            "❌ Backup name cannot be empty. Please enter a valid name:"
        )
        return
    
    if len(backup_name) > 50:
        await update.message.reply_text(
            "❌ Backup name too long (max 50 characters). Please enter a shorter name:"
        )
        return
    
    # Create backup (in a worker thread, so the bot keeps answering)
    saved = await asyncio.to_thread(Database.save_backup, user.id, backup_name)
    
    # Reset user session before replying, so a failed reply cannot leave the state behind
    Database.update_user_session(user.id, BotStates.IDLE)
    
    if saved:
        keyboard = [
            [InlineKeyboardButton("📋 View Backups", callback_data="backup_list")],
            [InlineKeyboardButton("📦 Create Another", callback_data="backup_create")],
            [InlineKeyboardButton("🔙 Back to Menu", callback_data="back_to_main")]
        ]
        reply_markup = InlineKeyboardMarkup(keyboard)
        
        await update.message.reply_text(
            f"✅ <b>Backup Created Successfully!</b>\n\n"
            f"<b>Name:</b> {html.escape(backup_name)}\n"
            f"<b>Posts Backed Up:</b> {saved['post_count']}\n\n"
            f"Your scheduled posts are now safely backed up and can be restored anytime.",
            reply_markup=reply_markup,
            parse_mode='HTML'
        )
    else:
        await update.message.reply_text(
            f"❌ <b>Backup Failed</b>\n\n"
            f"Could not create backup '{html.escape(backup_name)}' because of a database error.\n\n"
            f"Use /backup to try again.",
            parse_mode='HTML'
        )

def build_settings_view(user):
    """Build the settings panel: (message, reply_markup).

    Single renderer shared by /settings and every settings button, so the
    panel always looks the same after any change.
    """
    enabled, threshold, last_sent = Database.get_reminder_settings(user.id)
    notify_mode = Database.get_notify_mode(user.id)

    keyboard = [
        [InlineKeyboardButton(
            f"🔔 Reminders: {'ON' if enabled else 'OFF'}",
            callback_data="settings_toggle_reminder"
        )],
        [
            InlineKeyboardButton("➖", callback_data="settings_threshold_dec"),
            InlineKeyboardButton(f"Threshold: {threshold} posts", callback_data="settings_threshold_info"),
            InlineKeyboardButton("➕", callback_data="settings_threshold_inc")
        ],
        [InlineKeyboardButton(
            f"Notifications: {NOTIFY_MODE_LABELS[notify_mode]}",
            callback_data="settings_notify_cycle"
        )],
        [InlineKeyboardButton("🔙 Back to Menu", callback_data="back_to_main")]
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)

    # Format last reminder time
    last_reminder_text = "Never"
    if last_sent:
        time_since = get_current_kyiv_time() - last_sent
        hours_ago = int(time_since.total_seconds() / 3600)
        if hours_ago < 1:
            last_reminder_text = "Less than 1 hour ago"
        elif hours_ago < 24:
            last_reminder_text = f"{hours_ago} hours ago"
        else:
            last_reminder_text = f"{hours_ago // 24} days ago"

    notify_help = {
        'all': "you get a message for every published post",
        'digest': "you get one summary per day at 9:00 (failures still alert immediately)",
        'errors': "you are only notified when something fails",
    }[notify_mode]

    message = f"""
⚙️ <b>Settings</b>

<b>Low-queue reminders:</b>
• <b>Reminders:</b> {'Enabled ✅' if enabled else 'Disabled ❌'}
• <b>Alert threshold:</b> {threshold} posts
• <b>Last reminder:</b> {last_reminder_text}

When your unscheduled posts drop to or below {threshold}, you'll get a reminder (checked hourly, max once per day).

<b>Notifications:</b> {NOTIFY_MODE_LABELS[notify_mode]}
Right now {notify_help}.

Tap a button to change a setting:
"""
    return message, reply_markup

async def settings_handler(update, context):
    """Handle /settings command"""
    user = update.effective_user
    message, reply_markup = build_settings_view(user)
    await update.message.reply_text(message, reply_markup=reply_markup, parse_mode='HTML')

async def handle_settings_callback(query, user, data):
    """Handle settings button presses: apply the change, re-render the panel."""
    action = data.replace("settings_", "")

    if action == "toggle_reminder":
        enabled, _threshold, _ = Database.get_reminder_settings(user.id)
        Database.update_reminder_settings(user.id, enabled=not enabled)
    elif action == "threshold_inc":
        _enabled, threshold, _ = Database.get_reminder_settings(user.id)
        Database.update_reminder_settings(user.id, threshold=min(threshold + 1, 50))
    elif action == "threshold_dec":
        _enabled, threshold, _ = Database.get_reminder_settings(user.id)
        Database.update_reminder_settings(user.id, threshold=max(threshold - 1, 1))
    elif action == "notify_cycle":
        order = ['all', 'digest', 'errors']
        current = Database.get_notify_mode(user.id)
        Database.set_notify_mode(user.id, order[(order.index(current) + 1) % len(order)])
    elif action == "threshold_info":
        await query.answer("Reminder fires when unscheduled posts drop to this number")
        return
    else:
        logger.warning(f"Unknown settings action: {action}")
        return

    message, reply_markup = build_settings_view(user)
    try:
        await query.edit_message_text(message, reply_markup=reply_markup, parse_mode='HTML')
    except Exception as e:
        # "message is not modified" is harmless; anything else should log
        if 'not modified' not in str(e).lower():
            raise


# The handler modules call one another in cycles, so imports from sibling
# handler modules come last: when they run, everything above is defined.
from .content import handle_buttons_input, offer_text_post
from .batches import handle_batch_mode2_description, handle_batch_name_input
from .chanopts import handle_autodelete_custom_input, handle_published_caption_input
from .channel_schedule import handle_channel_blackouts_input, handle_channel_schedule_input
from .channels import handle_channel_input, handle_channel_signature_input
from .editing import (
    delete_post_from_preview, handle_album_caption_input, handle_caption_edit_input,
    handle_early_album_caption, handle_editposts_input, handle_mode3_caption_input,
    handle_new_caption_input, refuse_stale_edit_input, stale_post_refusal, update_pending_post,
)
from .recurring import (
    handle_recurring_caption_input, handle_recurring_count_input, handle_recurring_date_input,
    handle_recurring_description, handle_recurring_end_date_input, handle_recurring_hours_input,
    handle_recurring_start_time_input,
)
from .scheduling import (
    handle_bulk_edit_input, handle_date_input, handle_reschedule_settings_input,
    handle_schedule_input, prompt_bulk_edit_settings,
)
from .uploads import album_upload_in_progress
