"""Auto-split from the former bot/handlers.py - see __init__.py."""

import asyncio
import html
import json
import os
from datetime import datetime

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from ..content import ALBUM_ID_TYPES, is_too_big_error, too_big_to_download
from ..database import Database
from ..utils import generate_unique_filename, save_media
from ..states import BotStates
from .common import (
    caption_length_error, CAPTION_MAX_LENGTH, discard_unused_upload, entities_to_json,
    is_storage_quota_error, logger, signature_skip_note,
)


async def extract_and_save_media(update: Update, user_id: int, media_type: str) -> str:
    """Extract media from update message and save to disk"""
    message = update.message
    
    if media_type == 'photo':
        if not message.photo:
            return None
        media_file = message.photo[-1]
        filename = generate_unique_filename(f"photo_{media_file.file_id}.jpg")
    elif media_type == 'video':
        if not message.video:
            return None
        media_file = message.video
        filename = generate_unique_filename(f"video_{media_file.file_id}.mp4")
    elif media_type == 'audio':
        if not message.audio:
            return None
        media_file = message.audio
        filename = generate_unique_filename(f"audio_{media_file.file_id}.mp3")
    elif media_type == 'animation':
        if not message.animation:
            return None
        media_file = message.animation
        filename = generate_unique_filename(f"animation_{media_file.file_id}.gif")
    elif media_type in ['document', 'document_image', 'document_video']:
        if not message.document:
            return None
        media_file = message.document
        original_name = media_file.file_name or f"document_{media_file.file_id}"
        filename = generate_unique_filename(original_name)
        media_type = 'document'  # Normalize for storage
    else:
        return None
    
    file = await media_file.get_file()
    file_data = await file.download_as_bytearray()
    file_path = save_media(bytes(file_data), filename, media_type, user_id)
    
    return file_path

async def mode1_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /mode1 command - bulk photo upload"""
    if not update or not update.effective_user or not update.message:
        logger.error("Invalid update in mode1_handler")
        return
    
    user = update.effective_user
    
    # Check if user has channels configured
    channels = Database.get_user_channels(user.id)
    
    if not channels:
        await update.message.reply_text(
            "❌ <b>No channels configured!</b>\n\n"
            "Please add a channel first before uploading.",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("➕ Add a channel", callback_data="channels_add")],
                [InlineKeyboardButton("🏠 Menu", callback_data="back_to_main")]
            ]),
            parse_mode='HTML'
        )
        return
    
    # Note: We'll clear channel-specific posts after channel selection to ensure complete separation
    
    # Always ask user to select a channel
    await prompt_channel_selection_for_mode(update, user.id, channels, mode=1)
    
    # Send quality tip after channel selection
    await update.message.reply_text(
        "💡 <b>Quality Tip:</b> For uncompressed media that preserves original file size and quality, "
        "send your images and videos as documents instead of photos/videos.",
        parse_mode='HTML'
    )

async def mode2_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /mode2 command - individual photo upload"""
    if not update or not update.effective_user or not update.message:
        logger.error("Invalid update in mode2_handler")
        return
    
    user = update.effective_user
    
    # Check if user has channels configured
    channels = Database.get_user_channels(user.id)
    
    if not channels:
        await update.message.reply_text(
            "❌ <b>No channels configured!</b>\n\n"
            "Please add a channel first before uploading.",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("➕ Add a channel", callback_data="channels_add")],
                [InlineKeyboardButton("🏠 Menu", callback_data="back_to_main")]
            ]),
            parse_mode='HTML'
        )
        return
    
    # Note: We'll clear channel-specific posts after channel selection to ensure complete separation
    
    # Always ask user to select a channel
    await prompt_channel_selection_for_mode(update, user.id, channels, mode=2)
    
    # Send quality tip after channel selection
    await update.message.reply_text(
        "💡 <b>Quality Tip:</b> For uncompressed media that preserves original file size and quality, "
        "send your images and videos as documents instead of photos/videos.",
        parse_mode='HTML'
    )

