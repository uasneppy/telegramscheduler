"""Auto-split from the former bot/handlers.py - see __init__.py."""

import html
from datetime import datetime

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from ..content import text_limit
from ..database import Database
from ..utils import get_media_icon
from ..states import BotStates
from .common import CAPTION_MAX_LENGTH, discard_session_uploads, logger, signature_fits


async def show_preview_channel_selection(query, user, channels):
    """Show channel selection for preview posts"""
    keyboard = []
    
    # Add option to see all posts across all channels
    keyboard.append([InlineKeyboardButton("📺 All Channels", callback_data="preview_channel_all")])
    
    # Add each channel
    for channel in channels:
        channel_id, channel_name = channel['channel_id'], channel['channel_name']
        
        # Get post count for this channel
        channel_posts = Database.get_pending_posts(user.id, channel_id=channel_id, unscheduled_only=False)
        post_count = len(channel_posts)
        
        if post_count > 0:
            display_text = f"📺 {channel_name} ({post_count} posts)"
            if len(display_text) > 35:
                display_text = f"📺 {channel_name[:30]}... ({post_count})"
        else:
            display_text = f"📺 {channel_name} (0 posts)"
        
        callback_data = f"preview_channel_{channel_id}"
        keyboard.append([InlineKeyboardButton(display_text, callback_data=callback_data)])
    
    keyboard.append([InlineKeyboardButton("🔙 Back to Menu", callback_data="back_to_main")])
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    message = """
👁️ <b>Preview Posts</b>

Select which channel's posts you want to preview:

<b>Options:</b>
• <b>All Channels</b> - See posts from all your channels
• <b>Specific Channel</b> - See posts from one channel only

Choose a channel below:
"""
    
    await query.edit_message_text(message, reply_markup=reply_markup, parse_mode='HTML')

async def handle_preview_channel_selection(query, user, channel_selection):
    """Handle channel selection for preview posts"""
    if channel_selection == "all":
        # Show all posts across all channels
        pending_posts = Database.get_pending_posts(user.id, unscheduled_only=False)
        channel_name = "All Channels"
    else:
        # Show posts for specific channel
        channel_id = channel_selection
        pending_posts = Database.get_pending_posts(user.id, channel_id=channel_id, unscheduled_only=False)
        
        # Get channel name for display
        channels = Database.get_user_channels(user.id)
        channel_name = next((ch['channel_name'] for ch in channels if ch['channel_id'] == channel_id), "Unknown Channel")
    
    if not pending_posts:
        await query.edit_message_text(
            f"📭 <b>No posts found for</b> {html.escape(channel_name)}.\n\n"
            "Upload some media for this channel first using bulk upload (/mode1) or upload with captions (/mode2).\n\n"
            "Click the button below to go back to channel selection.",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🔙 Choose Another Channel", callback_data="main_preview")],
                [InlineKeyboardButton("🏠 Back to Menu", callback_data="back_to_main")]
            ]),
            parse_mode='HTML'
        )
        return
    
    # Set user to preview mode
    Database.update_user_session(user.id, BotStates.PREVIEW_MODE, {'selected_channel': channel_selection})
    
    # Show first post preview with channel context
    await show_post_preview_for_channel(query, user.id, 0, pending_posts, channel_name, channel_selection)

async def show_post_preview_for_channel(query, user_id: int, post_index: int, posts_list: list, channel_name: str, channel_selection: str):
    """Show a single post preview with navigation and editing options for a specific channel"""
    
    if post_index < 0 or post_index >= len(posts_list):
        # Handle out of bounds
        post_index = 0 if post_index < 0 else len(posts_list) - 1
    
    post = posts_list[post_index]
    
    # Format post details
    media_icon = get_media_icon(post['media_type'])
    description_text = f'"{html.escape(post["description"])}"' if post.get('description') else "<i>No caption</i>"
    
    # Format scheduled time
    if post.get('scheduled_time'):
        scheduled_text = f"📅 Scheduled: {post['scheduled_time'].strftime('%Y-%m-%d %H:%M')} (Kyiv)"
    else:
        scheduled_text = "⏰ Not scheduled yet"
    
    preview_text = f"""
👁️ <b>Post Preview</b> ({post_index + 1}/{len(posts_list)})
🔍 <b>Viewing:</b> {html.escape(channel_name)}

{media_icon} <b>Media:</b> {post['media_type'].title()}
📝 <b>Caption:</b> {description_text}
{scheduled_text}

<b>Post ID:</b> #{post['id']}
"""
    
    # Create navigation and editing keyboard
    keyboard = []
    
    # Navigation row
    nav_row = []
    if post_index > 0:
        nav_row.append(InlineKeyboardButton("⬅️ Previous", callback_data=f"preview_nav_channel_{channel_selection}_{post_index-1}"))
    if post_index < len(posts_list) - 1:
        nav_row.append(InlineKeyboardButton("Next ➡️", callback_data=f"preview_nav_channel_{channel_selection}_{post_index+1}"))
    if nav_row:
        keyboard.append(nav_row)
    
    # Editing options
    if post.get('media_type') != 'album':  # Telegram allows no link buttons under an album
        keyboard.append([InlineKeyboardButton(buttons_label(post), callback_data=f"pbtn_set_{post['id']}")])
    keyboard.extend([
        [InlineKeyboardButton("✏️ Edit Caption", callback_data=f"edit_caption_{post['id']}")],
        [InlineKeyboardButton("🗑️ Delete Post", callback_data=f"delete_post_{post['id']}")],
        [InlineKeyboardButton("📤 Send Preview", callback_data=f"send_preview_{post['id']}")],
        [InlineKeyboardButton("🔄 Refresh", callback_data=f"refresh_preview_channel_{channel_selection}_{post_index}")],
        [InlineKeyboardButton("📺 Choose Channel", callback_data="main_preview")],
        [InlineKeyboardButton("🏠 Back to Menu", callback_data="back_to_main")]
    ])
    
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    await query.edit_message_text(preview_text, reply_markup=reply_markup, parse_mode='HTML')

async def handle_preview_navigation_for_channel(query, user, channel_selection, post_index):
    """Handle navigation for channel-specific preview posts"""
    if channel_selection == "all":
        # Show all posts across all channels
        pending_posts = Database.get_pending_posts(user.id, unscheduled_only=False)
        channel_name = "All Channels"
    else:
        # Show posts for specific channel
        channel_id = channel_selection
        pending_posts = Database.get_pending_posts(user.id, channel_id=channel_id, unscheduled_only=False)
        
        # Get channel name for display
        channels = Database.get_user_channels(user.id)
        channel_name = next((ch['channel_name'] for ch in channels if ch['channel_id'] == channel_id), "Unknown Channel")
    
    if not pending_posts:
        await query.edit_message_text(
            f"📭 <b>No posts found for</b> {html.escape(channel_name)}.\n\n"
            "Upload some media for this channel first using bulk upload (/mode1) or upload with captions (/mode2).",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🔙 Choose Another Channel", callback_data="main_preview")],
                [InlineKeyboardButton("🏠 Back to Menu", callback_data="back_to_main")]
            ]),
            parse_mode='HTML'
        )
        return
    
    # Show the requested post
    await show_post_preview_for_channel(query, user.id, post_index, pending_posts, channel_name, channel_selection)

