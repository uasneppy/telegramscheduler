"""
Post scheduler for handling automatic posting
"""

import asyncio
import logging
import os
from datetime import datetime, timedelta
from typing import Optional
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.date import DateTrigger
import pytz

from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import BadRequest, NetworkError, RetryAfter, TelegramError
from telegram.request import HTTPXRequest

from .database import Database
from .utils import (get_kyiv_timezone, get_current_kyiv_time, cleanup_old_media_files,
                    cleanup_empty_directories, escape_markdown)
from .web.housekeeping import purge_web_data
from config import BOT_TOKEN, DATA_DIR

logger = logging.getLogger(__name__)

# Late jobs are executed rather than dropped (APScheduler's default grace is
# 1 second, which silently discards any job that fires late)
MISFIRE_GRACE_SECONDS = 3600


def _failure_keyboard(post_id: int) -> InlineKeyboardMarkup:
    """Action buttons attached to failure notifications - the message that
    reports a problem should also carry the fix."""
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🔄 Retry now", callback_data=f"retry_post_{post_id}")],
        [InlineKeyboardButton("✏️ Manage posts", callback_data="main_editposts"),
         InlineKeyboardButton("🏠 Menu", callback_data="back_to_main")],
    ])

# Why a post whose send may have reached Telegram is not sent again
UNCERTAIN_DELIVERY_REASON = (
    "Sending timed out or the connection broke, so the post may already be in the channel "
    "- check, then press Retry"
)


def _request_never_sent(error: Exception) -> bool:
    """Whether a network error certainly happened before the request reached Telegram.

    python-telegram-bot's HTTPXRequest (20.x and 22.x) turns httpx.PoolTimeout and
    httpx.ConnectTimeout into TimedOut, and httpx.ConnectError into NetworkError,
    keeping the httpx error as __cause__. In all three no connection to Telegram
    carried the request. Read/write timeouts and errors on an open connection mean
    the request may have arrived, so they are not "never sent".
    """
    try:
        import httpx
    except ImportError:  # pragma: no cover - httpx is a python-telegram-bot dependency
        httpx = None
    cause = error.__cause__
    if httpx is not None and isinstance(cause, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)):
        return True
    # The pool-timeout TimedOut says so itself
    return 'request was *not* sent' in str(error).lower()


def _retry_after_seconds(error: RetryAfter) -> float:
    """RetryAfter.retry_after is an int (20.x) or, with PTB_TIMEDELTA set, a timedelta (22.x)."""
    import warnings
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")  # 22.x warns that the int form is deprecated
        value = error.retry_after
    return value.total_seconds() if isinstance(value, timedelta) else float(value)


def _uncertain_delivery_diagnosis(error: Exception) -> dict:
    """Diagnosis for a send whose outcome is unknown: not retried automatically."""
    return {
        'retry_possible': False,
        'wait_time': 0,
        'error_message': f"{UNCERTAIN_DELIVERY_REASON} ({error or type(error).__name__})",
        'solution': (
            "Sending was interrupted, so the post may already be in the channel. "
            "It was not sent again automatically. Check the channel, then press Retry only if it's missing."
        ),
        'user_action_required': True,
        'error_type': 'delivery_uncertain'
    }