async def media_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle media uploads, media groups, and text messages"""
    # Add null safety checks
    if not update or not update.effective_user or not update.message:
        logger.error("Invalid update object received in media_handler")
        return
        
    user = update.effective_user
    mode, session_data = Database.get_user_session(user.id)
    
    logger.info(f"Media handler called - User: {user.id}, Mode: {mode}")
    
    # While waiting for a channel ID, a forwarded channel post identifies the
    # channel directly - much easier than finding the -100... ID by hand
    if mode == BotStates.WAITING_CHANNEL_ID:
        forwarded_chat = None
        origin = getattr(update.message, 'forward_origin', None)
        if origin is not None and getattr(origin, 'chat', None) is not None:
            forwarded_chat = origin.chat
        if forwarded_chat is not None and forwarded_chat.type == 'channel':
            await handle_forwarded_channel(update, user, forwarded_chat, session_data)
            return

    # Check if this is part of a media group (album)
    media_group_id = update.message.media_group_id

    if media_group_id and mode == BotStates.MODE2_PHOTOS:
        logger.info(f"Processing media group {media_group_id} for user {user.id}")
        await handle_media_group(update, context, user, mode, session_data, media_group_id)
    # PRIORITY: Documents first (uncompressed media) before other media types
    elif update.message.document:
        logger.info(f"Processing document upload for user {user.id} (uncompressed)")
        # Check if document is an image, video, or other media type
        document = update.message.document
        mime_type = document.mime_type or ''
        
        if mime_type.startswith('image/'):
            logger.info(f"Uncompressed image document detected for user {user.id}")
            await handle_media_upload(update, context, user, mode, session_data, 'document_image')
        elif mime_type.startswith('video/'):
            logger.info(f"Uncompressed video document detected for user {user.id}")
            await handle_media_upload(update, context, user, mode, session_data, 'document_video')
        else:
            await handle_media_upload(update, context, user, mode, session_data, 'document')
    elif update.message.photo:
        logger.info(f"Processing photo upload for user {user.id} (compressed by Telegram)")
        await handle_media_upload(update, context, user, mode, session_data, 'photo')
    elif update.message.video:
        logger.info(f"Processing video upload for user {user.id}")
        await handle_media_upload(update, context, user, mode, session_data, 'video')
    elif update.message.audio:
        logger.info(f"Processing audio upload for user {user.id}")
        await handle_media_upload(update, context, user, mode, session_data, 'audio')
    elif update.message.animation:
        logger.info(f"Processing animation upload for user {user.id}")
        await handle_media_upload(update, context, user, mode, session_data, 'animation')
    elif update.message.text:
        logger.info(f"Processing text message for user {user.id}")
        await handle_text_message(update, context, user, mode, session_data)
    else:
        logger.warning(f"No valid media or text found in message from user {user.id}")

# Keep backward compatibility
async def handle_media_upload(update: Update, context: ContextTypes.DEFAULT_TYPE, 
                            user, mode: str, session_data: dict, media_type: str):
    """Handle media upload based on current mode"""
    
    logger.info(f"handle_media_upload called - User: {user.id}, Mode: {mode}, Media Type: {media_type}")
    
    # Check for batch modes first
    if mode in [BotStates.BATCH_MODE1_PHOTOS, BotStates.BATCH_MODE2_PHOTOS]:
        logger.info(f"Handling batch media upload for user {user.id}")
        await handle_batch_media_upload_wrapper(update, context, user, mode, session_data, media_type)
        return
    
    # Handle media replacement in edit posts menu
    if mode == BotStates.EDIT_POST_MEDIA:
        logger.info(f"Handling media replacement for user {user.id}")
        file_path = None
        try:
            file_path = await extract_and_save_media(update, user.id, media_type)
            if file_path:
                handled = await handle_editposts_media_input(update, user, file_path, media_type, session_data)
                if handled:
                    return
                await update.message.reply_text("No post is waiting for new media. Use /editposts to pick one.")
        except Exception as e:
            logger.error(f"Error handling media replacement: {e}", exc_info=True)
            await update.message.reply_text(f"❌ Error replacing media: {e}")
        # The file was not attached to any post
        discard_unused_upload(file_path)
        return
    
    # Handle Mode 3 uploading phase
    if mode == BotStates.MODE3_UPLOADING:
        logger.info(f"Handling Mode 3 media upload for user {user.id}")
        try:
            file_path = await extract_and_save_media(update, user.id, media_type)
            if file_path:
                await handle_mode3_media_upload(update, user, file_path, media_type, session_data)
                return
        except Exception as e:
            logger.error(f"Error handling Mode 3 media upload: {e}", exc_info=True)
            await update.message.reply_text(f"Error uploading media: {e}")
        return
    
    if mode not in [BotStates.MODE1_PHOTOS, BotStates.MODE2_PHOTOS, BotStates.RECURRING_MODE]:
        logger.warning(f"Invalid mode for media upload: {mode} for user {user.id}")
        if update.message:
            await update.message.reply_text(
                "Please pick an upload mode first - use /start and choose 'Bulk upload' or 'With captions' (or /mode1, /mode2)."
            )
        return
    
    try:
        logger.info(f"Starting media processing for user {user.id}, type: {media_type}")
        
        # Get the media file based on type
        if media_type == 'photo':
            if not update.message.photo:
                logger.error(f"No photo found in message for user {user.id}")
                return
            media_file = update.message.photo[-1]  # Get largest photo (still compressed by Telegram)
            original_filename = f"photo_{media_file.file_id}.jpg"
        elif media_type == 'video':
            if not update.message.video:
                logger.error(f"No video found in message for user {user.id}")
                return
            media_file = update.message.video
            original_filename = f"video_{media_file.file_id}.mp4"
        elif media_type == 'audio':
            if not update.message.audio:
                logger.error(f"No audio found in message for user {user.id}")
                return
            media_file = update.message.audio
            original_filename = f"audio_{media_file.file_id}.mp3"
        elif media_type == 'animation':
            if not update.message.animation:
                logger.error(f"No animation found in message for user {user.id}")
                return
            media_file = update.message.animation
            original_filename = f"animation_{media_file.file_id}.gif"
        elif media_type in ['document', 'document_image', 'document_video']:
            if not update.message.document:
                logger.error(f"No document found in message for user {user.id}")
                return
            media_file = update.message.document
            # Preserve original filename and extension for uncompressed media
            original_filename = f"uncompressed_{media_file.file_id}_{media_file.file_name or 'file'}"
        else:
            logger.error(f"Unsupported media type: {media_type}")
            if update.message:
                await update.message.reply_text("Unsupported media type.")
            return
        
        logger.info(f"Media file extracted: {original_filename} for user {user.id}")
        file_ids = (media_file.file_id, getattr(media_file, 'file_unique_id', None))
        
        if mode in (BotStates.MODE1_PHOTOS, BotStates.MODE2_PHOTOS) and too_big_to_download(media_file):
            # Bots can't download files over 20 MB, but can send them again by id
            await _queue_telegram_only(update, user, mode, media_type, session_data, file_ids)
            return
        
        try:
            file = await context.bot.get_file(media_file.file_id)
        except Exception as e:
            if mode in (BotStates.MODE1_PHOTOS, BotStates.MODE2_PHOTOS) and is_too_big_error(e):
                await _queue_telegram_only(update, user, mode, media_type, session_data, file_ids)
                return
            raise
        logger.info(f"Got file from Telegram API for user {user.id}")
        
        # Generate unique filename
        filename = generate_unique_filename(original_filename)
        logger.info(f"Generated filename: {filename} for user {user.id}")
        
        # Stream download and save media (optimized for heavy files)
        from bot.utils import save_media_streaming
        
        try:
            file_path = await save_media_streaming(file, filename, media_type, user.id)
            logger.info(f"Streamed media to: {file_path} for user {user.id}")
        except Exception as e:
            if is_storage_quota_error(e):
                raise  # a full download would be rejected the same way
            logger.error(f"Streaming failed, falling back to byte array download: {e}")
            # Fallback to traditional method for smaller files or if streaming fails
            file_data = await file.download_as_bytearray()
            logger.info(f"Downloaded file data ({len(file_data)} bytes) for user {user.id}")
            file_path = save_media(bytes(file_data), filename, media_type, user.id)
            logger.info(f"Saved media to: {file_path} for user {user.id}")
        
        if mode in (BotStates.MODE1_PHOTOS, BotStates.MODE2_PHOTOS):
            try:
                if mode == BotStates.MODE1_PHOTOS:
                    logger.info(f"Handling Mode 1 media for user {user.id}")
                    await handle_mode1_media(update, user, file_path, media_type, session_data, file_ids=file_ids)
                else:
                    logger.info(f"Handling Mode 2 media for user {user.id}")
                    await handle_mode2_media(update, user, file_path, media_type, session_data, file_ids=file_ids)
            finally:
                # A file whose post was never created (rejected caption, channel
                # removed, ...) would otherwise count toward the quota forever
                discard_unused_upload(file_path)
        elif mode == BotStates.RECURRING_MODE:
            logger.info(f"Handling Recurring mode media for user {user.id}")
            await handle_recurring_media(update, user, file_path, media_type, session_data)
            
    except Exception as e:
        logger.error(f"Error handling {media_type} upload for user {user.id}: {e}", exc_info=True)
        
        # Preserve user progress - don't clear session or existing uploads
        error_message = f"❌ Error processing this {html.escape(_display_type(media_type))}: {html.escape(str(e))}"
        
        # Add helpful context based on error type
        if "File is too big" in str(e):
            error_message += "\n\n💡 Bots can download files of at most 20 MB from Telegram (any file type). Send a smaller or compressed file."
            error_message += "\n\n✅ Your previous uploads are safe - continue with other files or proceed to scheduling."
        elif "Invalid" in str(e):
            error_message += "\n\n💡 File format may be corrupted or unsupported."
            error_message += "\n\n✅ Your previous uploads are safe - try another file or continue."
        else:
            error_message += "\n\n✅ Your previous uploads are safe - you can continue with other files or proceed to scheduling."
        
        # Show current progress and next steps based on mode
        if mode == BotStates.MODE1_PHOTOS:
            # Show current Mode 1 progress
            current_uploads = Database.get_pending_posts(user.id, channel_id=session_data.get('selected_channel_id'), unscheduled_only=True)
            if current_uploads:
                media_summary = {}
                for post in current_uploads:
                    media_type_key = post['media_type']
                    media_summary[media_type_key] = media_summary.get(media_type_key, 0) + 1
                
                error_message += f"\n\n<b>Queued for this channel ({len(current_uploads)} files):</b>\n"
                for media_type_key, count in media_summary.items():
                    icon = {'photo': '📸', 'video': '🎥', 'audio': '🎵', 'animation': '🎬', 'document': '📄', 'text': '📝'}.get(_display_type(media_type_key), '📁')
                    error_message += f"• {icon} {count} {html.escape(_display_type(media_type_key))}{'s' if count > 1 else ''}\n"
            
            error_message += "\n\n📤 Continue uploading more files or use /schedule when ready."
            
        elif mode == BotStates.MODE2_PHOTOS:
            # Show current Mode 2 progress
            current_uploads = Database.get_pending_posts(user.id, channel_id=session_data.get('selected_channel_id'), unscheduled_only=True)
            if current_uploads:
                error_message += f"\n\n<b>Queued for this channel ({len(current_uploads)} files):</b>"
                for i, post in enumerate(current_uploads[-3:], 1):  # Show last 3
                    icon = {'photo': '📸', 'video': '🎥', 'audio': '🎵', 'animation': '🎬', 'document': '📄', 'text': '📝'}.get(post['media_type'], '📁')
                    desc_preview = post['description'][:30] + "..." if post['description'] and len(post['description']) > 30 else post['description'] or "No description"
                    desc_preview = html.escape(desc_preview)
                    error_message += f"\n• {icon} {desc_preview}"
            
            error_message += "\n\n📤 Continue uploading more files or use /schedule when ready."
            
        elif mode == BotStates.RECURRING_MODE:
            error_message += "\n\n📤 Try uploading a different file for your recurring post."
        
        if update.message:
            await update.message.reply_text(error_message, parse_mode='HTML')

TELEGRAM_ONLY_NOTE = ("📦 Over 20 MB: bots can't download it, so it stays on Telegram and is "
                      "sent by its Telegram file id (no thumbnail on the board).")


async def _queue_telegram_only(update, user, mode, media_type, session_data, file_ids):
    """Queue a file too big for the bot to download: the post keeps only its Telegram file id."""
    logger.info(f"User {user.id}: {media_type} over the download limit, queued by file id")
    if mode == BotStates.MODE1_PHOTOS:
        await handle_mode1_media(update, user, None, media_type, session_data, file_ids=file_ids)
    else:
        await handle_mode2_media(update, user, None, media_type, session_data, file_ids=file_ids)


def _queued_total_note(user_id, channel_id, session_count):
    """A line naming the channel's whole queue when it holds more than this session's uploads.

    Picking a mode never clears the queue, so /schedule also takes posts queued
    for this channel earlier; the status says so instead of counting only this
    session's files.
    """
    if not channel_id:
        return ""
    queued = len(Database.get_pending_posts(user_id, channel_id=channel_id, unscheduled_only=True))
    if queued <= session_count:
        return ""
    return f"📦 {queued} posts queued for this channel in total (including earlier uploads)\n"

# Keep backward compatibility
async def handle_mode1_media(update: Update, user, file_path: str, media_type: str, session_data: dict,
                             file_ids=(None, None)):
    """Handle media upload in Mode 1 (bulk)"""
    
    # Get the selected channel from session data
    selected_channel_id = session_data.get('selected_channel_id')
    
    # DEFENSE IN DEPTH: Verify user still owns the channel from session data
    if selected_channel_id and not Database.user_has_channel(user.id, selected_channel_id):
        logger.error(f"Security violation: User {user.id} session contains channel {selected_channel_id} they don't own")
        await update.message.reply_text("❌ Security Error: Invalid channel in session. Please restart with /mode1.")
        return
    
    # Add media to database with the assigned channel (and any extra channels picked)
    channel_ids = upload_channel_ids(user.id, session_data) or [selected_channel_id]
    post_ids, skipped = add_post_copies(user.id, channel_ids, file_path, media_type=media_type, mode=1,
                                        file_id=file_ids[0], file_unique_id=file_ids[1])
    post_id = post_ids[0]
    
    # Update session data
    media_items = session_data.get('media_items', [])
    item = {
        'post_id': post_id,
        'file_path': file_path,
        'media_type': media_type,
        'uploaded_at': datetime.now().isoformat()
    }
    if len(post_ids) > 1:
        item['copy_ids'] = post_ids[1:]
    if not file_path:
        item['telegram_only'] = True
    media_items.append(item)
    
    session_data['media_items'] = media_items
    Database.update_user_session(user.id, BotStates.MODE1_PHOTOS, session_data)
    
    # Build a single live status message instead of one reply per file -
    # a 30-photo upload used to produce 30 bot messages of chat noise
    media_summary = {}
    for item in media_items:
        media_type_key = item['media_type']
        media_summary[media_type_key] = media_summary.get(media_type_key, 0) + 1

    summary_bits = []
    for media_type_key, count in media_summary.items():
        icon = {'photo': '📸', 'video': '🎥', 'audio': '🎵', 'animation': '🎬', 'document': '📄', 'text': '📝'}.get(
            media_type_key.replace('document_image', 'document').replace('document_video', 'document'), '📁')
        summary_bits.append(f"{icon} {count} {media_type_key.replace('document_', '')}{'s' if count > 1 else ''}")

    progress_text = (
        f"📥 <b>Received {len(media_items)} item{'s' if len(media_items) > 1 else ''}</b> "
        f"({', '.join(summary_bits)})\n"
        f"{_queued_total_note(user.id, selected_channel_id, len(media_items))}"
        f"{copies_note(user.id, channel_ids, skipped)}"
        f"{TELEGRAM_ONLY_NOTE + chr(10) if any(i.get('telegram_only') for i in media_items) else ''}\n"
        "Keep sending media, or:"
    )
    reply_markup = InlineKeyboardMarkup([
        [InlineKeyboardButton("📅 Schedule now", callback_data="upload_done"),
         InlineKeyboardButton("🔀 Shuffle", callback_data="queue_shuffle")],
        [InlineKeyboardButton("👁 Preview", callback_data="main_preview"),
         InlineKeyboardButton("🗑 Discard all", callback_data="upload_discard")],
    ])

    status_msg_id = session_data.get('upload_status_msg_id')
    edited = False
    if status_msg_id:
        try:
            await update.get_bot().edit_message_text(
                progress_text, chat_id=update.effective_chat.id,
                message_id=status_msg_id, reply_markup=reply_markup, parse_mode='HTML'
            )
            edited = True
        except Exception:
            edited = False  # message deleted / too old - send a fresh one

    if not edited:
        sent = await update.message.reply_text(progress_text, reply_markup=reply_markup, parse_mode='HTML')
        session_data['upload_status_msg_id'] = sent.message_id
        Database.update_user_session(user.id, BotStates.MODE1_PHOTOS, session_data)

# Keep backward compatibility
async def handle_mode2_media(update: Update, user, file_path: str, media_type: str, session_data: dict,
                             file_ids=(None, None)):
    """Handle media upload in Mode 2 (individual) - instant save with caption"""
    import json
    
    # Get caption from the message (if any)
    caption = update.message.caption if update.message.caption else None
    
    # Get caption entities (formatting like bold, italic, etc.) from Telegram's native formatting
    caption_entities = update.message.caption_entities
    caption_entities_json = None
    if caption_entities:
        # Serialize entities to JSON for storage
        caption_entities_json = json.dumps([
            {'type': e.type, 'offset': e.offset, 'length': e.length, 
             'url': e.url, 'user': e.user.id if e.user else None, 'language': e.language,
                     'custom_emoji_id': e.custom_emoji_id}
            for e in caption_entities
        ])
    
    # Debug logging for caption handling
    logger.info(f"Mode 2 media upload: User {user.id}, caption {len(caption or '')} chars, entities={len(caption_entities) if caption_entities else 0}")
    
    too_long = caption_length_error(caption)
    if too_long:
        # Not saved: the post would fail when published
        await update.message.reply_text(too_long + "\nResend the media with a shorter caption.", parse_mode='HTML')
        return
    
    # Get the selected channel from session data
    selected_channel_id = session_data.get('selected_channel_id')
    
    if not selected_channel_id:
        await update.message.reply_text("❌ No channel selected. Please use /mode2 to start again.")
        return
    
    # DEFENSE IN DEPTH: Verify user still owns the channel from session data
    if not Database.user_has_channel(user.id, selected_channel_id):
        logger.error(f"Security violation: User {user.id} session contains channel {selected_channel_id} they don't own")
        await update.message.reply_text("❌ Security Error: Invalid channel in session. Please restart with /mode2.")
        return
    
    # Save media instantly to database with caption entities for native formatting support
    channel_ids = upload_channel_ids(user.id, session_data) or [selected_channel_id]
    post_ids, skipped = add_post_copies(user.id, channel_ids, file_path, media_type=media_type,
                                        description=caption, mode=2, caption_entities=caption_entities_json,
                                        file_id=file_ids[0], file_unique_id=file_ids[1])
    post_id = post_ids[0]
    
    # Update session data with saved media
    media_items = session_data.get('media_items', [])
    item = {
        'post_id': post_id,
        'file_path': file_path,
        'media_type': media_type,
        'description': caption,
        'uploaded_at': datetime.now().isoformat()
    }
    if len(post_ids) > 1:
        item['copy_ids'] = post_ids[1:]
    if not file_path:
        item['telegram_only'] = True
    media_items.append(item)
    
    session_data['media_items'] = media_items
    # Keep user in MODE2_PHOTOS state for continued uploads
    Database.update_user_session(user.id, BotStates.MODE2_PHOTOS, session_data)
    
    # Format media type for display
    media_icon = {'photo': '📸', 'video': '🎥', 'audio': '🎵', 'animation': '🎬', 'document': '📄', 'text': '📝'}.get(media_type, '📁')
    # Escape markdown in user-provided caption to prevent parsing errors
    escaped_caption = html.escape(caption) if caption else None
    desc_text = f'"{escaped_caption}"' if escaped_caption else "no caption"
    
    # Show comprehensive progress for Mode 2
    media_summary = {}
    for item in media_items:
        media_type_key = item['media_type']
        media_summary[media_type_key] = media_summary.get(media_type_key, 0) + 1
    
    progress_text = f"✅ {media_icon} {media_type.replace('_', ' ').title()} saved with {desc_text}! ({len(media_items)} total)\n\n"
    progress_text += "<b>Ready to schedule:</b>\n"
    for media_type_key, count in media_summary.items():
        icon = {'photo': '📸', 'video': '🎥', 'audio': '🎵', 'animation': '🎬', 'document': '📄', 'text': '📝'}.get(_display_type(media_type_key), '📁')
        progress_text += f"• {icon} {count} {_display_type(media_type_key)}{'s' if count > 1 else ''}\n"
    
    progress_text += _queued_total_note(user.id, selected_channel_id, len(media_items))
    progress_text += copies_note(user.id, channel_ids, skipped)
    if not file_path:
        progress_text += TELEGRAM_ONLY_NOTE + "\n"
    progress_text += "\n📤 Send more media or use /schedule when ready."
    progress_text += signature_skip_note(user.id, selected_channel_id, caption)
    
    await update.message.reply_text(
        progress_text,
        parse_mode='HTML'
    )

# Seconds without a new album item before the album is processed (tests shorten it)
ALBUM_DEBOUNCE_SECONDS = 1.0

_MEDIA_ICONS = {'photo': '📸', 'video': '🎥', 'audio': '🎵', 'animation': '🎬', 'document': '📄', 'text': '📝'}


# Keep backward compatibility
async def handle_media_group(update: Update, context: ContextTypes.DEFAULT_TYPE, 
                           user, mode: str, session_data: dict, media_group_id: str):
    """Handle media group (album) uploads in Mode 2"""
    
    # Get or initialize media group tracking
    if 'media_groups' not in context.user_data:
        context.user_data['media_groups'] = {}
    
    # Track this message in the media group
    if media_group_id not in context.user_data['media_groups']:
        context.user_data['media_groups'][media_group_id] = {
            'messages': [],
            'processed': False,
            'last_update': asyncio.get_running_loop().time()
        }

    # Add this message to the group and refresh the debounce timer
    context.user_data['media_groups'][media_group_id]['messages'].append(update.message)
    context.user_data['media_groups'][media_group_id]['last_update'] = asyncio.get_running_loop().time()

    # Set a delay to process the complete group (Telegram sends group messages quickly)
    if not context.user_data['media_groups'][media_group_id]['processed']:
        # Schedule processing after a debounced delay to collect all messages
        task = asyncio.create_task(process_media_group_delayed(
            context, user, mode, session_data, media_group_id, ALBUM_DEBOUNCE_SECONDS
        ))
        # Surface exceptions - a bare fire-and-forget task swallows them silently
        task.add_done_callback(
            lambda t: (not t.cancelled()) and t.exception() and logger.error(
                f"Media group {media_group_id} processing failed: {t.exception()}", exc_info=t.exception()
            )
        )
        context.user_data['media_groups'][media_group_id]['processed'] = True


def album_upload_in_progress(context) -> bool:
    """True while an album the user sent is still being collected or downloaded."""
    user_data = getattr(context, 'user_data', None) if context else None
    return bool(user_data and user_data.get('media_groups'))


def _classify_group_item(message):
    """(media_file, media_type, filename, fits_in_album) for one album message, or None.

    Photos, videos and image/video documents go into the album (sendMediaGroup
    can mix those); any other item (a PDF, an audio file, ...) cannot share an
    album with them and is saved as a post of its own.
    """
    if message.photo:
        media_file = message.photo[-1]
        return media_file, 'photo', f"photo_{media_file.file_id}.jpg", True
    if message.video:
        media_file = message.video
        return media_file, 'video', f"video_{media_file.file_id}.mp4", True
    if message.document:
        media_file = message.document
        mime_type = media_file.mime_type or ''
        if mime_type.startswith('image/'):
            return media_file, 'document_image', f"doc_img_{media_file.file_id}_{media_file.file_name or 'image'}", True
        if mime_type.startswith('video/'):
            return media_file, 'document_video', f"doc_vid_{media_file.file_id}_{media_file.file_name or 'video'}", True
        return media_file, 'document', f"uncompressed_{media_file.file_id}_{media_file.file_name or 'file'}", False
    if message.audio:
        media_file = message.audio
        return media_file, 'audio', f"audio_{media_file.file_id}.mp3", False
    if message.animation:
        media_file = message.animation
        return media_file, 'animation', f"animation_{media_file.file_id}.gif", False
    return None


async def _download_group_item(context, user, media_file, media_type, original_filename) -> str:
    """Download one album item into the user's storage; returns its path."""
    file = await context.bot.get_file(media_file.file_id)
    filename = generate_unique_filename(original_filename)
    from bot.utils import save_media_streaming
    try:
        return await save_media_streaming(file, filename, media_type, user_id=user.id)
    except Exception as e:
        if is_storage_quota_error(e):
            raise  # a full download would be rejected the same way
        logger.error(f"Streaming failed, falling back to byte array download: {e}")
        file_data = await file.download_as_bytearray()
        return save_media(bytes(file_data), filename, media_type, user_id=user.id)