def _move_channel_rows(user_id, old_id, new_id):
    """Point everything of the user's that names channel old_id (a @username) at new_id (its numeric id).

    If the user already has a row for new_id it is kept (taking the old row's signature
    and default flag where it has none) and the old row is removed; otherwise the old
    row itself is renamed. Posts, batches and the current session follow.
    """
    conn = Database.get_connection()
    try:
        old = conn.execute('SELECT signature, is_default FROM user_channels WHERE user_id = ? AND channel_id = ?',
                           (user_id, old_id)).fetchone()
        if old is None:
            return
        has_new = conn.execute('SELECT 1 FROM user_channels WHERE user_id = ? AND channel_id = ?',
                               (user_id, new_id)).fetchone()
        if has_new:
            conn.execute('UPDATE user_channels SET signature = COALESCE(signature, ?), '
                         'is_default = (is_default OR ?) WHERE user_id = ? AND channel_id = ?',
                         (old[0], old[1], user_id, new_id))
            conn.execute('DELETE FROM user_channels WHERE user_id = ? AND channel_id = ?', (user_id, old_id))
        else:
            conn.execute('UPDATE user_channels SET channel_id = ? WHERE user_id = ? AND channel_id = ?',
                         (new_id, user_id, old_id))
        conn.execute('UPDATE posts SET channel_id = ? WHERE user_id = ? AND channel_id = ?', (new_id, user_id, old_id))
        conn.execute('UPDATE post_batches SET channel_id = ? WHERE user_id = ? AND channel_id = ?',
                     (new_id, user_id, old_id))
        Database.move_channel_schedule(conn, user_id, old_id, new_id)
        conn.commit()
    finally:
        conn.close()
    mode, session_data = Database.get_user_session(user_id)
    if session_data and old_id in session_data.values():
        Database.update_user_session(user_id, mode, {k: new_id if v == old_id else v for k, v in session_data.items()})
    logger.info(f"Moved channel {old_id} to {new_id} for user {user_id}")


def _move_username_rows_to(user_id, username, new_id):
    """Move the user's rows saved as @username (any letter case) to the channel's numeric id."""
    if not username:
        return
    for channel in Database.get_user_channels(user_id):
        if channel['channel_id'].lower() == f"@{username}".lower():
            _move_channel_rows(user_id, channel['channel_id'], new_id)


async def migrate_username_channels(bot, user_id):
    """Store channels that older versions saved as @username by their numeric id.

    Returns the @usernames Telegram no longer knows (renamed or deleted channels);
    those rows are left as they are, and posting to them fails as before.
    """
    lost = []
    if bot is None:
        return lost
    for channel in Database.get_user_channels(user_id):
        old_id = channel['channel_id']
        if not old_id.startswith('@'):
            continue
        try:
            chat = await bot.get_chat(chat_id=old_id)
        except Exception as e:
            logger.warning(f"Could not resolve channel {old_id} of user {user_id}: {e}")
            lost.append(old_id)
            continue
        _move_channel_rows(user_id, old_id, str(chat.id))
    return lost


def _lost_channels_note(lost):
    """HTML lines for @username channels that could not be found, or ""."""
    if not lost:
        return ""
    names = ", ".join(html.escape(name) for name in lost)
    return (f"\n⚠️ {names} could not be found - the channel may have been renamed. "
            "Remove it and add the channel again (forwarding a post from it is easiest).\n")


async def channels_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /channels command - manage user channels"""
    user = update.effective_user

    # Channels saved as @username by older versions move to their numeric id
    lost = await migrate_username_channels(getattr(context, 'bot', None), user.id)

    # Get user's channels
    channels = Database.get_user_channels(user.id)
    
    keyboard = []
    
    if channels:
        keyboard.append([InlineKeyboardButton("📋 View All Channels", callback_data="channels_list")])
        keyboard.append([InlineKeyboardButton("➕ Add New Channel", callback_data="channels_add"),
                         InlineKeyboardButton("🗑️ Remove Channel", callback_data="channels_remove")])
        keyboard.append([InlineKeyboardButton("✍️ Caption signatures", callback_data="channels_signatures"),
                         InlineKeyboardButton("⚙️ Publishing options", callback_data="chopt_list")])
        keyboard.append([InlineKeyboardButton("🗓 Posting schedule", callback_data="chs_list"),
                         InlineKeyboardButton("♻️ Reuse old posts", callback_data="evg_menu")])
    else:
        keyboard.append([InlineKeyboardButton("➕ Add Your First Channel", callback_data="channels_add")])
    
    keyboard.append([InlineKeyboardButton("❌ Cancel", callback_data="channels_cancel")])
    
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    if channels:
        message = f"""
📺 <b>Channel Management</b>

You have {len(channels)} channel(s) configured.

<b>Channels:</b>
"""
        for i, channel in enumerate(channels[:5], 1):  # Show max 5 channels
            message += f"{i}. 📺 {html.escape(channel['channel_name'])} ({html.escape(channel['channel_id'])})\n"
        
        if len(channels) > 5:
            message += f"... and {len(channels) - 5} more\n"
        message += _lost_channels_note(lost)
            
        message += "\nChoose an action:"
    else:
        message = """
📺 <b>Channel Management</b>

You haven't added any channels yet. Add your first channel to start posting!

A channel ID can be:
• @channelname (for public channels)
• -1001234567890 (for private channels/groups)