def _next_recurring_time(last_time: Optional[datetime], interval_hours: int, now: datetime) -> datetime:
    """The next run of a recurring post: interval_hours after its last scheduled
    time on the Kyiv wall clock, so a daily 10:00 post stays at 10:00 across DST
    changes (adding a timedelta to a pytz datetime keeps the old UTC offset).
    A run that is already past moves on to the first slot of the same grid
    after now, so a late send neither drifts nor causes a burst of catch-up posts.
    """
    tz = get_kyiv_timezone()
    step = timedelta(hours=interval_hours)
    if last_time is None:
        last_time = now
    elif last_time.tzinfo is None:
        last_time = tz.localize(last_time)
    wall = last_time.astimezone(tz).replace(tzinfo=None) + step
    now_wall = now.astimezone(tz).replace(tzinfo=None)
    if wall <= now_wall:
        wall += step * ((now_wall - wall) // step + 1)
    next_time = tz.normalize(tz.localize(wall))
    while next_time <= now:  # only around the autumn overlap
        wall += step
        next_time = tz.normalize(tz.localize(wall))
    return next_time


class PostScheduler:
    def __init__(self, bot: Optional[Bot] = None):
        self.scheduler = AsyncIOScheduler(timezone=get_kyiv_timezone())

        if bot is not None:
            # Reuse the Application's already-initialized bot and its HTTP pool
            self.bot = bot
        else:
            # Fallback: standalone bot with its own pool sized for heavy uploads
            request = HTTPXRequest(
                connection_pool_size=50,   # Increased for heavy file posting
                pool_timeout=120.0,        # Extended timeout for large files
                read_timeout=600.0,        # 10 minutes for large file uploads
                write_timeout=600.0,       # 10 minutes for large file uploads
                connect_timeout=60.0       # 1 minute connection timeout
            )
            self.bot = Bot(token=BOT_TOKEN, request=request)

    def start(self):
        """Start the scheduler"""
        self.scheduler.start()
        logger.info("Post scheduler started")
        
        # Schedule existing pending posts
        self._schedule_existing_posts()
        
        # Schedule daily cleanup at 3 AM Kyiv time
        self.scheduler.add_job(
            self._daily_cleanup,
            'cron',
            hour=3,
            minute=0,
            timezone=get_kyiv_timezone(),
            id='daily_cleanup'
        )
        logger.info("Scheduled daily media cleanup at 3:00 AM Kyiv time")
        
        # Schedule hourly reminder check
        self.scheduler.add_job(
            self._check_and_send_reminders,
            'interval',
            hours=1,
            timezone=get_kyiv_timezone(),
            id='reminder_check'
        )
        logger.info("Scheduled hourly check for post reminders")
        
        # Schedule post monitoring every 5 minutes
        self.scheduler.add_job(
            self._monitor_scheduled_posts,
            'interval',
            minutes=5,
            timezone=get_kyiv_timezone(),
            id='post_monitor'
        )
        logger.info("Scheduled post monitoring every 5 minutes")

        # Daily notification digest at 9 AM Kyiv for users on 'digest' mode
        self.scheduler.add_job(
            self._send_daily_digests,
            'cron',
            hour=9,
            minute=0,
            timezone=get_kyiv_timezone(),
            id='daily_digest'
        )
        logger.info("Scheduled daily notification digest at 9:00 AM Kyiv time")
    
    def stop(self):
        """Stop the scheduler"""
        self.scheduler.shutdown()
        logger.info("Post scheduler stopped")
    
    def _schedule_existing_posts(self):
        """Schedule all existing pending posts from database"""
        # A crash mid-send can leave posts stuck in 'sending' - rescue them first
        Database.reset_stale_sending_posts(max_age_minutes=0)

        pending_posts = Database.get_pending_posts()

        current_time = get_current_kyiv_time()
        overdue_index = 0
        for post in pending_posts:
            if post['scheduled_time']:
                # Handle both timezone-aware and timezone-naive datetimes from database
                scheduled_time = post['scheduled_time']
                if scheduled_time.tzinfo is None:
                    # Database times without timezone info are assumed to be in Kyiv timezone
                    kyiv_tz = get_kyiv_timezone()
                    scheduled_time = kyiv_tz.localize(scheduled_time)

                if scheduled_time <= current_time:
                    # Post came due while the bot was down - send it shortly after
                    # startup (staggered) instead of waiting for the monitor. The new
                    # time is stored first, so the job's time and the row agree.
                    scheduled_time = current_time + timedelta(seconds=15 + overdue_index * 3)
                    overdue_index += 1
                    if not Database.reschedule_overdue_post(post['id'], scheduled_time):
                        logger.info(f"Post {post['id']} changed since it was read at startup - not rescheduled")
                        continue
                    logger.info(f"Post {post['id']} was overdue at startup; rescheduled for {scheduled_time}")

                self._schedule_single_post(post['id'], scheduled_time)
    
    async def schedule_posts(self, post_ids: list, scheduled_times: list):
        """Schedule multiple posts with delays to prevent connection pool exhaustion"""
        logger.info(f"schedule_posts called with {len(post_ids)} posts")
        
        if len(post_ids) != len(scheduled_times):
            raise ValueError("Number of posts and scheduled times must match")
        
        conn = Database.get_connection()
        cursor = conn.cursor()
        
        scheduled_count = 0
        for i, (post_id, scheduled_time) in enumerate(zip(post_ids, scheduled_times)):
            logger.info(f"Scheduling post {post_id} for {scheduled_time}")
            self._schedule_single_post(post_id, scheduled_time)
            
            # Verify job was created
            job_id = f"post_{post_id}"
            if self.scheduler.get_job(job_id):
                scheduled_count += 1
                logger.info(f"Job {job_id} confirmed in scheduler")
            else:
                logger.warning(f"Job {job_id} NOT found in scheduler after scheduling")
            
            # Update the database with the scheduled time
            cursor.execute(
                'UPDATE posts SET scheduled_time = ? WHERE id = ?',
                (scheduled_time.isoformat(), post_id)
            )
            
            # Add a small delay between scheduling operations to prevent overwhelming the connection pool
            if i < len(post_ids) - 1:  # Don't wait after the last one
                await asyncio.sleep(0.1)  # 100ms delay between scheduling operations
        
        conn.commit()
        conn.close()
        logger.info(f"Scheduled {len(post_ids)} posts")
    
    def _arm_job(self, post_id: int, scheduled_time: datetime):
        """Add (or replace) the post's job. The job carries the time it was armed
        for, so it sends nothing if the post was moved after that."""
        self.scheduler.add_job(
            self._post_to_channel,
            trigger=DateTrigger(run_date=scheduled_time),
            args=[post_id],
            kwargs={'scheduled_for': scheduled_time},
            id=f"post_{post_id}",
            replace_existing=True,
            misfire_grace_time=MISFIRE_GRACE_SECONDS
        )

    def _schedule_single_post(self, post_id: int, scheduled_time: datetime) -> bool:
        """Schedule a single post with proper timezone handling.

        Returns False (and leaves the post without a job) for a time that has
        already passed.
        """
        job_id = f"post_{post_id}"

        # Ensure scheduled_time is timezone-aware
        if scheduled_time.tzinfo is None:
            # If timezone-naive, assume it's in Kyiv timezone
            kyiv_tz = get_kyiv_timezone()
            scheduled_time = kyiv_tz.localize(scheduled_time)

        # Remove the existing job first: a post moved into the past must not
        # still go out at its old time
        if self.scheduler.get_job(job_id):
            self.scheduler.remove_job(job_id)

        # Check if the time is in the past
        current_time = get_current_kyiv_time()
        if scheduled_time <= current_time:
            logger.warning(f"Post {post_id} scheduled for past time {scheduled_time}, no job armed")
            return False

        # Add new job with timezone-aware datetime
        self._arm_job(post_id, scheduled_time)

        logger.info(f"Scheduled post {post_id} for {scheduled_time}")
        return True

    async def _post_to_channel(self, post_id: int, scheduled_for: Optional[datetime] = None):
        """Publish one post to its channel.

        scheduled_for is the time the post's job was armed for (None for a manual
        send). A send is repeated only when the request certainly never reached
        Telegram (connection not made, pool timeout) or Telegram asked to wait
        (flood control). When the outcome is unknown - e.g. a large upload whose
        response timed out - the post is marked failed instead, because a second
        send would put it in the channel twice. Nothing after a successful send
        leads back to sending.
        """
        # Atomically claim the post (pending -> sending). This prevents the monitor
        # from scheduling a second send while a slow upload is still in flight, and
        # a job whose post was moved after it was armed from sending it now.
        if not Database.claim_post_for_sending(post_id, scheduled_for):
            logger.warning(f"Post {post_id} not found, already being processed or moved - skipping")
            return

        # Small pause so a burst of posts doesn't hit the Telegram API at once
        await asyncio.sleep(1.0)

        max_retries = 3
        user_id = None
        file_path = None

        for attempt in range(max_retries + 1):
            send_started = False
            try:
                # Get complete post details from database using new get_post_by_id method
                post_data = Database.get_post_by_id(post_id)

                if not post_data or post_data['status'] not in ('pending', 'sending'):
                    logger.warning(f"Post {post_id} not found or already processed")
                    return

                file_path = post_data['file_path']
                media_type = post_data['media_type'] or 'photo'  # Default to photo for backward compatibility
                description = post_data['description']
                user_id = post_data['user_id']
                channel_id = post_data['channel_id']
                media_bundle_json = post_data['media_bundle_json']
                caption_entities_json = post_data.get('caption_entities')

                # Convert stored caption entities JSON back to MessageEntity objects
                caption_entities = None
                if caption_entities_json:
                    try:
                        import json
                        from telegram import MessageEntity
                        entities_data = json.loads(caption_entities_json)
                        caption_entities = [
                            MessageEntity(
                                type=e['type'],
                                offset=e['offset'],
                                length=e['length'],
                                url=e.get('url'),
                                language=e.get('language'),
                                custom_emoji_id=e.get('custom_emoji_id')
                            )
                            for e in entities_data
                        ]
                        logger.info(f"Post {post_id}: Restored {len(caption_entities)} caption entities")
                    except Exception as e:
                        logger.warning(f"Post {post_id}: Failed to parse caption_entities: {e}")
                        caption_entities = None

                # Debug logging for caption handling
                logger.info(f"Post {post_id}: Retrieved description='{description}', entities={len(caption_entities) if caption_entities else 0}")

                # Check if channel_id is provided
                if not channel_id:
                    logger.error(f"No channel specified for post {post_id}")
                    Database.mark_post_as_failed(post_id, "No channel specified")
                    await self.bot.send_message(
                        chat_id=user_id,
                        text=f"❌ Post #{post_id} failed: No channel specified. Please set up channels first."
                    )
                    return

                # SECURITY CHECK: Verify user owns the channel before posting
                if not Database.user_has_channel(user_id, channel_id):
                    error_msg = f"Security violation: User {user_id} does not own channel {channel_id}"
                    logger.error(f"SECURITY ALERT: Post {post_id} - {error_msg}")
                    Database.mark_post_as_failed(post_id, "Channel access denied - security violation")
                    await self.bot.send_message(
                        chat_id=user_id,
                        text=f"❌ Post #{post_id} failed: You don't have permission to post to this channel. Security violation detected."
                    )
                    return

                target_channel = channel_id

                # Append the channel's caption signature (if configured).
                # Skipped when it would push the caption past Telegram's
                # 1024-char limit; appending after the text keeps any
                # formatting entity offsets valid.
                signature = Database.get_channel_signature(user_id, channel_id)
                if signature:
                    base = description or ""
                    combined = f"{base}\n\n{signature}" if base else signature
                    if len(combined) <= 1024:
                        description = combined
                    else:
                        logger.warning(f"Post {post_id}: signature skipped (caption would exceed 1024 chars)")

                # Handle album posts separately (it records the outcome itself and
                # never sends twice)
                if media_type == 'album' and media_bundle_json:
                    send_started = True
                    await self._post_album_to_channel(post_id, media_bundle_json, description,
                                                      target_channel, user_id, caption_entities)
                    return

                # Convert stored relative paths to absolute data paths
                # Legacy posts stored "uploads/..." relative paths; new posts store absolute paths
                if not os.path.isabs(file_path):
                    actual_file_path = os.path.join(DATA_DIR, file_path)
                else:
                    actual_file_path = file_path

                # Check if file exists before trying to open it
                if not os.path.exists(actual_file_path):
                    logger.error(f"File not found for post {post_id}: {actual_file_path}")
                    Database.mark_post_as_failed(post_id, f"File not found: {actual_file_path}")
                    await self.bot.send_message(
                        chat_id=user_id,
                        text=f"❌ Post #{post_id} failed: Media file not found."
                    )
                    return

                # Send media to channel based on type
                # Use caption_entities for native Telegram formatting (bold/italic from menu)
                # No parse_mode when entities are absent to avoid HTML parsing issues with special chars like </3
                with open(actual_file_path, 'rb') as media_file:
                    send_started = True
                    if media_type == 'photo':
                        logger.info(f"Post {post_id}: Sending photo with caption='{description}' to {target_channel}")
                        await self.bot.send_photo(
                            chat_id=target_channel,
                            photo=media_file,
                            caption=description,
                            caption_entities=caption_entities
                        )
                    elif media_type == 'video':
                        logger.info(f"Post {post_id}: Sending video with caption='{description}' to {target_channel}")
                        await self.bot.send_video(
                            chat_id=target_channel,
                            video=media_file,
                            caption=description,
                            caption_entities=caption_entities
                        )
                    elif media_type == 'audio':
                        await self.bot.send_audio(
                            chat_id=target_channel,
                            audio=media_file,
                            caption=description,
                            caption_entities=caption_entities
                        )
                    elif media_type == 'animation':
                        await self.bot.send_animation(
                            chat_id=target_channel,
                            animation=media_file,
                            caption=description,
                            caption_entities=caption_entities
                        )
                    elif media_type in ['document', 'document_image', 'document_video']:
                        # Send as document to preserve original quality and file size
                        logger.info(f"Post {post_id}: Sending document with caption='{description}' to {target_channel}")
                        await self.bot.send_document(
                            chat_id=target_channel,
                            document=media_file,
                            caption=description,
                            caption_entities=caption_entities
                        )
                    else:
                        # Default to document for unknown types (preserves quality)
                        await self.bot.send_document(
                            chat_id=target_channel,
                            document=media_file,
                            caption=description,
                            caption_entities=caption_entities
                        )

            except TelegramError as e:
                error_msg = str(e)
                logger.error(f"Telegram error posting {post_id} (attempt {attempt + 1}/{max_retries + 1}): {error_msg}")

                if not send_started:
                    # Before the send only the failure notices above call Telegram,
                    # and the post's outcome is already stored
                    return

                # Diagnose the error and determine if retry is needed
                diagnosis = await self._diagnose_telegram_error(e, post_id)

                if diagnosis['retry_possible'] and attempt < max_retries:
                    wait_time = diagnosis.get('wait_time', 2 ** (attempt + 1))
                    logger.info(f"Will retry post {post_id} in {wait_time} seconds...")
                    await asyncio.sleep(wait_time)
                    continue
                # Final failure - notify user with diagnosis
                Database.mark_post_as_failed(post_id, diagnosis['error_message'])
                if user_id is not None:
                    await self._notify_post_failure(post_id, user_id, diagnosis)
                return

            except FileNotFoundError as e:
                logger.error(f"File not found for post {post_id}: {e}")
                Database.mark_post_as_failed(post_id, "File not found")
                if user_id is not None:
                    await self._notify_file_error(post_id, user_id, file_path)
                return

            except Exception as e:
                logger.error(f"Unexpected error posting {post_id} (attempt {attempt + 1}/{max_retries + 1}): {e}")

                if send_started:
                    # The send itself failed in an unexpected way: the post may be in
                    # the channel already, so it is not sent again
                    diagnosis = _uncertain_delivery_diagnosis(e)
                    Database.mark_post_as_failed(post_id, diagnosis['error_message'])
                    if user_id is not None:
                        await self._notify_post_failure(post_id, user_id, diagnosis)
                    return
                if attempt < max_retries:
                    wait_time = 2 ** (attempt + 1)  # Exponential backoff
                    logger.info(f"Will retry post {post_id} in {wait_time} seconds...")
                    await asyncio.sleep(wait_time)
                    continue
                Database.mark_post_as_failed(post_id, f"Unexpected error: {e}")
                if user_id is not None:
                    await self._notify_unexpected_error(post_id, user_id, str(e))
                return

            else:
                break

        # The post is in the channel. From here on nothing may send it again.
        logger.info(f"Successfully posted {post_id} to channel")
        try:
            is_recurring = await self._record_published_post(post_id, post_data, description)
        except Exception as e:
            logger.error(f"CRITICAL: Post {post_id} was sent to the channel but recording it failed: {e}")
            try:
                Database.mark_post_as_failed(
                    post_id,
                    f"Published to the channel, but saving the result failed ({e}). "
                    f"Check the channel before pressing Retry."
                )
            except Exception as db_err:
                logger.error(f"Post {post_id}: could not record the publish failure either: {db_err}")
            return

        # Notify user (only in 'all' mode - digest/errors-only users
        # get their summary from the daily digest instead)
        try:
            if Database.get_notify_mode(user_id) == 'all':
                recurring_text = " (recurring)" if is_recurring else ""
                await self.bot.send_message(
                    chat_id=user_id,
                    text=f"✅ Post #{post_id} has been successfully published to the channel!{recurring_text}"
                )
        except Exception as e:
            logger.warning(f"Could not notify user {user_id}: {e}")

    async def _record_published_post(self, post_id: int, post_data: dict, description) -> bool:
        """Store a successful send: the next run of a recurring post, or 'posted'.

        Returns whether the post is recurring.
        """
        # Check if this is a recurring post by querying the specific post
        conn = Database.get_connection()
        cursor = conn.cursor()
        cursor.execute('''
            SELECT is_recurring, recurring_interval_hours, recurring_end_date,
                   recurring_count, recurring_posted_count
            FROM posts
            WHERE id = ?
        ''', (post_id,))

        recurring_row = cursor.fetchone()
        conn.close()

        if recurring_row and recurring_row[0]:  # is_recurring is True
            is_recurring, interval_hours, end_date, total_count, posted_count = recurring_row
            current_post = {
                'id': post_id,
                'is_recurring': is_recurring,
                'recurring_interval_hours': interval_hours,
                'recurring_end_date': end_date,
                'recurring_count': total_count,
                'recurring_posted_count': posted_count,
                'scheduled_time': post_data['scheduled_time'],
                'user_id': post_data['user_id'],
                'file_path': post_data['file_path'],
                'media_type': post_data['media_type'],
                'description': description,
                'channel_id': post_data['channel_id']
            }
            await self._handle_recurring_post(current_post)
            return True

        # Mark as posted for non-recurring posts
        try:
            Database.mark_post_as_posted(post_id)
            logger.info(f"Post {post_id} marked as posted in DB")
        except Exception as db_err:
            logger.error(
                f"CRITICAL: Post {post_id} was sent to channel but could not be "
                f"marked as posted in DB: {db_err}. Retrying mark..."
            )
            Database.mark_post_as_posted(post_id)
            logger.info(f"Post {post_id} marked as posted on second attempt")
        return False

    def cancel_user_posts(self, user_id: int, clear_queue: bool = True):
        """Cancel all scheduled jobs for a user's posts.

        clear_queue=True also deletes the user's unscheduled queue (the /cancel
        command's behavior); pass False when the caller manages DB rows itself
        (e.g. /clearscheduled, which must not wipe the unscheduled queue).
        """
        pending_posts = Database.get_pending_posts(user_id)

        for post in pending_posts:
            job_id = f"post_{post['id']}"
            if self.scheduler.get_job(job_id):
                self.scheduler.remove_job(job_id)

        if clear_queue:
            Database.clear_user_posts(user_id)
        logger.info(f"Cancelled all posts for user {user_id} (clear_queue={clear_queue})")
    
    def get_scheduled_jobs_count(self) -> int:
        """Get number of scheduled jobs"""
        return len(self.scheduler.get_jobs())
    
    async def _daily_cleanup(self):
        """Perform daily cleanup of old media files"""
        try:
            logger.info("Starting daily media cleanup...")

            # Clean up old media files
            cleaned_files = cleanup_old_media_files()

            # Hard-delete soft-deleted posts and their media
            purged = Database.purge_deleted_posts()

            # Clean up empty directories
            cleaned_dirs = await cleanup_empty_directories()

            # Expired web board sign-in tokens and sessions, stale cached thumbnails
            web_purged = await asyncio.to_thread(purge_web_data)

            logger.info(
                f"Daily cleanup completed: {cleaned_files} files, {purged} deleted posts purged, "
                f"{cleaned_dirs} directories cleaned, {web_purged['auth_rows']} web auth rows and "
                f"{web_purged['thumbnails']} thumbnails purged"
            )
            
        except Exception as e:
            logger.error(f"Daily cleanup failed: {e}")
    
    async def _monitor_scheduled_posts(self):
        """Monitor scheduled posts and detect/recover from issues"""
        try:
            logger.info("Running scheduled post monitoring...")

            # Rescue posts stuck in 'sending' (e.g. process died mid-upload)
            Database.reset_stale_sending_posts(max_age_minutes=30)

            # Get posts that should have been posted but weren't
            overdue_posts = []
            try:
                # Get all users and check their overdue posts
                conn = Database.get_connection()
                cursor = conn.cursor()
                cursor.execute('SELECT DISTINCT user_id FROM posts WHERE status = "pending" AND scheduled_time IS NOT NULL')
                user_ids = [row[0] for row in cursor.fetchall()]
                conn.close()
                
                for user_id in user_ids:
                    user_overdue = Database.get_overdue_posts(user_id)
                    overdue_posts.extend(user_overdue)
            except Exception as e:
                logger.error(f"Error fetching overdue posts: {e}")
                
            # Also check for posts that have jobs but weren't detected as overdue
            job_posts = set()
            for job in self.scheduler.get_jobs():
                if job.id.startswith('post_'):
                    try:
                        # Extract the part after 'post_' and ensure it's a valid integer
                        post_id_str = job.id.replace('post_', '')
                        # Only process if it's actually a number (skip system jobs like 'post_monitor')
                        if post_id_str.isdigit():
                            post_id = int(post_id_str)
                            job_posts.add(post_id)
                    except ValueError:
                        # Skip invalid job IDs (like 'post_monitor', 'post_cleanup', etc.)
                        continue
            
            # Get all pending posts that should have active jobs
            conn = Database.get_connection()
            cursor = conn.cursor()
            cursor.execute('''
                SELECT id, scheduled_time FROM posts 
                WHERE status = 'pending' AND scheduled_time IS NOT NULL
            ''')
            pending_posts_with_times = cursor.fetchall()
            conn.close()
            
            for post_id, scheduled_time_str in pending_posts_with_times:
                if post_id not in job_posts and scheduled_time_str:
                    # Post has a scheduled time but no active job - reschedule it
                    try:
                        scheduled_time = datetime.fromisoformat(scheduled_time_str)
                        if scheduled_time.tzinfo is None:
                            kyiv_tz = get_kyiv_timezone()
                            scheduled_time = kyiv_tz.localize(scheduled_time)
                        
                        # Only reschedule if it's in the future
                        current_time = get_current_kyiv_time()
                        if scheduled_time > current_time:
                            self._schedule_single_post(post_id, scheduled_time)
                            logger.info(f"Rescheduled missing job for post {post_id}")
                    except Exception as e:
                        logger.error(f"Error rescheduling post {post_id}: {e}")
            
            if overdue_posts:
                logger.warning(f"Found {len(overdue_posts)} overdue posts")
                
                for post in overdue_posts:
                    post_id = post['id']
                    user_id = post['user_id']
                    scheduled_time = post['scheduled_time']
                    
                    # Check if job exists in scheduler
                    job_id = f"post_{post_id}"
                    job = self.scheduler.get_job(job_id)
                    
                    if not job:
                        # Check how many times this post has already been rescheduled.
                        # The list above may be stale: the web board (which writes from
                        # other threads) or the post's own job can have deleted,
                        # unscheduled, re-timed or claimed the post since. Every write
                        # below is conditional on the post still being pending and
                        # overdue, and 0 here means it no longer is - leave it as it is.
                        current_retry = Database.increment_retry_count(post_id)
                        max_monitor_reschedules = 5

                        if current_retry == 0:
                            logger.info(f"Post {post_id} changed since the overdue check - leaving it alone")
                        elif current_retry > max_monitor_reschedules:
                            # Post is stuck in a loop - give up and mark as failed
                            logger.error(
                                f"Post {post_id} has been rescheduled {current_retry} times without posting. "
                                f"Marking as failed to stop infinite loop."
                            )
                            failed = Database.fail_overdue_post(
                                post_id,
                                f"Exceeded max reschedule attempts ({max_monitor_reschedules}). "
                                f"Post fired but was never marked as sent — check file path and channel access."
                            )
                            if not failed:
                                logger.info(f"Post {post_id} changed since the overdue check - not marked failed")
                                continue
                            try:
                                await self.bot.send_message(
                                    chat_id=user_id,
                                    text=(
                                        f"❌ Post #{post_id} failed after {current_retry} retry attempts.\n\n"
                                        f"The post kept firing but was never confirmed as sent. "
                                        f"Please check that the media file still exists and that the bot "
                                        f"has permission to post to the channel."
                                    )
                                )
                            except Exception as e:
                                logger.error(f"Could not notify user {user_id} of post failure: {e}")
                        else:
                            # Job is missing - reschedule it
                            logger.error(
                                f"Post {post_id} has no scheduled job - rescheduling "
                                f"(attempt {current_retry}/{max_monitor_reschedules})"
                            )

                            # Schedule immediately with a small delay. The time is
                            # stored first and the job armed only if that write
                            # applied; a board change committing after it cancels or
                            # moves the job itself once its write is done.
                            new_time = get_current_kyiv_time() + timedelta(seconds=10)
                            if not Database.reschedule_overdue_post(post_id, new_time):
                                logger.info(f"Post {post_id} changed since the overdue check - not rescheduled")
                                continue
                            self._schedule_single_post(post_id, new_time)

                            # Only notify user on first reschedule to avoid spam
                            if current_retry == 1:
                                try:
                                    await self.bot.send_message(
                                        chat_id=user_id,
                                        text=f"⚠️ Post #{post_id} was delayed. Rescheduling for immediate posting.",
                                        parse_mode='Markdown'
                                    )
                                except Exception as e:
                                    logger.error(f"Could not notify user {user_id}: {e}")
                    else:
                        # Job exists but didn't execute - might be a scheduler issue
                        logger.warning(f"Post {post_id} has job but didn't execute")
            
            # Check scheduler health
            if not self.scheduler.running:
                logger.error("Scheduler is not running! Attempting restart...")
                self.scheduler.start()
            
            # Log monitoring stats
            job_count = len(self.scheduler.get_jobs())
            logger.info(f"Post monitor completed. Active jobs: {job_count}, Overdue posts: {len(overdue_posts)}")
            
        except Exception as e:
            logger.error(f"Error during post monitoring: {e}")
    
    async def _send_daily_digests(self):
        """Send the daily summary to users on 'digest' notification mode."""
        try:
            digests = Database.get_digest_data(hours=24)
            for user_id, counts in digests.items():
                try:
                    lines = ["📮 *Daily posting digest*", ""]
                    if counts['posted']:
                        lines.append(f"✅ Published in the last 24h: *{counts['posted']}*")
                    if counts['failed']:
                        lines.append(f"⚠️ Currently failed: *{counts['failed']}*")
                    keyboard = None
                    if counts['failed']:
                        keyboard = InlineKeyboardMarkup([
                            [InlineKeyboardButton("🔄 Review failed posts", callback_data="main_retry")]
                        ])
                    await self.bot.send_message(
                        chat_id=user_id,
                        text="\n".join(lines),
                        parse_mode='Markdown',
                        reply_markup=keyboard
                    )
                except Exception as e:
                    logger.warning(f"Could not send digest to user {user_id}: {e}")
            if digests:
                logger.info(f"Sent daily digests to {len(digests)} users")
        except Exception as e:
            logger.error(f"Error sending daily digests: {e}")

    async def _check_and_send_reminders(self):
        """Check for users with low post counts and send reminders"""
        try:
            logger.info("Checking for users who need post reminders...")
            
            # Get users who need reminders
            users_to_remind = Database.get_users_for_reminders()
            
            for user_id, post_count in users_to_remind:
                try:
                    # Get reminder settings for context
                    enabled, threshold, _ = Database.get_reminder_settings(user_id)
                    
                    # Send reminder message
                    message = (
                        f"⚠️ *Low Post Alert!*\n\n"
                        f"You currently have only *{post_count}* unscheduled posts remaining.\n\n"
                        f"Your reminder threshold is set to {threshold} posts.\n"
                        f"Consider uploading more content to maintain consistent posting!\n\n"
                        f"Use /mode1 or /mode2 to upload new posts.\n"
                        f"Use /settings to adjust reminder preferences."
                    )
                    
                    await self.bot.send_message(
                        chat_id=user_id,
                        text=message,
                        parse_mode='Markdown'
                    )
                    
                    # Update last reminder sent
                    Database.update_last_reminder_sent(user_id)
                    logger.info(f"Sent reminder to user {user_id} (posts: {post_count})")
                    
                except Exception as e:
                    logger.error(f"Error sending reminder to user {user_id}: {e}")
            
            if users_to_remind:
                logger.info(f"Sent reminders to {len(users_to_remind)} users")
            else:
                logger.info("No users need reminders at this time")
                
        except Exception as e:
            logger.error(f"Error during reminder check: {e}")

    async def _handle_recurring_post(self, post):
        """Handle recurring post logic after successful posting"""
        post_id = post['id']
        
        # Increment the posted count
        Database.increment_recurring_post_count(post_id)
        
        # Check if we should schedule the next occurrence
        should_continue = True
        
        # Check count limit
        if post['recurring_count'] and post['recurring_posted_count'] + 1 >= post['recurring_count']:
            should_continue = False
        
        # Check end date - parse string dates properly
        recurring_end_date = post['recurring_end_date']
        if recurring_end_date:
            # Handle string dates from database
            if isinstance(recurring_end_date, str):
                try:
                    recurring_end_date = datetime.fromisoformat(recurring_end_date)
                    if recurring_end_date.tzinfo is None:
                        recurring_end_date = get_kyiv_timezone().localize(recurring_end_date)
                except (ValueError, TypeError):
                    logger.warning(f"Could not parse recurring_end_date: {recurring_end_date}")
                    recurring_end_date = None
            
            if recurring_end_date and get_current_kyiv_time() >= recurring_end_date:
                should_continue = False
        
        if should_continue and post['recurring_interval_hours']:
            # Schedule next occurrence
            next_time = _next_recurring_time(
                post.get('scheduled_time'), post['recurring_interval_hours'], get_current_kyiv_time()
            )

            # Set the next occurrence and return the post to 'pending'
            # (it was claimed as 'sending' for this send)
            Database.reschedule_recurring_post(post_id, next_time)

            # Create new job for next occurrence
            self._arm_job(post_id, next_time)

            logger.info(f"Scheduled next recurring post {post_id} for {next_time}")
        else:
            # Mark as completed
            Database.mark_post_as_posted(post_id)
            logger.info(f"Recurring post {post_id} completed")

    async def _post_album_to_channel(self, post_id: int, media_bundle_json: str, description: str,
                                   target_channel: str, user_id: int, caption_entities=None):
        """Post an album (multiple media) to channel using sendMediaGroup"""
        open_files = []  # Track open file handles
        
        try:
            import json
            from telegram import InputMediaPhoto, InputMediaVideo
            
            # Parse media bundle
            media_bundle = json.loads(media_bundle_json)
            
            if not media_bundle or len(media_bundle) == 0:
                logger.error(f"Empty media bundle for album post {post_id}")
                Database.mark_post_as_failed(post_id, "Empty media bundle")
                return
            
            if len(media_bundle) > 10:
                logger.error(f"Album post {post_id} has {len(media_bundle)} items, exceeding Telegram's 10-item limit")
                Database.mark_post_as_failed(post_id, "Album too large (>10 items)")
                return
            
            # Prepare media group for Telegram
            media_group = []
            missing_files = []
            
            for i, media_item in enumerate(media_bundle):
                file_path = media_item['file_path']
                media_type = media_item['media_type']

                # Convert stored relative paths to absolute data paths
                # Legacy posts stored "uploads/..." relative paths; new posts store absolute paths
                if not os.path.isabs(file_path):
                    actual_file_path = os.path.join(DATA_DIR, file_path)
                else:
                    actual_file_path = file_path

                # Check if file exists
                if not os.path.exists(actual_file_path):
                    missing_files.append(actual_file_path)
                    continue

                # Open file and keep it open until after send_media_group
                f = open(actual_file_path, 'rb')
                open_files.append(f)
                
                # Determine InputMedia type for Telegram
                # No parse_mode to avoid HTML parsing issues with special chars like </3
                if media_type in ['photo', 'document_image']:
                    media_obj = InputMediaPhoto(
                        media=f,
                        caption=description if i == 0 else None,  # Caption only on first item
                        caption_entities=caption_entities if i == 0 else None
                    )
                elif media_type in ['video', 'document_video']:
                    media_obj = InputMediaVideo(
                        media=f,
                        caption=description if i == 0 else None,  # Caption only on first item
                        caption_entities=caption_entities if i == 0 else None
                    )
                else:
                    logger.warning(f"Unsupported media type for album: {media_type}, skipping")
                    f.close()  # Close the file since we're not using it
                    open_files.pop()  # Remove from tracking
                    continue
                
                media_group.append(media_obj)
            
            # Check for missing files
            if missing_files:
                error_msg = f"Missing files: {', '.join(missing_files)}"
                logger.error(f"Album post {post_id}: {error_msg}")
                Database.mark_post_as_failed(post_id, error_msg)
                await self.bot.send_message(
                    chat_id=user_id,
                    text=f"❌ Album post #{post_id} failed: Some media files not found."
                )
                return
            
            # Check if we have any valid media
            if not media_group:
                logger.error(f"No valid media found for album post {post_id}")
                Database.mark_post_as_failed(post_id, "No valid media files")
                await self.bot.send_message(
                    chat_id=user_id,
                    text=f"❌ Album post #{post_id} failed: No valid media files found."
                )
                return
            
            # Send media group to channel
            logger.info(f"Post {post_id}: Sending album with {len(media_group)} items to {target_channel}")
            logger.info(f"Post {post_id}: Album caption='{description}' on first media")
            
            await self.bot.send_media_group(
                chat_id=target_channel,
                media=media_group
            )
            
            # Mark post as successfully posted
            Database.mark_post_as_posted(post_id)

            # Set cleanup date for media files (7 days from now, Kyiv-aware)
            Database.set_post_cleanup_date(post_id, get_current_kyiv_time() + timedelta(days=7))

            logger.info(f"Album post {post_id} sent successfully with {len(media_group)} items")

            # Notify user (same as the single-post path; respects notify mode)
            try:
                if Database.get_notify_mode(user_id) == 'all':
                    await self.bot.send_message(
                        chat_id=user_id,
                        text=f"✅ Album post #{post_id} ({len(media_group)} items) has been successfully published to the channel!"
                    )
            except Exception as e:
                logger.warning(f"Could not notify user {user_id}: {e}")
            
        except Exception as e:
            logger.error(f"Failed to post album {post_id}: {e}")
            reason = f"Album posting error: {str(e)}"
            if isinstance(e, NetworkError) and not isinstance(e, BadRequest) and not _request_never_sent(e):
                # The album may be in the channel already - say so instead of inviting a blind retry
                reason = _uncertain_delivery_diagnosis(e)['error_message']
            Database.mark_post_as_failed(post_id, reason)
            await self.bot.send_message(
                chat_id=user_id,
                text=f"❌ Album post #{post_id} failed: {reason}"
            )
        finally:
            # Always close all opened files
            for f in open_files:
                try:
                    f.close()
                except Exception as e:
                    logger.warning(f"Error closing file {f.name}: {e}")

    async def cancel_post_job(self, post_id: int):
        """Cancel a scheduled job for a specific post"""
        job_id = f"post_{post_id}"
        try:
            if self.scheduler.get_job(job_id):
                self.scheduler.remove_job(job_id)
                logger.info(f"Cancelled job for post {post_id}")
            else:
                logger.debug(f"No job found to cancel for post {post_id}")
        except Exception as e:
            logger.error(f"Error cancelling job for post {post_id}: {e}")

    async def schedule_single_post(self, post_id: int, scheduled_time: datetime) -> bool:
        """Schedule a single post for a specific time; False if the time has passed (no job)"""
        try:
            armed = self._schedule_single_post(post_id, scheduled_time)
            logger.info(f"Scheduled single post {post_id} for {scheduled_time}")
            return armed
        except Exception as e:
            logger.error(f"Error scheduling single post {post_id}: {e}")
            raise

    async def _diagnose_telegram_error(self, error: Exception, post_id: int) -> dict:
        """Diagnose Telegram errors and provide actionable solutions"""
        error_msg = str(error).lower()
        
        diagnosis = {
            'retry_possible': False,
            'wait_time': 5,
            'error_message': str(error),
            'solution': None,
            'user_action_required': False
        }
        
        # Flood control: Telegram refused the request and says when to try again
        if isinstance(error, RetryAfter):
            diagnosis.update({
                'retry_possible': True,
                'wait_time': _retry_after_seconds(error) + 1,  # Add 1 second buffer
                'solution': 'Telegram API rate limit reached. Will automatically retry.',
                'error_type': 'rate_limit'
            })

        # Network errors (BadRequest is a NetworkError subclass but is Telegram's answer).
        # Retry only when the request never reached Telegram - otherwise the post may
        # already be in the channel and a retry would publish it twice.
        elif isinstance(error, NetworkError) and not isinstance(error, BadRequest):
            if _request_never_sent(error):
                diagnosis.update({
                    'retry_possible': True,
                    'wait_time': 10,
                    'solution': 'Could not connect to Telegram. Will automatically retry.',
                    'error_type': 'network_error'
                })
            else:
                diagnosis = _uncertain_delivery_diagnosis(error)

        # Rate limiting errors
        elif 'too many requests' in error_msg or 'retry after' in error_msg:
            # Extract wait time from error message if available
            import re
            match = re.search(r'retry after (\d+)', error_msg)
            wait_time = int(match.group(1)) if match else 30
            
            diagnosis.update({
                'retry_possible': True,
                'wait_time': wait_time + 1,  # Add 1 second buffer
                'solution': 'Telegram API rate limit reached. Will automatically retry.',
                'error_type': 'rate_limit'
            })
            
        # Bot blocked by user/channel
        elif 'bot was blocked' in error_msg or 'forbidden' in error_msg:
            diagnosis.update({
                'retry_possible': False,
                'solution': 'The bot has been blocked or removed from the channel. Please re-add the bot as an admin.',
                'user_action_required': True,
                'error_type': 'bot_blocked'
            })
            
        # Chat not found
        elif 'chat not found' in error_msg or 'chat_id is invalid' in error_msg:
            diagnosis.update({
                'retry_possible': False,
                'solution': 'Channel not found. Please verify the channel ID and ensure the bot is added as an admin.',
                'user_action_required': True,
                'error_type': 'chat_not_found'
            })
            
        # File size errors
        elif 'file too large' in error_msg or 'file size' in error_msg:
            diagnosis.update({
                'retry_possible': False,
                'solution': 'File size exceeds Telegram limit (50MB for bots). Please use a smaller file.',
                'user_action_required': True,
                'error_type': 'file_too_large'
            })
            
        # Other errors mentioning the network: Telegram answered, so nothing was posted
        elif 'network' in error_msg or 'timeout' in error_msg or 'connection' in error_msg:
            diagnosis.update({
                'retry_possible': True,
                'wait_time': 10,
                'solution': 'Network connectivity issue. Will automatically retry.',
                'error_type': 'network_error'
            })
            
        # Bad request errors
        elif 'bad request' in error_msg:
            if 'caption' in error_msg:
                diagnosis.update({
                    'retry_possible': False,
                    'solution': 'Caption is too long (max 1024 characters) or contains invalid formatting.',
                    'user_action_required': True,
                    'error_type': 'invalid_caption'
                })
            else:
                diagnosis.update({
                    'retry_possible': False,
                    'solution': 'Invalid request parameters. Please check the post content.',
                    'user_action_required': True,
                    'error_type': 'bad_request'
                })
        
        # Default case - retry with exponential backoff
        else:
            diagnosis.update({
                'retry_possible': True,
                'wait_time': 5,
                'solution': 'Unknown error occurred. Will attempt retry.',
                'error_type': 'unknown'
            })
        
        return diagnosis
    
    async def _notify_post_failure(self, post_id: int, user_id: int, diagnosis: dict):
        """Send detailed failure notification with actionable steps"""
        try:
            message = f"""
🚨 **Post #{post_id} Failed to Publish**

**Error Type:** {diagnosis.get('error_type', 'Unknown').replace('_', ' ').title()}
**Error:** {escape_markdown(diagnosis['error_message'][:200])}

**📋 Diagnosis:**
{diagnosis.get('solution', 'An unexpected error occurred.')}

"""
            
            if diagnosis.get('user_action_required'):
                message += """
**⚠️ Action Required:**
Please resolve the issue above and try again.
You can use /retry to attempt posting again.
"""
            else:
                message += """
**ℹ️ Status:**
The system has attempted automatic recovery but was unsuccessful.
"""
            
            message += f"""
**🔧 Troubleshooting Steps:**
1. Check if the bot is still admin in your channel
2. Verify channel ID is correct
3. Ensure file size is under 50MB
4. Check caption length (max 1024 chars)

Use /help for more assistance.
"""
            
            await self.bot.send_message(
                chat_id=user_id,
                text=message,
                parse_mode='Markdown',
                reply_markup=_failure_keyboard(post_id)
            )
        except Exception as e:
            logger.error(f"Failed to notify user {user_id} about post {post_id} failure: {e}")
    
    async def _notify_file_error(self, post_id: int, user_id: int, file_path: str = None):
        """Notify user about file-related errors"""
        try:
            message = f"""
🚨 **Post #{post_id} Failed - File Error**

**Problem:** The media file for this post could not be found.

**Possible Causes:**
• File was deleted after scheduling
• File path changed
• Storage issue

**File Path:** {file_path if file_path else 'Unknown'}

**💡 Solution:**
Please re-upload the media and schedule it again.
Use /mode1 or /mode2 to upload new content.
"""
            
            await self.bot.send_message(
                chat_id=user_id,
                text=message,
                parse_mode='Markdown',
                reply_markup=_failure_keyboard(post_id)
            )
        except Exception as e:
            logger.error(f"Failed to notify user {user_id} about file error: {e}")
    
    async def _notify_unexpected_error(self, post_id: int, user_id: int, error: str):
        """Notify user about unexpected errors"""
        try:
            message = f"""
⚠️ **Post #{post_id} Encountered an Issue**

An unexpected error occurred while trying to publish your post.

**Error Details:** {escape_markdown(error[:200])}

**🔄 What We Did:**
• Attempted automatic retry 3 times
• Checked network connectivity
• Verified post parameters

**📋 Next Steps:**
1. Check bot status with /start
2. Verify channel settings with /channels
3. Try posting manually with /retry
4. Contact support if issue persists

The post has been marked for manual review.
"""
            
            await self.bot.send_message(
                chat_id=user_id,
                text=message,
                parse_mode='Markdown',
                reply_markup=_failure_keyboard(post_id)
            )
        except Exception as e:
            logger.error(f"Failed to notify user {user_id} about unexpected error: {e}")
    
    async def reschedule_all_posts_from_today(self, user_id: int, start_hour: int, end_hour: int, interval_hours: int, channel_id: Optional[str] = None) -> int:
        """Reschedule all pending posts starting from today with custom hours"""
        try:
            # Cancel existing scheduled jobs first
            pending_posts = Database.get_pending_posts(user_id, channel_id)
            for post in pending_posts:
                job_id = f"post_{post['id']}"
                if self.scheduler.get_job(job_id):
                    self.scheduler.remove_job(job_id)
            
            # Reschedule in database
            rescheduled_count = Database.reschedule_all_posts_from_today(user_id, start_hour, end_hour, interval_hours, channel_id)
            
            if rescheduled_count > 0:
                # Re-add to scheduler with new times
                updated_posts = Database.get_pending_posts(user_id, channel_id)
                for post in updated_posts:
                    if post['scheduled_time']:
                        self._schedule_single_post(post['id'], post['scheduled_time'])
                
                logger.info(f"Rescheduled {rescheduled_count} posts for user {user_id}")
            
            return rescheduled_count
            
        except Exception as e:
            logger.error(f"Error rescheduling posts for user {user_id}: {e}")
            return 0