def _display_type(media_type):
    return media_type.replace('document_', '') if media_type.startswith('document_') else media_type


async def process_media_group_delayed(context, user, mode: str, session_data: dict,
                                    media_group_id: str, delay: float):
    """Process a complete media group after delay - create single unified post.

    The album's own caption (the one item that carries it) and its formatting
    become the post's caption; a caption typed while the album was still
    downloading takes its place. Items that cannot be in an album are saved as
    posts of their own, an album left with one item is saved as a normal post,
    and items that fail to download are named in the reply. The session is
    re-read when the posts are saved and only this album's fields are written,
    without changing the mode the user is in now.
    """
    # Debounce: wait until no new album item has arrived for `delay` seconds
    # (a fixed sleep splits slow-arriving albums into multiple posts)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 15.0  # hard cap so we never wait forever
    while loop.time() < deadline:
        group = context.user_data.get('media_groups', {}).get(media_group_id)
        if not group:
            return
        quiet_for = loop.time() - group['last_update']
        if quiet_for >= delay:
            break
        await asyncio.sleep(delay - quiet_for)

    if 'media_groups' not in context.user_data:
        return
        
    group_data = context.user_data['media_groups'].get(media_group_id)
    if not group_data:
        return
    
    try:
        await _save_media_group(context, user, session_data, group_data['messages'], media_group_id)
    finally:
        # Clean up the group tracking whatever happened
        context.user_data.get('media_groups', {}).pop(media_group_id, None)