You need to be an admin of the channel and add your bot as an admin too.
"""
    
    await update.message.reply_text(message, reply_markup=reply_markup, parse_mode='HTML')

async def handle_channel_input(update: Update, user, text: str, session_data: dict):
    """Handle channel ID or name input"""
    mode, _ = Database.get_user_session(user.id)
    
    if mode == BotStates.WAITING_CHANNEL_ID:
        # Validate channel ID format
        channel_id = text.strip()
        if not (channel_id.startswith('@') or (channel_id.startswith('-') and channel_id[1:].isdigit())):
            await update.message.reply_text(
                "❌ Invalid channel ID format.\n\n"
                "Please provide:\n"
                "• @channelname (for public channels)\n"
                "• -1001234567890 (for private channels)\n\n"
                "Try again:"
            )
            return
        
        # Store channel ID and ask for name
        session_data['new_channel_id'] = channel_id
        Database.update_user_session(user.id, BotStates.WAITING_CHANNEL_NAME, session_data)
        
        await update.message.reply_text(
            f"✅ Channel ID saved: {channel_id}\n\n"
            "Now enter a friendly name for this channel:"
        )
        
    elif mode == BotStates.WAITING_CHANNEL_NAME:
        channel_name = text.strip()
        channel_id = session_data.get('new_channel_id')

        if not channel_id:
            logger.error(f"Channel ID missing from session for user {user.id} during channel name entry")
            await update.message.reply_text(
                "❌ Channel ID missing from session. Please restart the channel setup with /channels."
            )
            Database.update_user_session(user.id, BotStates.IDLE)
            return

        if not channel_name:
            await update.message.reply_text("Please enter a valid channel name:")
            return

        await verify_and_register_channel(update, user, channel_id, channel_name)

async def handle_channel_signature_input(update: Update, user, text: str, session_data: dict):
    """Save (or clear) the caption signature for the channel being edited."""
    channel_id = session_data.get('signature_channel_id')
    if not channel_id:
        await update.message.reply_text("❌ Session expired. Please use /channels again.")
        Database.update_user_session(user.id, BotStates.IDLE)
        return

    signature = None if text.strip() == '-' else text.strip()
    if signature and len(signature) > 300:
        await update.message.reply_text(
            "❌ Signature too long (max 300 characters) - captions are capped at 1024. Try a shorter one:"
        )
        return

    Database.set_channel_signature(user.id, channel_id, signature)
    Database.update_user_session(user.id, BotStates.IDLE)

    nav = InlineKeyboardMarkup([
        [InlineKeyboardButton("✍️ Other signatures", callback_data="channels_signatures"),
         InlineKeyboardButton("🏠 Menu", callback_data="back_to_main")]
    ])
    if signature:
        # Captions with no room left for it are published without it: say how many are queued
        too_long = sum(1 for post in Database.get_pending_posts(user.id, channel_id=channel_id,
                                                                 unscheduled_only=False)
                       if not signature_fits(post.get('description'), signature, text_limit(post.get('media_type'))))
        note = ""
        if too_long:
            note = (f"\n\n⚠️ {too_long} queued post{'s have captions' if too_long != 1 else ' has a caption'} "
                    f"too long to add it within Telegram's {CAPTION_MAX_LENGTH}-character limit, so "
                    f"{'they' if too_long != 1 else 'it'} will be published without the signature. "
                    "Shorten the caption with /editposts to include it.")
        await update.message.reply_text(
            f"✅ <b>Signature saved!</b>\n\nEvery post to this channel will now end with:\n\n"
            f"{html.escape(signature)}{note}",
            reply_markup=nav, parse_mode='HTML'
        )
    else:
        await update.message.reply_text("✅ Signature removed.", reply_markup=nav)

async def handle_forwarded_channel(update: Update, user, forwarded_chat, session_data: dict):
    """Register a channel identified by a forwarded post from it."""
    channel_id = str(forwarded_chat.id)
    channel_name = forwarded_chat.title or channel_id
    await verify_and_register_channel(update, user, channel_id, channel_name,
                                      known_username=getattr(forwarded_chat, 'username', None))

async def verify_and_register_channel(update: Update, user, channel_id: str, channel_name: str,
                                      known_username=None):
    """Verify admin rights, send a self-deleting test post, then register.

    Shared by the typed-ID path and the forwarded-post path. Verifying and
    test-posting at setup time means posting problems surface immediately,
    not at the scheduled time.
    """
    bot = update.get_bot()
    chat_ref = int(channel_id) if channel_id.lstrip('-').isdigit() else channel_id

    # Store the channel by its numeric id, which never changes: a @username can be
    # renamed, and the same channel must not be added twice under two names
    username = known_username
    try:
        chat = await bot.get_chat(chat_id=chat_ref)
        channel_id, chat_ref = str(chat.id), chat.id
        username = getattr(chat, 'username', None) or username
    except Exception as e:
        if isinstance(chat_ref, str):
            # A @username Telegram doesn't know: nothing to register
            logger.warning(f"Could not resolve channel {channel_id} for user {user.id}: {e}")
            await update.message.reply_text(
                "❌ <b>Could not verify the channel.</b>\n\n"
                "Make sure:\n"
                "1. The channel ID is correct\n"
                "2. This bot is added to the channel as an <b>admin</b>\n"
                "3. You are an <b>admin</b> of the channel\n\n"
                "Then try again with /channels.",
                parse_mode='HTML'
            )
            Database.update_user_session(user.id, BotStates.IDLE)
            return
        # A numeric id is usable as it is; the admin check below still verifies it
        logger.info(f"get_chat failed for channel {channel_id}: {e}")

    # SECURITY: verify the requesting user actually administers this channel
    # before registering it - otherwise any user could post through the bot
    # to any channel where the bot is admin.
    try:
        member = await bot.get_chat_member(chat_id=chat_ref, user_id=user.id)
        if member.status not in ('administrator', 'creator'):
            logger.warning(
                f"User {user.id} tried to register channel {channel_id} "
                f"where their status is '{member.status}'"
            )
            await update.message.reply_text(
                "❌ You must be an <b>administrator</b> of that channel to register it.\n\n"
                "Ask a channel admin to promote you, then try again.",
                parse_mode='HTML'
            )
            Database.update_user_session(user.id, BotStates.IDLE)
            return
    except Exception as e:
        logger.warning(f"Channel verification failed for user {user.id}, channel {channel_id}: {e}")
        await update.message.reply_text(
            "❌ <b>Could not verify the channel.</b>\n\n"
            "Make sure:\n"
            "1. The channel ID is correct\n"
            "2. This bot is added to the channel as an <b>admin</b>\n"
            "3. You are an <b>admin</b> of the channel\n\n"
            "Then try again with /channels.",
            parse_mode='HTML'
        )
        Database.update_user_session(user.id, BotStates.IDLE)
        return

    # Confirm the bot can actually post: send a test message and delete it
    posting_ok = True
    try:
        test_msg = await bot.send_message(chat_id=chat_ref, text="✅ Scheduler bot connected (test - auto-deleted)")
        try:
            await bot.delete_message(chat_id=chat_ref, message_id=test_msg.message_id)
        except Exception:
            pass  # posting worked; failing to delete is cosmetic
    except Exception as e:
        posting_ok = False
        logger.warning(f"Test post to channel {channel_id} failed: {e}")

    # Add the channel; a row older versions saved by its @username joins this one
    success = Database.add_user_channel(user.id, channel_id, channel_name, False)
    if success:
        _move_username_rows_to(user.id, username, channel_id)

    # Reset session before replying, so a failed reply cannot leave the state behind
    Database.update_user_session(user.id, BotStates.IDLE)

    nav = InlineKeyboardMarkup([
        [InlineKeyboardButton("📤 Start uploading", callback_data="main_mode1"),
         InlineKeyboardButton("🏠 Menu", callback_data="back_to_main")]
    ])

    if success and posting_ok:
        await update.message.reply_text(
            f"✅ <b>Channel Added Successfully!</b>\n\n"
            f"<b>Name:</b> {html.escape(channel_name)}\n"
            f"<b>ID:</b> <code>{channel_id}</code>\n\n"
            f"Test post confirmed - I can publish to this channel. 🎉",
            reply_markup=nav,
            parse_mode='HTML'
        )
    elif success:
        await update.message.reply_text(
            f"⚠️ <b>Channel added, but the test post failed.</b>\n\n"
            f"<b>Name:</b> {html.escape(channel_name)}\n"
            f"<b>ID:</b> <code>{channel_id}</code>\n\n"
            f"I verified you're an admin, but I couldn't post to the channel myself. "
            f"Give me the <b>Post messages</b> permission in the channel's admin settings, "
            f"otherwise scheduled posts will fail.",
            reply_markup=nav,
            parse_mode='HTML'
        )
    else:
        await update.message.reply_text(
            "❌ Failed to add channel. It might already exist or there was an error."
        )

async def handle_channel_callback(query, user, data, context=None):
    """Handle channel management callbacks"""
    action = data.replace("channels_", "")
    lost = []
    if action in ("list", "remove", "signatures"):
        # Channels saved as @username by older versions move to their numeric id
        lost = await migrate_username_channels(getattr(context, 'bot', None), user.id)
    
    if action == "add":
        Database.update_user_session(user.id, BotStates.WAITING_CHANNEL_ID)
        await query.edit_message_text(
            "📺 <b>Add New Channel</b>\n\n"
            "<b>Easiest way:</b> forward me any post from your channel - "
            "I'll detect it automatically. 📩\n\n"
            "Or send the channel ID:\n"
            "• <code>@channelname</code> (public channels)\n"
            "• <code>-1001234567890</code> (private channels)\n\n"
            "<b>Before that, make sure:</b>\n"
            "1. You are an admin of the channel\n"
            "2. This bot is added as an admin with posting permission\n\n"
            "I'll verify both and send a self-deleting test post.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("❌ Cancel", callback_data="cancel")]]),
            parse_mode='HTML'
        )
        
    elif action == "signatures":
        # Pick which channel's signature to edit
        channels = Database.get_user_channels(user.id)
        keyboard = []
        for channel in channels:
            marker = " ✍️" if channel.get('signature') else ""
            keyboard.append([InlineKeyboardButton(
                f"📺 {channel['channel_name']}{marker}",
                callback_data=f"channels_sig_{channel['channel_id']}"
            )])
        keyboard.append([InlineKeyboardButton("🔙 Back", callback_data="main_channels")])
        await query.edit_message_text(
            "✍️ <b>Caption Signatures</b>\n\n"
            "A signature is appended to every post published to the channel - "
            "a channel link, hashtags, a call to subscribe.\n\n"
            "Channels marked ✍️ already have one. Pick a channel:",
            reply_markup=InlineKeyboardMarkup(keyboard),
            parse_mode='HTML'
        )

    elif action.startswith("sig_"):
        channel_id = action.replace("sig_", "")
        # SECURITY CHECK: channel id comes from callback data
        if not Database.user_has_channel(user.id, channel_id):
            await query.edit_message_text("❌ You don't have access to this channel.")
            return
        current = Database.get_channel_signature(user.id, channel_id)
        Database.update_user_session(user.id, BotStates.WAITING_CHANNEL_SIGNATURE, {'signature_channel_id': channel_id})
        current_text = f"<b>Current signature:</b>\n{html.escape(current)}\n\n" if current else "No signature set yet.\n\n"
        await query.edit_message_text(
            f"✍️ <b>Signature for this channel</b>\n\n"
            f"{current_text}"
            f"Send the new signature text (it will be appended to every "
            f"caption after a blank line), or send <code>-</code> to remove it.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("❌ Cancel", callback_data="cancel")]]),
            parse_mode='HTML'
        )

    elif action == "list":
        channels = Database.get_user_channels(user.id)
        if not channels:
            await query.edit_message_text("❌ No channels configured.")
            return
            
        message = "📺 <b>Your Channels:</b>\n\n"
        for i, channel in enumerate(channels, 1):
            message += f"{i}. 📺 Active\n"
            message += f"   <b>Name:</b> {html.escape(channel['channel_name'])}\n"
            message += f"   <b>ID:</b> {html.escape(channel['channel_id'])}\n\n"
        message += _lost_channels_note(lost)
            
        await query.edit_message_text(message, parse_mode='HTML')
        
    elif action == "remove":
        channels = Database.get_user_channels(user.id)
        if not channels:
            await query.edit_message_text("❌ No channels to remove.")
            return
            
        keyboard = []
        for channel in channels:
            keyboard.append([InlineKeyboardButton(
                f"🗑️ {channel['channel_name']}", 
                callback_data=f"remove_channel_{channel['channel_id']}"
            )])
        keyboard.append([InlineKeyboardButton("❌ Cancel", callback_data="channels_cancel")])
        
        reply_markup = InlineKeyboardMarkup(keyboard)
        await query.edit_message_text(
            "🗑️ <b>Remove Channel</b>\n\nSelect a channel to remove:",
            reply_markup=reply_markup,
            parse_mode='HTML'
        )
        

    elif action == "cancel":
        Database.update_user_session(user.id, BotStates.IDLE)
        await query.edit_message_text("❌ Channel management cancelled.")

async def _cancel_post_jobs(context, post_ids):
    """Remove the scheduler jobs of these posts (the scheduler skips deleted posts anyway)."""
    scheduler = context.application.bot_data.get('scheduler') if context and context.application else None
    if not scheduler:
        return
    for post_id in post_ids:
        try:
            if hasattr(scheduler, 'cancel_post_job'):
                await scheduler.cancel_post_job(post_id)
            elif scheduler.scheduler.get_job(f"post_{post_id}"):
                scheduler.scheduler.remove_job(f"post_{post_id}")
        except Exception as e:
            logger.error(f"Could not cancel job for post {post_id}: {e}")


async def handle_channel_selection(query, user, data, context=None):
    """Handle channel removal: ask for confirmation, then remove the channel and its pending posts"""
    if data.startswith("remove_channel_"):
        confirmed = data.startswith("remove_channel_confirm_")
        channel_id = data[len("remove_channel_confirm_"):] if confirmed else data[len("remove_channel_"):]
        
        # SECURITY CHECK: Verify user owns the channel before removal
        if not Database.user_has_channel(user.id, channel_id):
            logger.error(f"Security violation: User {user.id} attempted to remove channel {channel_id} they don't own")
            await query.edit_message_text(
                "❌ <b>Security Error</b>\n\nYou don't have permission to remove this channel.",
                parse_mode='HTML'
            )
            return
        
        channel = next((ch for ch in Database.get_user_channels(user.id) if ch['channel_id'] == channel_id), None)
        label = html.escape(channel['channel_name'] if channel else channel_id)
        
        if not confirmed:
            counts = Database.count_channel_pending_posts(user.id, channel_id)
            if counts['scheduled'] or counts['queued']:
                recurring = f" ({counts['recurring']} of them recurring)" if counts['recurring'] else ""
                posts_text = (f"This channel has <b>{counts['scheduled']} scheduled</b> and <b>{counts['queued']} queued</b> "
                              f"post{'s' if counts['scheduled'] + counts['queued'] != 1 else ''}{recurring}. "
                              "They will be deleted and never published.")
            else:
                posts_text = "This channel has no scheduled or queued posts."
            await query.edit_message_text(
                f"🗑️ <b>Remove this channel?</b>\n{label}\n\n{posts_text}",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("✅ Yes, remove", callback_data=f"remove_channel_confirm_{channel_id}"),
                     InlineKeyboardButton("❌ Keep it", callback_data="channels_cancel")]
                ]),
                parse_mode='HTML'
            )
            return
        
        # Delete the posts first, so a job that fires meanwhile finds nothing to publish
        deleted_ids = Database.delete_channel_pending_posts(user.id, channel_id)
        await _cancel_post_jobs(context, deleted_ids)
        success = Database.remove_user_channel(user.id, channel_id)
        
        # An upload step aimed at this channel cannot continue
        _, session_data = Database.get_user_session(user.id)
        if session_data and channel_id in (session_data.get('selected_channel_id'), session_data.get('channel_id')):
            Database.update_user_session(user.id, BotStates.IDLE)
        
        if success:
            deleted_text = (f"\n{len(deleted_ids)} scheduled/queued post{'s' if len(deleted_ids) != 1 else ''} "
                            f"for it {'were' if len(deleted_ids) != 1 else 'was'} deleted.") if deleted_ids else ""
            await query.edit_message_text(f"✅ Channel {label} removed.{deleted_text}", parse_mode='HTML')
        else:
            await query.edit_message_text(f"❌ Failed to remove channel {label}.", parse_mode='HTML')


async def channels_handler_inline(query, user):
    """Handle inline channels management"""
    channels = Database.get_user_channels(user.id)
    
    keyboard = []
    
    if channels:
        keyboard.append([InlineKeyboardButton("📋 View All Channels", callback_data="channels_list")])
        keyboard.append([InlineKeyboardButton("➕ Add New Channel", callback_data="channels_add"),
                         InlineKeyboardButton("🗑️ Remove Channel", callback_data="channels_remove")])
        keyboard.append([InlineKeyboardButton("✍️ Caption signatures", callback_data="channels_signatures"),
                         InlineKeyboardButton("⚙️ Publishing options", callback_data="chopt_list")])
        keyboard.append([InlineKeyboardButton("🗓 Posting schedule", callback_data="chs_list"),
                         InlineKeyboardButton("♻️ Reuse old posts", callback_data="evg_menu")])
    else:
        keyboard.append([InlineKeyboardButton("➕ Add Your First Channel", callback_data="channels_add")])
    
    keyboard.append([InlineKeyboardButton("🔙 Back to Menu", callback_data="back_to_main")])
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    if channels:
        message = f"📺 <b>Channel Management</b>\n\n" \
                 f"<b>Channels configured:</b> {len(channels)}\n\n" \
                 f"<b>Your Channels:</b>\n"
        
        for i, channel in enumerate(channels[:5], 1):
            message += f"{i}. 📺 {html.escape(channel['channel_name'])} ({html.escape(channel['channel_id'])})\n"
        
        if len(channels) > 5:
            message += f"... and {len(channels) - 5} more\n"
    else:
        message = "📺 <b>Channel Management</b>\n\n" \
                 "No channels configured yet.\n\n" \
                 "<b>Channel ID formats:</b>\n" \
                 "• @channelname (public)\n" \
                 "• -1001234567890 (private)\n\n" \
                 "You must be admin and add the bot as admin too."
    
    await query.edit_message_text(message, reply_markup=reply_markup, parse_mode='HTML')

async def stats_channels_handler(query, user):
    """Show channel selection for detailed stats"""
    channels = Database.get_user_channels(user.id)
    
    if not channels:
        await query.edit_message_text(
            "❌ <b>No channels configured!</b>\n\n"
            "Please add a channel first using /channels command.",
            parse_mode='HTML'
        )
        return
    
    keyboard = []
    for channel in channels:
        keyboard.append([InlineKeyboardButton(
            f"📺 {channel['channel_name']}", 
            callback_data=f"stats_channel_{channel['channel_id']}"
        )])
    
    keyboard.append([InlineKeyboardButton("🔙 Back to Stats", callback_data="main_stats")])
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    await query.edit_message_text(
        "<b>📺 Channel Details</b>\n\n"
        "Select a channel to view all posts and their schedules:",
        reply_markup=reply_markup,
        parse_mode='HTML'
    )

async def stats_channel_details_handler(query, user, channel_id):
    """Show detailed posts for a specific channel"""
    # SECURITY CHECK: Verify user owns the channel before showing details
    if not Database.user_has_channel(user.id, channel_id):
        logger.error(f"Security violation: User {user.id} attempted to view stats for channel {channel_id} they don't own")
        await query.edit_message_text(
            "❌ <b>Security Error</b>\n\nYou don't have access to this channel.",
            parse_mode='HTML'
        )
        return
    
    # Get channel info
    channels = Database.get_user_channels(user.id)
    channel = next((ch for ch in channels if ch['channel_id'] == channel_id), None)
    
    if not channel:
        await query.edit_message_text("❌ Channel not found!")
        return
    
    # Get all posts for this channel
    posts = Database.get_channel_posts(user.id, channel_id)
    
    if not posts:
        keyboard = [[InlineKeyboardButton("🔙 Back to Channels", callback_data="stats_channels")]]
        reply_markup = InlineKeyboardMarkup(keyboard)
        
        await query.edit_message_text(
            f"📺 {html.escape(channel['channel_name'])}\n\n"
            "No posts found for this channel.",
            reply_markup=reply_markup,
            parse_mode='HTML'
        )
        return
    
    # Group posts by status
    queued_posts = [p for p in posts if p['status'] == 'pending' and not p['scheduled_time']]
    scheduled_posts = [p for p in posts if p['status'] == 'pending' and p['scheduled_time']]
    posted_posts = [p for p in posts if p['status'] == 'posted']
    failed_posts = [p for p in posts if p['status'] == 'failed']
    
    # Build message
    message = f"📺 {html.escape(channel['channel_name'])}\n\n"
    message += "<b>📊 Summary:</b>\n"
    message += f"• Queued: {len(queued_posts)}\n"
    message += f"• Scheduled: {len(scheduled_posts)}\n" 
    message += f"• Posted: {len(posted_posts)}\n"
    message += f"• Failed: {len(failed_posts)}\n\n"
    
    # Show upcoming scheduled posts (first 10 - unbounded output exceeds
    # Telegram's 4096-char message limit and the send fails)
    if scheduled_posts:
        message += "<b>⏰ Upcoming Posts:</b>\n"
        for i, post in enumerate(scheduled_posts[:10]):
            try:
                from datetime import datetime
                scheduled_dt = datetime.fromisoformat(post['scheduled_time'])
                time_str = scheduled_dt.strftime("%m/%d %H:%M")
                media_icon = {'photo': '📸', 'video': '🎥', 'audio': '🎵', 'animation': '🎬', 'document': '📄', 'text': '📝'}.get(post['media_type'], '📁')

                desc = html.escape((post['description'] or "No description")[:60])

                message += f"{i+1}. {time_str} {media_icon} - {desc}\n"
            except (ValueError, TypeError, AttributeError):
                message += f"{i+1}. {post['scheduled_time']} - {post['media_type']}\n"
        if len(scheduled_posts) > 10:
            message += f"<i>... and {len(scheduled_posts) - 10} more</i>\n"
    
    # Create keyboard with navigation options
    keyboard = []
    
    # Add individual post management buttons for Mode 2 posts
    mode2_posts = [p for p in scheduled_posts if p['mode'] == 2]
    if mode2_posts:
        keyboard.append([InlineKeyboardButton("✏️ Edit Captioned Posts", callback_data=f"edit_mode2_{channel_id}")])
    
    if posted_posts:
        keyboard.append([InlineKeyboardButton("📰 Published posts", callback_data=f"publist_{channel_id}")])
    keyboard.extend([
        [InlineKeyboardButton("🔙 Back to Channels", callback_data="stats_channels")],
        [InlineKeyboardButton("📊 Back to Stats", callback_data="main_stats")]
    ])
    
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    await query.edit_message_text(message, reply_markup=reply_markup, parse_mode='HTML')

async def help_channel_posts_handler(query, user, channel_id):
    """Display scheduled posts for a specific channel"""
    # Get channel info
    channels = Database.get_user_channels(user.id)
    channel = next((ch for ch in channels if ch['channel_id'] == channel_id), None)
    
    if not channel:
        await query.edit_message_text("❌ Channel not found.")
        return
    
    # Get scheduled posts for this channel
    scheduled_posts = Database.get_pending_posts(user_id=user.id, channel_id=channel_id)
    scheduled_posts = [post for post in scheduled_posts if post['scheduled_time']]
    
    keyboard = [
        [InlineKeyboardButton("🗑 Delete a Post", callback_data=f"help_delete_post|{channel_id}|0")],
        [InlineKeyboardButton("🔙 Back to Channels", callback_data="help_scheduled_posts")],
        [InlineKeyboardButton("🏠 Back to Help", callback_data="main_help")]
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    if not scheduled_posts:
        message = f"""
📅 <b>Scheduled Posts for</b> {html.escape(channel['channel_name'])}

❌ No scheduled posts for this channel.

Use /mode1 or /mode2 to upload and schedule content.
"""
        await query.edit_message_text(message, reply_markup=reply_markup, parse_mode='HTML')
        return
    
    message = f"""
📅 <b>Scheduled Posts for</b> {html.escape(channel['channel_name'])}

<b>Total scheduled:</b> {len(scheduled_posts)} posts

"""
    
    # Sort posts by scheduled time
    scheduled_posts.sort(key=lambda x: x['scheduled_time'])

    # Cap the listing - an unbounded loop exceeds Telegram's 4096-char message
    # limit once there are more than a screenful of posts, and the send fails
    max_shown = 20
    for i, post in enumerate(scheduled_posts[:max_shown], 1):
        # Format date and time
        scheduled_dt = post['scheduled_time']
        date_str = scheduled_dt.strftime("%m/%d")
        time_str = scheduled_dt.strftime("%H:%M")

        # Get media type icon
        media_icons = {
            'photo': '📸',
            'video': '🎥',
            'audio': '🎵',
            'animation': '🎬',
            'document': '📄',
            'text': '📝',
        }
        media_icon = media_icons.get(post['media_type'], '📁')

        # Truncate long descriptions so the message stays under the size limit
        description = html.escape((post['description'] or 'No description')[:80])

        # Add recurring indicator
        recurring_indicator = " 🔄" if post['is_recurring'] else ""

        message += f"{i}. {media_icon} <b>{date_str} {time_str}</b>{recurring_indicator}\n"
        message += f"   ID: #{post['id']}\n"
        message += f"   {description}\n\n"

    if len(scheduled_posts) > max_shown:
        message += f"<i>... and {len(scheduled_posts) - max_shown} more posts</i>\n\n"

    message += "<b>💡 Tip:</b> Use /stats for detailed analytics"

    await query.edit_message_text(message, reply_markup=reply_markup, parse_mode='HTML')

async def start_caption_editing_for_channel(query, user, channel_id):
    """Start caption editing for a specific channel"""
    # SECURITY CHECK: Verify user owns the channel before editing captions
    if not Database.user_has_channel(user.id, channel_id):
        logger.error(f"Security violation: User {user.id} attempted to edit captions for channel {channel_id} they don't own")
        await query.edit_message_text(
            "❌ <b>Security Error</b>\n\nYou don't have access to this channel.",
            parse_mode='HTML'
        )
        return
    
    # Get scheduled posts for this channel
    scheduled_posts = Database.get_scheduled_posts_for_channel(user.id, channel_id)
    
    if not scheduled_posts:
        await query.edit_message_text(
            "📭 <b>No Scheduled Posts</b>\n\n"
            "No scheduled posts found for this channel.\n\n"
            "Use /schedule to schedule some posts first.",
            parse_mode='HTML'
        )
        return
    
    # Start with the first post (index 0)
    await show_post_for_caption_editing(query, user, channel_id, 0, scheduled_posts)

async def prompt_channel_selection_for_mode(update, user_id: int, channels: list, mode: int):
    """Show channel selection for mode setup"""
    keyboard = []
    for channel in channels:
        keyboard.append([InlineKeyboardButton(
            f"📺 {channel['channel_name']}", 
            callback_data=f"mode{mode}_channel_{channel['channel_id']}"
        )])
    keyboard.extend(several_channels_row(channels, mode))
    
    keyboard.append([InlineKeyboardButton("❌ Cancel", callback_data="cancel")])
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    mode_names = {1: "Bulk Upload", 2: "Individual Upload", 3: "Guided Captioning"}
    mode_name = mode_names.get(mode, "Upload")
    message = f"📺 <b>Select Channel for Mode {mode} ({mode_name}):</b>\n\n"
    for i, channel in enumerate(channels, 1):
        message += f"{i}. {html.escape(channel['channel_name'])}\n   ID: <code>{channel['channel_id']}</code>\n\n"
    
    await update.message.reply_text(message, reply_markup=reply_markup, parse_mode='HTML')

async def prompt_channel_selection_for_mode_inline(query, user_id: int, channels: list, mode: int):
    """Show channel selection for mode setup (inline version)"""
    keyboard = []
    for channel in channels:
        keyboard.append([InlineKeyboardButton(
            f"📺 {channel['channel_name']}", 
            callback_data=f"mode{mode}_channel_{channel['channel_id']}"
        )])
    keyboard.extend(several_channels_row(channels, mode))
    
    keyboard.append([InlineKeyboardButton("🔙 Back to Menu", callback_data="back_to_main")])
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    mode_names = {1: "Bulk Upload", 2: "Individual Upload", 3: "Guided Captioning"}
    mode_name = mode_names.get(mode, "Upload")
    message = f"📺 <b>Select Channel for Mode {mode} ({mode_name}):</b>\n\n"
    for i, channel in enumerate(channels, 1):
        message += f"{i}. {html.escape(channel['channel_name'])}\n   ID: <code>{channel['channel_id']}</code>\n\n"
    
    await query.edit_message_text(message, reply_markup=reply_markup, parse_mode='HTML')

async def handle_mode_channel_selection(query, user, mode, channel_id, extra_channel_ids=()):
    """Handle channel selection for mode setup.

    extra_channel_ids (Bulk and With captions only): more channels every upload of
    this session is also queued for, one post per channel sharing the same files.
    """
    try:
        logger.info(f"handle_mode_channel_selection called - User: {user.id}, Mode: {mode}, Channel: {channel_id}")
        
        # SECURITY CHECK: Verify user owns the channel before proceeding
        if not Database.user_has_channel(user.id, channel_id):
            logger.error(f"Security violation: User {user.id} attempted to access channel {channel_id} for mode {mode}")
            await query.edit_message_text(
                "❌ <b>Security Error</b>\n\nYou don't have access to this channel.",
                parse_mode='HTML'
            )
            return
        
        # Get channel info (now that we've verified ownership)
        channels = Database.get_user_channels(user.id)
        selected_channel = next((ch for ch in channels if ch['channel_id'] == channel_id), None)
        
        if not selected_channel:
            logger.warning(f"Channel {channel_id} not found for user {user.id} after security check")
            await query.edit_message_text("❌ Channel not found.")
            return
        
        # Entering a mode never deletes the queue: posts already queued for this
        # channel stay and new uploads are added to them. Only uploads an earlier
        # step left unsaved (e.g. an abandoned Guided upload) are discarded.
        _, previous_session = Database.get_user_session(user.id)
        discard_session_uploads(previous_session)
        queued_count = len(Database.get_pending_posts(user.id, channel_id=channel_id, unscheduled_only=True))
        queued_note = ""
        if queued_count:
            queued_note = (f"\n📦 This channel already has {queued_count} queued post{'s' if queued_count != 1 else ''} - "
                           f"new uploads are added to them and scheduled together.\n")
        channel_label = f"{html.escape(selected_channel['channel_name'])} ({html.escape(selected_channel['channel_id'])})"
        extras = [ch for ch in channels if ch['channel_id'] in set(extra_channel_ids) and ch['channel_id'] != channel_id]
        if extras and mode in (1, 2):
            channel_label += ("\n<b>Also queued for:</b> " + ", ".join(html.escape(ch['channel_name']) for ch in extras)
                              + "\n📢 Each upload becomes one post per channel.")
        extra_ids = [ch['channel_id'] for ch in extras] if mode in (1, 2) else []
        
        # Set up the mode with the selected channel
        if mode == 1:
            Database.update_user_session(user.id, BotStates.MODE1_PHOTOS, {
                'media_items': [],
                'start_time': datetime.now().isoformat(),
                'selected_channel_id': selected_channel['channel_id'],
                'extra_channel_ids': extra_ids,
            })
            
            message = f"""📸 <b>Bulk Upload</b>