async def _save_media_group(context, user, session_data, messages, media_group_id):
    """Download a collected album and save it as posts (see process_media_group_delayed)."""
    if not messages:
        return
    
    logger.info(f"Processing media group {media_group_id} with {len(messages)} items for user {user.id}")
    
    # Get the selected channel from session data
    selected_channel_id = session_data.get('selected_channel_id')
    
    if not selected_channel_id:
        # Send error to the first message in the group
        await messages[0].reply_text("❌ No channel selected. Please use /mode2 to start again.")
        return
    
    # Validate album constraints
    if len(messages) > 10:
        await messages[0].reply_text(
            "❌ <b>Album too large!</b>\n\n"
            f"Telegram albums support maximum 10 items, but you sent {len(messages)}.\n"
            "Please send 10 or fewer media files together.",
            parse_mode='HTML'
        )
        return
    
    album_items = []      # (message, file_path, media_type) that can share one album
    separate_items = []   # (message, file_path, media_type) saved as posts of their own
    failed = []           # (item number, what, reason)
    file_ids = {}         # id(message) -> (file_id, file_unique_id)
    telegram_only = 0     # items over 20 MB queued by their Telegram file id
    
    for number, message in enumerate(messages, 1):
        classified = _classify_group_item(message)
        if not classified:
            failed.append((number, "item", "not a photo, video, audio or document"))
            continue
        media_file, media_type, original_filename, fits_in_album = classified
        file_ids[id(message)] = (media_file.file_id, getattr(media_file, 'file_unique_id', None))
        try:
            if too_big_to_download(media_file):
                file_path = None
            else:
                file_path = await _download_group_item(context, user, media_file, media_type, original_filename)
        except Exception as e:
            if not is_too_big_error(e):
                logger.error(f"Error processing media group item {number} for user {user.id}: {e}")
                failed.append((number, _display_type(media_type), str(e)))
                continue
            file_path = None
        if file_path is None:
            # Too big to download: sent by file id. Only photos and videos can go
            # into an album by id; an image/video document becomes its own post.
            telegram_only += 1
            if fits_in_album and media_type not in ALBUM_ID_TYPES:
                media_type, fits_in_album = 'document', False
        (album_items if fits_in_album else separate_items).append((message, file_path, media_type))
        logger.info(f"Album item {number} ({media_type}): {file_path or 'by Telegram file id'}")
    
    # The album's caption: typed while it downloaded, else the one on the album itself
    typed_caption = context.user_data.pop('pending_album_caption', None)
    caption_message = next((m for m, _, _ in album_items if m.caption), None)
    caption, caption_entities = None, None
    caption_note = ""
    if typed_caption:
        caption, caption_entities = typed_caption['text'], typed_caption['entities']
    elif caption_message:
        if caption_length_error(caption_message.caption):
            caption_note = (f"⚠️ The album's caption is {len(caption_message.caption)} characters - over Telegram's "
                            f"{CAPTION_MAX_LENGTH} limit - so it was not saved.\n")
        else:
            caption = caption_message.caption
            caption_entities = entities_to_json(caption_message.caption_entities)
    
    created = []  # (post_id, media_type, description, album_size or None, file_path, copy ids)
    channel_ids = upload_channel_ids(user.id, session_data) or [selected_channel_id]
    skipped = set()
    
    def add_copies(file_path, **fields):
        ids, lost = add_post_copies(user.id, channel_ids, file_path, mode=2, **fields)
        skipped.update(lost)
        return ids
    
    try:
        main_post_id = None
        main_copy_ids = []
        if len(album_items) >= 2:
            media_bundle = []
            for message, file_path, media_type in album_items:
                bundle_item = {'file_path': file_path, 'media_type': media_type,
                               'original_caption': message.caption if message.caption else None}
                bundle_item['file_id'], bundle_item['file_unique_id'] = file_ids[id(message)]
                media_bundle.append(bundle_item)
            cover_path = next((path for _, path, _ in album_items if path), None)
            ids = add_copies(cover_path, media_type='album', description=caption,
                             media_bundle_json=json.dumps(media_bundle), caption_entities=caption_entities)
            main_post_id, main_copy_ids = ids[0], ids[1:]
            created.append((main_post_id, 'album', caption, len(album_items), cover_path, main_copy_ids))
        elif len(album_items) == 1:
            # sendMediaGroup needs 2-10 items: one item is a normal post
            message, file_path, media_type = album_items[0]
            fid, fuid = file_ids[id(message)]
            ids = add_copies(file_path, media_type=media_type, description=caption,
                             caption_entities=caption_entities, file_id=fid, file_unique_id=fuid)
            main_post_id, main_copy_ids = ids[0], ids[1:]
            created.append((main_post_id, media_type, caption, None, file_path, main_copy_ids))
        
        for message, file_path, media_type in separate_items:
            own_caption = message.caption if message.caption and not caption_length_error(message.caption) else None
            if message.caption and own_caption is None:
                caption_note += (f"⚠️ A {_display_type(media_type)}'s caption is over Telegram's "
                                 f"{CAPTION_MAX_LENGTH}-character limit, so it was saved without one.\n")
            fid, fuid = file_ids[id(message)]
            ids = add_copies(file_path, media_type=media_type, description=own_caption,
                             caption_entities=entities_to_json(message.caption_entities) if own_caption else None,
                             file_id=fid, file_unique_id=fuid)
            created.append((ids[0], media_type, own_caption, None, file_path, ids[1:]))
    except Exception:
        # No post may point at a half-saved album; files without a post are removed
        for _, file_path, _ in album_items + separate_items:
            discard_unused_upload(file_path)
        raise
    
    # Write back only this album's fields, into the session as it is now
    mode_now, session_now = Database.get_user_session(user.id)
    still_uploading = (mode_now == BotStates.MODE2_PHOTOS
                       and session_now.get('selected_channel_id') == selected_channel_id)
    if still_uploading and created:
        media_items = session_now.get('media_items', [])
        for post_id, media_type, description, album_size, file_path, copy_ids in created:
            item = {'post_id': post_id, 'file_path': file_path, 'media_type': media_type,
                    'description': description, 'uploaded_at': datetime.now().isoformat()}
            if album_size:
                item['album_size'] = album_size
            if copy_ids:
                item['copy_ids'] = copy_ids
            media_items.append(item)
        session_now['media_items'] = media_items
        if main_post_id:
            session_now['pending_album_post_id'] = main_post_id
            session_now['pending_album_copy_ids'] = main_copy_ids
            session_now['pending_album_items'] = len(album_items)
        Database.update_user_session(user.id, BotStates.MODE2_PHOTOS, session_now)
    
    # Tell the user what happened, item by item where it matters
    lines = []
    if len(album_items) >= 2:
        summary = {}
        for _, _, media_type in album_items:
            summary[_display_type(media_type)] = summary.get(_display_type(media_type), 0) + 1
        lines.append(f"✅ <b>Album created!</b> {len(album_items)} items ready to post as one")
        lines.append("")
        lines.append("<b>Album contents:</b>")
        for key, count in summary.items():
            lines.append(f"• {_MEDIA_ICONS.get(key, '📁')} {count} {key}{'s' if count > 1 else ''}")
    elif len(album_items) == 1:
        media_type = album_items[0][2]
        lines.append(f"✅ {_MEDIA_ICONS.get(_display_type(media_type), '📁')} Saved as a single "
                     f"{_display_type(media_type)} post (an album needs at least 2 photos or videos).")
    if separate_items:
        lines.append("")
        lines.append(f"📎 {len(separate_items)} file{'s' if len(separate_items) != 1 else ''} that can't go in a photo/video "
                     f"album {'were' if len(separate_items) != 1 else 'was'} saved as separate post{'s' if len(separate_items) != 1 else ''}:")
        for _, _, media_type in separate_items:
            lines.append(f"• {_MEDIA_ICONS.get(_display_type(media_type), '📁')} {_display_type(media_type)}")
    if failed:
        lines.append("")
        lines.append(f"❌ {len(failed)} item{'s' if len(failed) != 1 else ''} could not be saved:")
        for number, what, reason in failed:
            lines.append(f"• Item {number} ({html.escape(what)}): {html.escape(reason)}")
    if not created:
        lines.insert(0, "❌ Nothing from this album was saved.")
    elif len(channel_ids) > 1 or skipped:
        lines.append("")
        lines.append(copies_note(user.id, channel_ids, skipped).rstrip())
    if created and telegram_only:
        lines.append("")
        lines.append(f"{TELEGRAM_ONLY_NOTE} ({telegram_only} item{'s' if telegram_only != 1 else ''})")
    
    if main_post_id:
        lines.append("")
        if caption_note:
            lines.append(caption_note.rstrip())
        if caption:
            lines.append(f'📝 Caption: "{html.escape(caption)}"')
            note = signature_skip_note(user.id, selected_channel_id, caption)
            if note:
                lines.append(note.strip())
        if still_uploading:
            lines.append("💬 Send a caption now to " + ("replace this one" if caption else "add one")
                         + ", or use /schedule when ready.")
        else:
            lines.append("Saved to the queue; use /schedule when ready.")
    elif caption_note:
        lines.append("")
        lines.append(caption_note.rstrip())
    if typed_caption and not main_post_id:
        lines.append("")
        lines.append("ℹ️ The caption you typed was not used - no photo or video from the album was saved.")
    
    # Reply to the first message in the group
    await messages[0].reply_text("\n".join(lines), parse_mode='HTML')