<b>Target Channel:</b> {channel_label}
{queued_note}
Please send me all the photos you want to schedule. You can:
• Send photos one by one
• Send multiple photos as an album
• Send as many as you need

📝 Plain text you send can be queued as a text-only post.

When you're done uploading, use /schedule to set your posting schedule.
Use /cancel to abort this mode.

🔄 Ready to receive photos..."""
            
        elif mode == 2:
            Database.update_user_session(user.id, BotStates.MODE2_PHOTOS, {
                'media_items': [],
                'current_media_path': None,
                'start_time': datetime.now().isoformat(),
                'selected_channel_id': selected_channel['channel_id'],
                'extra_channel_ids': extra_ids,
            })
            
            message = f"""📝 <b>Upload with Captions</b>

<b>Target Channel:</b> {channel_label}
{queued_note}
Upload photos one by one with custom descriptions:

1. Send a photo
2. I'll ask for a description
3. Repeat for each photo
4. Use /finish when done
5. Then /schedule to set posting times

📝 Plain text you send can be queued as a text-only post.

Use /cancel to abort this mode.

📸 Send your first photo..."""
        
        else:  # mode == 3
            Database.update_user_session(user.id, BotStates.MODE3_UPLOADING, {
                'media_items': [],
                'start_time': datetime.now().isoformat(),
                'selected_channel_id': selected_channel['channel_id']
            })
            
            keyboard = [[InlineKeyboardButton("✅ Done Uploading", callback_data="mode3_done_uploading")]]
            reply_markup = InlineKeyboardMarkup(keyboard)
            
            message = f"""🎯 <b>Mode 3: Guided Captioning</b>

<b>Target Channel:</b> {channel_label}
{queued_note}
<b>Step 1: Upload all your media</b>

Send me all the photos/videos you want to schedule. When you're done, tap "Done Uploading" and I'll guide you through adding captions one by one with previews.

Use /cancel to abort this mode.

📸 Start uploading your media..."""
            
            await query.answer()
            await query.edit_message_text(message, reply_markup=reply_markup, parse_mode='HTML')
            return
        
        logger.info(f"About to edit message for user {user.id}, mode {mode}, channel {channel_id}")
        
        # First answer the callback to remove loading state
        try:
            await query.answer()
        except Exception as answer_error:
            logger.warning(f"Could not answer callback query: {answer_error}")
        
        # Then edit the message
        await query.edit_message_text(message, parse_mode='HTML')
        logger.info(f"Successfully edited message and set up mode {mode} for user {user.id} on channel {channel_id}")
        
    except Exception as e:
        logger.error(f"Error in handle_mode_channel_selection: {e}", exc_info=True)
        try:
            # Answer the callback first
            await query.answer("❌ Error setting up mode", show_alert=True)
        except Exception:
            pass
        
        try:
            await query.edit_message_text(f"❌ Error setting up mode: {e}")
        except Exception as e2:
            logger.error(f"Failed to send error message: {e2}")
            # Try sending a new message if editing fails
            try:
                await query.message.reply_text(f"❌ Error setting up mode: {e}")
            except Exception as e3:
                logger.error(f"Failed to send fallback message: {e3}")

async def show_channel_selection_menu(query, user):
    """Show channel selection menu for bulk edit"""
    posts = Database.get_scheduled_posts_for_channel(user.id)
    channels = Database.get_user_channels(user.id)
    
    # Group posts by channel
    posts_by_channel = {}
    for post in posts:
        channel_id = post['channel_id']
        if channel_id not in posts_by_channel:
            posts_by_channel[channel_id] = []
        posts_by_channel[channel_id].append(post)
    
    keyboard = []
    
    for channel_id, channel_posts in posts_by_channel.items():
        channel = next((ch for ch in channels if ch['channel_id'] == channel_id), None)
        channel_name = channel['channel_name'] if channel else f"Channel {channel_id}"
        keyboard.append([InlineKeyboardButton(
            f"📺 {channel_name} ({len(channel_posts)} posts)", 
            callback_data=f"bulkedit_channel_{channel_id}"
        )])
    
    keyboard.append([InlineKeyboardButton("🔙 Back", callback_data="bulkedit_back")])
    keyboard.append([InlineKeyboardButton("❌ Cancel", callback_data="back_to_main")])
    
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    message = """
🔄 <b>Select Posts by Channel</b>