async def finish_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /finish command for Mode 2 and batch modes"""
    user = update.effective_user
    mode, session_data = Database.get_user_session(user.id)
    
    # Check for batch modes first
    if mode in [BotStates.BATCH_MODE1_PHOTOS, BotStates.BATCH_MODE2_PHOTOS]:
        await batch_finish_handler(update, context)
        return
    
    if mode != BotStates.MODE2_PHOTOS:
        await update.message.reply_text(
            "This command is only available in Mode 2 or batch modes. Use /mode2 or /multibatch to start."
        )
        return
    
    media_items = session_data.get('media_items', [])
    
    if not media_items:
        await update.message.reply_text(
            "❌ No media uploaded yet. Upload some media first!"
        )
        return
    
    await update.message.reply_text(
        f"✅ <b>Upload Complete!</b>\n\n"
        f"You've uploaded {len(media_items)} media files with descriptions.\n"
        f"Use /schedule to set posting times.",
        parse_mode='HTML'
    )
    
    # Update session to idle
    Database.update_user_session(user.id, BotStates.IDLE)


# ============= MODE 3: GUIDED CAPTIONING HANDLERS =============

async def handle_mode3_media_upload(update: Update, user, file_path: str, media_type: str, session_data: dict):
    """Handle media upload during Mode 3 uploading phase"""
    media_items = session_data.get('media_items', [])
    
    media_items.append({
        'file_path': file_path,
        'media_type': media_type
    })
    
    session_data['media_items'] = media_items
    Database.update_user_session(user.id, BotStates.MODE3_UPLOADING, session_data)
    
    media_icon = {'photo': '📸', 'video': '🎥', 'audio': '🎵', 'animation': '🎬', 'document': '📄', 'text': '📝'}.get(media_type, '📁')
    
    keyboard = [[InlineKeyboardButton("✅ Done Uploading", callback_data="mode3_done_uploading")]]
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    await update.message.reply_text(
        f"{media_icon} Media {len(media_items)} uploaded!\n\n"
        f"Continue uploading or tap <b>Done Uploading</b> when ready to add captions.",
        reply_markup=reply_markup,
        parse_mode='HTML'
    )


async def handle_mode3_done_uploading(query, user):
    """Handle completion of Mode 3 uploading phase, start captioning"""
    mode, session_data = Database.get_user_session(user.id)
    
    if mode != BotStates.MODE3_UPLOADING:
        await query.answer("Not in Mode 3 uploading state.")
        return
    
    media_items = session_data.get('media_items', [])
    
    if not media_items:
        await query.answer("No media uploaded yet!")
        await query.edit_message_text(
            "❌ <b>No Media Uploaded</b>\n\n"
            "Please upload at least one photo or video first.",
            parse_mode='HTML'
        )
        return
    
    # Switch to captioning phase
    session_data['current_caption_index'] = 0
    Database.update_user_session(user.id, BotStates.MODE3_CAPTIONING, session_data)
    
    await query.answer()
    
    # Show first media for captioning
    await show_mode3_caption_prompt(query, user, session_data, 0)


async def handle_mode3_cancel(query, user):
    """Cancel Mode 3 and clean up"""
    mode, session_data = Database.get_user_session(user.id)
    
    media_items = session_data.get('media_items', [])
    
    # Clean up uploaded files that haven't been saved to database
    for item in media_items:
        if 'post_id' not in item:
            file_path = item.get('file_path')
            if file_path and os.path.exists(file_path):
                try:
                    os.remove(file_path)
                except:
                    pass
    
    # Reset session
    Database.update_user_session(user.id, BotStates.IDLE)
    
    await query.answer("Mode 3 cancelled")
    try:
        await query.message.delete()
    except:
        pass
    
    # Show main menu
    keyboard = [
        [InlineKeyboardButton("🔙 Back to Menu", callback_data="back_to_main")]
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    await query.message.chat.send_message(
        "❌ <b>Mode 3 Cancelled</b>\n\nUploaded media has been removed.",
        reply_markup=reply_markup,
        parse_mode='HTML'
    )


# The handler modules call one another in cycles, so imports from sibling
# handler modules come last: when they run, everything above is defined.
from .batches import batch_finish_handler, handle_batch_media_upload_wrapper
from .channels import handle_forwarded_channel, prompt_channel_selection_for_mode
from .editing import handle_editposts_media_input, show_mode3_caption_prompt
from .misc import handle_text_message
from .recurring import handle_recurring_media
from .content import add_post_copies, copies_note, upload_channel_ids