Choose which channel's posts you want to redistribute:
"""
    
    await query.edit_message_text(message, reply_markup=reply_markup, parse_mode='HTML')

async def handle_bulk_edit_mode_channel_selection(query, user, mode, channel_id):
    """Handle selection of posts from specific mode and channel for bulk editing"""
    posts = Database.get_scheduled_posts_for_channel(user.id, channel_id)
    channels = Database.get_user_channels(user.id)
    
    # Filter posts by mode and channel
    filtered_posts = []
    mode_name = ""
    
    # Get channel name
    channel = next((ch for ch in channels if ch['channel_id'] == channel_id), None)
    # Raw text: prompt_bulk_edit_settings escapes it for its HTML heading
    channel_name = channel['channel_name'] if channel else f"Channel {channel_id}"
    
    if mode == "mode1":
        mode_name = f"Mode 1 Posts from {channel_name}"
        for post in posts:
            if (not post.get('is_recurring') and 
                not post.get('batch_id') and 
                (not post.get('description') or len(post['description']) <= 50)):
                filtered_posts.append(post)
    
    elif mode == "mode2":
        mode_name = f"Mode 2 Posts from {channel_name}"
        for post in posts:
            if (not post.get('is_recurring') and 
                not post.get('batch_id') and 
                post.get('description') and len(post['description']) > 50):
                filtered_posts.append(post)
    
    elif mode == "recurring":
        mode_name = f"Recurring Posts from {channel_name}"
        for post in posts:
            if post.get('is_recurring'):
                filtered_posts.append(post)
    
    elif mode == "multibatch":
        mode_name = f"Multi-batch Posts from {channel_name}"
        for post in posts:
            if post.get('batch_id'):
                filtered_posts.append(post)
    
    if not filtered_posts:
        await query.answer("❌ No posts found for this mode and channel combination!", show_alert=True)
        return
    
    await prompt_bulk_edit_settings(query, user, filtered_posts, mode_name)

async def show_channel_overdue_posts(query, user, channel_id: str):
    """Show individual overdue posts for a specific channel"""
    overdue_posts = Database.get_overdue_posts(user.id, channel_id)
    
    if not overdue_posts:
        keyboard = [
            [InlineKeyboardButton("🔄 Refresh", callback_data="overdue_refresh")],
            [InlineKeyboardButton("🔙 Back", callback_data="overdue_main")]
        ]
        reply_markup = InlineKeyboardMarkup(keyboard)
        
        await query.edit_message_text(
            "✅ <b>No Overdue Posts</b>\n\n"
            "This channel has no overdue posts.",
            reply_markup=reply_markup,
            parse_mode='HTML'
        )
        return
    
    # Get channel name
    user_channels = Database.get_user_channels(user.id)
    channel_name = channel_id
    for channel in user_channels:
        if channel['channel_id'] == channel_id:
            channel_name = channel['channel_name']
            break
    
    # Create keyboard with individual post controls
    keyboard = []
    
    for i, post in enumerate(overdue_posts[:10]):  # Limit to 10 posts to avoid message size issues
        post_id = post['id']
        
        # Add buttons for each post
        keyboard.append([
            InlineKeyboardButton(f"📬 Post #{post_id}", callback_data=f"overdue_post_{post_id}"),
            InlineKeyboardButton(f"🔄 Reschedule #{post_id}", callback_data=f"overdue_reschedule_{post_id}")
        ])
    
    # Add bulk actions for this channel
    keyboard.extend([
        [
            InlineKeyboardButton(f"🔄 Reschedule All ({len(overdue_posts)})", callback_data=f"overdue_reschedule_channel_{channel_id}"),
            InlineKeyboardButton(f"📬 Post All ({len(overdue_posts)})", callback_data=f"overdue_post_channel_{channel_id}")
        ],
        [InlineKeyboardButton("🔙 Back to Channels", callback_data="overdue_main")]
    ])
    
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    message = f"""
📺 {html.escape(channel_name)} - <b>Overdue Posts</b>

<b>Total overdue:</b> {len(overdue_posts)}

For each post, you can:
• <b>Post</b> - Publish immediately
• <b>Reschedule</b> - Move to next available slot

Or use bulk actions for all posts in this channel.

<b>Individual Posts:</b>
"""
    
    await query.edit_message_text(message, reply_markup=reply_markup, parse_mode='HTML')


async def handle_editposts_channel_selection(query, user, channel_id):
    """Handle channel selection in edit posts menu"""
    try:
        logger.info(f"handle_editposts_channel_selection for user {user.id}, channel {channel_id}")
        
        # Verify user owns the channel
        if not Database.user_has_channel(user.id, channel_id):
            await query.edit_message_text("❌ You don't have access to this channel.")
            return
        
        # Get channel info
        channels = Database.get_user_channels(user.id)
        channel = next((ch for ch in channels if ch['channel_id'] == channel_id), None)
        channel_name = channel['channel_name'] if channel else channel_id
        
        # Get Mode 2 posts for this channel
        posts = Database.get_user_mode2_scheduled_posts(user.id, channel_id)
        
        if not posts:
            keyboard = [[InlineKeyboardButton("🔙 Back", callback_data="editposts_menu")]]
            reply_markup = InlineKeyboardMarkup(keyboard)
            
            await query.edit_message_text(
                f"✏️ <b>Edit Posts</b> - {html.escape(channel_name)}\n\n"
                "No scheduled Mode 2 posts found for editing.",
                reply_markup=reply_markup,
                parse_mode='HTML'
            )
            return
        
        # Store the posts in session for navigation
        post_ids = [p['id'] for p in posts]
        session_data = {
            'edit_channel_id': channel_id,
            'edit_post_ids': post_ids,
            'edit_current_index': 0
        }
        Database.update_user_session(user.id, BotStates.EDIT_POSTS_MENU, session_data)
        
        # Show first post
        await show_edit_post_details(query, user, posts[0], 0, len(posts), channel_name)
        
    except Exception as e:
        logger.error(f"Error in handle_editposts_channel_selection: {e}", exc_info=True)
        await query.edit_message_text(f"❌ Error loading posts: {e}")


# The handler modules call one another in cycles, so imports from sibling
# handler modules come last: when they run, everything above is defined.
from .content import buttons_label, several_channels_row
from .editing import show_edit_post_details, show_post_for_caption_editing
from .scheduling import prompt_bulk_edit_settings
