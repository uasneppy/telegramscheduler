"""
Post scheduler for handling automatic posting
"""

import asyncio
import contextlib
import html
import json
import logging
import os
import time
from collections import deque
from datetime import datetime, timedelta
from typing import Optional
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.date import DateTrigger

from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import (BadRequest, ChatMigrated, Forbidden, NetworkError, RetryAfter,
                            TelegramError)
from telegram.request import HTTPXRequest

import config
from .content import (TEXT_MEDIA_TYPE, album_item_source, file_id_rejected, local_media_path,
                      post_send_markup, text_limit)
from .channel_options import (add_deletion, album_item_kwargs, album_kwargs, finish_deletion, get_deletion,
                              pending_deletions, postpone_deletion, publish_options, send_kwargs)
from . import evergreen
from .database import Database
from .utils import (get_kyiv_timezone, get_current_kyiv_time, cleanup_old_media_files,
                    cleanup_empty_directories, message_link)
from .web.housekeeping import purge_web_data
from config import BOT_TOKEN, DATA_DIR

logger = logging.getLogger(__name__)

# Late jobs are executed rather than dropped (APScheduler's default grace is
# 1 second, which silently discards any job that fires late)
MISFIRE_GRACE_SECONDS = 3600

# A post whose time has passed by the moment its job is armed goes out this soon
DUE_NOW_DELAY_SECONDS = 5

# Telegram's flood limits: about 20 messages a minute in one channel or group (and no
# more than one send a second there), about 30 messages a second overall. An album of N
# counts as N messages.
CHAT_MESSAGES_PER_MINUTE = 20
CHAT_MIN_SEND_GAP_SECONDS = 1.0
GLOBAL_MESSAGES_PER_SECOND = 25
# Catch-up (startup, monitor) arms overdue posts this far apart per message in a chat
CATCH_UP_SECONDS_PER_MESSAGE = 60 / CHAT_MESSAGES_PER_MINUTE
CATCH_UP_GLOBAL_GAP_SECONDS = 0.2
# Telegram may keep asking a post to wait; past this much waiting in total it fails
MAX_FLOOD_WAIT_SECONDS = 3600

# How long a getChatMember answer about a post's owner is trusted
OWNER_CHECK_TTL_SECONDS = 600
OWNER_DENIED_TTL_SECONDS = 60

# On shutdown, a send already uploading gets this long to finish (docker stop waits 10 s)
SHUTDOWN_UPLOAD_GRACE_SECONDS = 6

# Daily and periodic jobs run late rather than being skipped when the loop is busy
DAILY_JOB_GRACE_SECONDS = 3600
PERIODIC_JOB_GRACE_SECONDS = 300

# Auto-delete (channel options): overdue deletions run this soon after startup; a delete
# that hit flood control or network trouble is tried again, up to this many attempts
DELETION_CATCH_UP_DELAY_SECONDS = 20
DELETION_RETRY_BASE_SECONDS = 60
DELETION_MAX_ATTEMPTS = 5

ALLOWLIST_REASON = "This account is no longer allowed to use the bot, so the post was not published"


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


# Why a post found stuck in 'sending' is marked failed instead of being sent again
STUCK_SENDING_REASON = (
    "Sending was interrupted and the post may already be in the channel "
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


# (substrings of the lower-cased message, error_type, what the owner can do)
_REJECTION_KINDS = (
    (('chat not found', 'chat_id is invalid', 'peer_id_invalid', 'channel_private'),
     'chat_not_found',
     'Channel not found. Please verify the channel ID and ensure the bot is added as an admin.'),
    (('not enough rights', 'administrator rights', 'chat_write_forbidden', 'chat_admin_required',
      'have no rights'),
     'no_rights',
     "The bot doesn't have the rights to post this in the channel. Make it an admin with permission to post messages and media."),
    (('caption', 'parse entities', 'message is too long', 'text is too long', 'entity'),
     'invalid_caption',
     'The caption is too long (max 1024 characters) or its formatting is invalid. Shorten or fix the text.'),
    (('too large', 'too big'),
     'file_too_large',
     'The file is too large for Telegram (bots can upload up to 50 MB). Please use a smaller file.'),
    (('image_process_failed', 'photo_invalid', 'wrong file identifier', 'file must be non-empty',
      'wrong type of the web page content', 'failed to get http url content', 'invalid file',
      'wrong remote file', 'media', 'photo', 'video', 'document', 'file'),
     'invalid_media',
     "Telegram couldn't use this file (damaged, empty or in a format it doesn't accept). Replace the file and try again."),
)


def _rejection_diagnosis(error_msg: str) -> dict:
    """Diagnosis for a BadRequest: Telegram refused the request, so nothing was posted."""
    for needles, error_type, solution in _REJECTION_KINDS:
        if any(needle in error_msg for needle in needles):
            break
    else:
        error_type = 'bad_request'
        solution = 'Telegram refused this post. Please check the post content.'
    return {
        'retry_possible': False,
        'solution': solution,
        'user_action_required': True,
        'error_type': error_type,
    }


def _post_list(post_ids: list, limit: int = 20) -> str:
    """'#1, #2, #3' (and how many more past the limit)."""
    shown = ", ".join(f"#{post_id}" for post_id in post_ids[:limit])
    if len(post_ids) > limit:
        shown += f" and {len(post_ids) - limit} more"
    return shown


def _monitor_summary(delayed: list, failed: list) -> str:
    """One message for everything the monitor did with an owner's overdue posts."""
    parts = []
    if len(delayed) == 1:
        parts.append(f"⚠️ Post #{delayed[0]} was delayed. Rescheduling for immediate posting.")
    elif delayed:
        parts.append(
            f"⚠️ {len(delayed)} posts were delayed: {_post_list(delayed)}. "
            f"They are being posted now, a few seconds apart so the channel isn't flooded."
        )
    if len(failed) == 1:
        post_id, attempts = failed[0]
        parts.append(
            f"❌ Post #{post_id} failed after {attempts} retry attempts.\n\n"
            f"The post kept firing but was never confirmed as sent. "
            f"Please check that the media file still exists and that the bot "
            f"has permission to post to the channel."
        )
    elif failed:
        parts.append(
            f"❌ {len(failed)} posts failed after repeated retry attempts: "
            f"{_post_list([post_id for post_id, _ in failed])}.\n\n"
            f"They kept firing but were never confirmed as sent. "
            f"Please check that the media files still exist and that the bot "
            f"has permission to post to the channel."
        )
    return "\n\n".join(parts)


def _message_count(post: dict) -> int:
    """How many channel messages a post is: an album of N is N, anything else 1."""
    if post.get('media_type') == 'album' and post.get('media_bundle_json'):
        try:
            items = json.loads(post['media_bundle_json'])
        except (ValueError, TypeError):
            return 1
        if isinstance(items, list) and items:
            return min(len(items), 10)
    return 1


@contextlib.contextmanager
def _media_input(file_id, path):
    """What a send method takes as its media: the Telegram file id, else the open local file."""
    if file_id:
        yield file_id
        return
    with open(path, 'rb') as media_file:
        yield media_file


def _sent_messages(sent) -> list:
    """The Message objects a send returned (one, or a tuple for an album)."""
    if sent is None:
        return []
    messages = list(sent) if isinstance(sent, (list, tuple)) else [sent]
    return [m for m in messages if getattr(m, 'message_id', None) is not None]


def _as_chat_ref(channel_id):
    """A stored channel id as the Bot API takes it: numeric ids as int, @usernames as is."""
    text = str(channel_id)
    return int(text) if text.lstrip('-').isdigit() else text


async def _reuse_toggle(user_id, post_id, post_data, is_recurring) -> dict:
    """reply_markup for the "published" notice: a reuse toggle when the channel has reuse on."""
    try:
        marked = await asyncio.to_thread(evergreen.notice_toggle, user_id, post_id,
                                         post_data.get('channel_id'), is_recurring)
        if marked is not None:
            label = evergreen.REUSE_BUTTON_ON if marked else evergreen.REUSE_BUTTON_OFF
            button = InlineKeyboardButton(label, callback_data=f"evg_post_{post_id}")
            return {'reply_markup': InlineKeyboardMarkup([[button]])}
    except Exception as e:
        logger.warning(f"Post {post_id}: could not check the reuse setting: {e}")
    return {}


def _user_allowed(user_id) -> bool:
    """Whether ALLOWED_USER_IDS (read now, not at import) lets this user use the bot."""
    allowed = config.ALLOWED_USER_IDS
    return not allowed or user_id in allowed


def _parse_end_date(value) -> Optional[datetime]:
    if not value:
        return None
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except (ValueError, TypeError):
            logger.warning(f"Could not parse recurring_end_date: {value}")
            return None
    if value.tzinfo is None:
        value = get_kyiv_timezone().localize(value)
    return value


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

    def _runtime(self, name: str, factory):
        """Per-instance runtime state, created on first use (tests build the class without __init__)."""
        value = self.__dict__.get(name)
        if value is None:
            value = factory()
            self.__dict__[name] = value
        return value

    def start(self):
        """Start the scheduler"""
        self.scheduler.start()
        logger.info("Post scheduler started")
        
        # Schedule existing pending posts
        self._schedule_existing_posts()
        # Published posts waiting for their auto-delete
        self._schedule_existing_deletions()

        # Daily and periodic jobs run late (once) rather than not at all when the
        # event loop is busy at their time: APScheduler's default grace is 1 second
        daily = {'misfire_grace_time': DAILY_JOB_GRACE_SECONDS, 'coalesce': True}
        periodic = {'misfire_grace_time': PERIODIC_JOB_GRACE_SECONDS, 'coalesce': True}

        # Schedule daily cleanup at 3 AM Kyiv time
        self.scheduler.add_job(
            self._daily_cleanup,
            'cron',
            hour=3,
            minute=0,
            timezone=get_kyiv_timezone(),
            id='daily_cleanup',
            **daily
        )
        logger.info("Scheduled daily media cleanup at 3:00 AM Kyiv time")
        
        # Schedule hourly reminder check
        self.scheduler.add_job(
            self._check_and_send_reminders,
            'interval',
            hours=1,
            timezone=get_kyiv_timezone(),
            id='reminder_check',
            **periodic
        )
        logger.info("Scheduled hourly check for post reminders")
        
        # Schedule post monitoring every 5 minutes
        self.scheduler.add_job(
            self._monitor_scheduled_posts,
            'interval',
            minutes=5,
            timezone=get_kyiv_timezone(),
            id='post_monitor',
            **periodic
        )
        logger.info("Scheduled post monitoring every 5 minutes")

        # Daily check that the bot can still post in every channel with pending posts
        self.scheduler.add_job(
            self._check_channel_rights,
            'cron',
            hour=8,
            minute=30,
            timezone=get_kyiv_timezone(),
            id='daily_channel_check',
            **daily
        )
        logger.info("Scheduled daily channel rights check at 8:30 AM Kyiv time")

        # Daily notification digest at 9 AM Kyiv for users on 'digest' mode
        self.scheduler.add_job(
            self._send_daily_digests,
            'cron',
            hour=9,
            minute=0,
            timezone=get_kyiv_timezone(),
            id='daily_digest',
            **daily
        )
        logger.info("Scheduled daily notification digest at 9:00 AM Kyiv time")
    
    def stop(self):
        """Stop the scheduler (idempotent). Prefer stop_gracefully while the event loop runs."""
        if self.__dict__.get('_stopped'):
            return
        self.__dict__['_stopped'] = True
        try:
            self.scheduler.shutdown(wait=False)
        except Exception as e:  # already stopped
            logger.debug(f"Scheduler shutdown: {e}")
        logger.info("Post scheduler stopped")

    async def stop_gracefully(self, upload_grace_seconds: float = SHUTDOWN_UPLOAD_GRACE_SECONDS):
        """Stop publishing without losing a post: run before the bot's HTTP client closes.

        No new job fires. A post still in the pause before its send, waiting for its
        pacing slot or waiting out a RetryAfter never reached Telegram: its send is
        cancelled and the post returns to pending (the next start sends it). A send
        already uploading gets upload_grace_seconds to finish and be recorded; one
        still going after that is cancelled and left for the startup check.
        """
        if self.__dict__.get('_stopped'):
            return
        try:
            self.scheduler.pause()
        except Exception as e:
            logger.debug(f"Scheduler pause: {e}")
        sends = self._runtime('_sends', dict)
        for task, state in list(sends.items()):
            if state['phase'] == 'waiting':
                task.cancel()
        uploading = [task for task, state in sends.items() if state['phase'] == 'sending']
        if uploading:
            logger.info(f"Waiting up to {upload_grace_seconds}s for {len(uploading)} upload(s) to finish")
            await asyncio.wait(uploading, timeout=upload_grace_seconds)
        for task in list(sends):
            task.cancel()
        if sends:
            await asyncio.wait(list(sends), timeout=2)
        self.stop()
    
    def _fail_stuck_sending_posts(self, max_age_minutes: int):
        """Mark posts stuck in 'sending' failed (never resent); returns their (post_id, user_id)."""
        return Database.fail_stale_sending_posts(STUCK_SENDING_REASON, max_age_minutes=max_age_minutes)

    async def _notify_stuck_posts(self, stuck):
        """Tell each owner that a post stuck in 'sending' needs a check before Retry."""
        diagnosis = {
            'retry_possible': False,
            'wait_time': 0,
            'error_message': STUCK_SENDING_REASON,
            'solution': (
                "Sending this post was interrupted, so it may already be in the channel. "
                "It was not sent again automatically. Check the channel, then press Retry only if it's missing."
            ),
            'user_action_required': True,
            'error_type': 'delivery_uncertain'
        }
        for post_id, user_id in stuck:
            if _user_allowed(user_id):
                await self._notify_post_failure(post_id, user_id, diagnosis)

    @staticmethod
    def _catch_up_times(posts: list, start: datetime) -> dict:
        """Times for overdue posts that go out now, spread so no channel floods.

        posts are dicts with 'id', 'channel_id' and the media fields, oldest first.
        In each channel a post waits CATCH_UP_SECONDS_PER_MESSAGE for every message
        of the posts before it (an album of N counts N), so a channel gets about 20
        messages a minute; channels go out side by side, at least
        CATCH_UP_GLOBAL_GAP_SECONDS apart overall. Returns {post_id: time}.
        """
        chat_offset = {}
        times = {}
        last = None
        for post in posts:
            chat = str(post.get('channel_id'))
            offset = chat_offset.get(chat, 0.0)
            when = start + timedelta(seconds=offset)
            if last is not None and when < last + timedelta(seconds=CATCH_UP_GLOBAL_GAP_SECONDS):
                when = last + timedelta(seconds=CATCH_UP_GLOBAL_GAP_SECONDS)
            times[post['id']] = when
            last = max(last, when) if last is not None else when
            chat_offset[chat] = (when - start).total_seconds() + CATCH_UP_SECONDS_PER_MESSAGE * _message_count(post)
        return times

    def _schedule_existing_posts(self):
        """Schedule all existing pending posts from database"""
        # A crash mid-send leaves posts in 'sending': they may be in the channel
        # already, so they are marked failed (not resent) and their owners told
        stuck = self._fail_stuck_sending_posts(max_age_minutes=0)
        if stuck:
            self.scheduler.add_job(
                self._notify_stuck_posts,
                trigger=DateTrigger(run_date=get_current_kyiv_time() + timedelta(seconds=10)),
                args=[stuck],
                id='notify_stuck_sending',
                replace_existing=True,
                misfire_grace_time=MISFIRE_GRACE_SECONDS
            )

        pending_posts = Database.get_pending_posts()

        current_time = get_current_kyiv_time()
        kyiv_tz = get_kyiv_timezone()
        overdue = []
        for post in pending_posts:
            if post['scheduled_time']:
                # Handle both timezone-aware and timezone-naive datetimes from database
                scheduled_time = post['scheduled_time']
                if scheduled_time.tzinfo is None:
                    # Database times without timezone info are assumed to be in Kyiv timezone
                    scheduled_time = kyiv_tz.localize(scheduled_time)

                if scheduled_time <= current_time:
                    overdue.append(post)
                    continue
                self._schedule_single_post(post['id'], scheduled_time)

        # Posts that came due while the bot was down go out shortly after startup,
        # spread by size per channel so the catch-up stays within Telegram's flood
        # limits. The new time is stored first, so the job's time and the row agree.
        catch_up = self._catch_up_times(overdue, current_time + timedelta(seconds=15))
        for post in overdue:
            scheduled_time = catch_up[post['id']]
            if not Database.reschedule_overdue_post(post['id'], scheduled_time):
                logger.info(f"Post {post['id']} changed since it was read at startup - not rescheduled")
                continue
            logger.info(f"Post {post['id']} was overdue at startup; rescheduled for {scheduled_time}")
            self._schedule_single_post(post['id'], scheduled_time)
    
    async def schedule_posts(self, post_ids: list, scheduled_times: list) -> list:
        """Store the times of several posts, then arm their jobs. Returns the ids scheduled.

        All times are written in one short transaction that never spans an await,
        so the web board and the posts' own jobs can write meanwhile. Only posts
        still pending get a time and a job (one deleted meanwhile is skipped). A
        time that has passed by the moment its job is armed (it came due while the
        batch was being scheduled) is armed to go out right away.
        """
        logger.info(f"schedule_posts called with {len(post_ids)} posts")

        if len(post_ids) != len(scheduled_times):
            raise ValueError("Number of posts and scheduled times must match")

        times = dict(zip(post_ids, scheduled_times))
        stored = await asyncio.to_thread(Database.set_scheduled_times, list(times.items()))

        for i, post_id in enumerate(stored):
            scheduled_time = times[post_id]
            if scheduled_time.tzinfo is None:
                scheduled_time = get_kyiv_timezone().localize(scheduled_time)
            due_by = get_current_kyiv_time() + timedelta(seconds=DUE_NOW_DELAY_SECONDS)
            self._arm_job(post_id, max(scheduled_time, due_by))
            if i % 50 == 49:
                await asyncio.sleep(0)  # let other tasks run during a big batch

        skipped = len(times) - len(stored)
        logger.info(f"Scheduled {len(stored)} posts" + (f" ({skipped} no longer pending, skipped)" if skipped else ""))
        return stored
    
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
        (flood control, waited out without using up the post's retries). When the
        outcome is unknown - e.g. a large upload whose response timed out - the
        post is marked failed instead, because a second send would put it in the
        channel twice. Nothing after a successful send leads back to sending.

        Every outcome is written only while the post is still 'sending', so a post
        deleted meanwhile stays deleted. If the task is cancelled (shutdown) before
        the send started, the post goes back to pending.
        """
        # Atomically claim the post (pending -> sending). This prevents the monitor
        # from scheduling a second send while a slow upload is still in flight, and
        # a job whose post was moved after it was armed from sending it now.
        if not Database.claim_post_for_sending(post_id, scheduled_for):
            logger.warning(f"Post {post_id} not found, already being processed or moved - skipping")
            return

        sends = self._runtime('_sends', dict)
        task = asyncio.current_task()
        state = {'phase': 'waiting'}
        if task is not None:
            sends[task] = state
        try:
            await self._publish_claimed(post_id, state)
        except asyncio.CancelledError:
            if state['phase'] == 'waiting':
                # Nothing reached Telegram: the next start sends it
                if Database.release_sending_post(post_id):
                    logger.info(f"Post {post_id} was not sent before shutdown - back to pending")
            else:
                logger.warning(f"Post {post_id} was cancelled during its upload - left for the startup check")
            raise
        finally:
            if task is not None:
                sends.pop(task, None)

    async def _fail_and_notify(self, post_id: int, user_id, reason: str, notify) -> bool:
        """Mark a claimed post failed and, if that applied (it was not deleted meanwhile), tell its owner.

        notify is the (not yet awaited) coroutine that tells the owner; it is
        awaited only when the post was marked failed and the owner is still allowed.
        """
        if not Database.fail_sending_post(post_id, reason):
            logger.info(f"Post {post_id} changed during its send (deleted?) - not marked failed")
            notify.close()
            return False
        if user_id is None or not _user_allowed(user_id):
            notify.close()
            return True
        try:
            await notify
        except Exception as e:
            logger.error(f"Could not tell user {user_id} about post {post_id}: {e}")
        return True

    async def _publish_claimed(self, post_id: int, state: dict):
        """The body of _post_to_channel for a post this task has claimed."""
        # Small pause so a burst of posts doesn't hit the Telegram API at once
        await asyncio.sleep(1.0)

        max_retries = 3
        retries = 0
        flood_waited = 0.0
        user_id = None
        file_path = None
        album_media = None
        # Sent by Telegram file id until Telegram refuses the id; then from the local file
        id_refused = False
        sending_by_id = False

        while True:
            state['phase'] = 'waiting'
            send_started = False
            sending_by_id = False
            try:
                # Get complete post details from database using new get_post_by_id method
                post_data = Database.get_post_by_id(post_id)

                if not post_data or post_data['status'] != 'sending':
                    logger.warning(f"Post {post_id} was deleted or changed before it was sent - not sending")
                    return

                file_path = post_data['file_path']
                media_type = post_data['media_type'] or 'photo'  # Default to photo for backward compatibility
                description = post_data['description']
                user_id = post_data['user_id']
                channel_id = post_data['channel_id']
                media_bundle_json = post_data['media_bundle_json']
                caption_entities_json = post_data.get('caption_entities')

                if not await self._may_send(post_id, post_data):
                    return
                # The channel's publishing options with the post's own overrides
                options = publish_options(post_id, user_id, channel_id)

                # Convert stored caption entities JSON back to MessageEntity objects
                caption_entities = None
                if caption_entities_json:
                    try:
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
                    except Exception as e:
                        logger.warning(f"Post {post_id}: Failed to parse caption_entities: {e}")
                        caption_entities = None

                logger.info(f"Post {post_id}: caption {len(description or '')} chars, "
                            f"entities={len(caption_entities) if caption_entities else 0}")

                target_channel = channel_id

                # Append the channel's caption signature (if configured).
                # Skipped when it would push the caption past Telegram's
                # 1024-char limit; appending after the text keeps any
                # formatting entity offsets valid.
                signature = Database.get_channel_signature(user_id, channel_id)
                if signature:
                    base = description or ""
                    combined = f"{base}\n\n{signature}" if base else signature
                    if len(combined) <= text_limit(media_type):
                        description = combined
                    else:
                        logger.warning(f"Post {post_id}: signature skipped (text would exceed "
                                       f"{text_limit(media_type)} chars)")

                # Link buttons under the post (none on albums)
                markup = post_send_markup(post_data)

                if media_type == TEXT_MEDIA_TYPE:
                    if not description:
                        await self._fail_and_notify(
                            post_id, user_id, "Text post has no text",
                            self.bot.send_message(chat_id=user_id,
                                                  text=f"❌ Post #{post_id} failed: the text post is empty."))
                        return
                    if not await self._wait_to_send(post_id, target_channel, 1, state):
                        return
                    logger.info(f"Post {post_id}: Sending text to {target_channel}")
                    send_started = True
                    sent = await self.bot.send_message(chat_id=target_channel, text=description,
                                                       entities=caption_entities, reply_markup=markup,
                                                       **send_kwargs(options, media_type))
                    break

                # Albums go out with sendMediaGroup; failures before the send are
                # recorded there, a failed send is handled below like a single post's.
                # The files are read once, so a repeated send sends the same bytes.
                if media_type == 'album' and media_bundle_json:
                    if album_media is None:
                        album_media = await self._prepare_album(post_id, media_bundle_json, description,
                                                                user_id, caption_entities, options,
                                                                by_id=not id_refused)
                        if album_media is None:
                            return
                    if not await self._wait_to_send(post_id, target_channel, len(album_media), state):
                        return
                    logger.info(f"Post {post_id}: Sending album with {len(album_media)} items to {target_channel}")
                    send_started = True
                    sending_by_id = any(isinstance(item.media, str) for item in album_media)
                    sent = await self.bot.send_media_group(chat_id=target_channel, media=album_media,
                                                           **album_kwargs(options))
                    break  # sent: record it below, like a single post

                # The Telegram file id, until Telegram refuses it
                file_id = None if id_refused else post_data.get('file_id')

                # Convert stored relative paths to absolute data paths
                # Legacy posts stored "uploads/..." relative paths; new posts store absolute paths
                if not file_path:
                    actual_file_path = None
                elif not os.path.isabs(file_path):
                    actual_file_path = os.path.join(DATA_DIR, file_path)
                else:
                    actual_file_path = file_path

                if not file_id and id_refused and not local_media_path(file_path):
                    await self._fail_and_notify(
                        post_id, user_id, "Telegram refused the file id and there is no local copy",
                        self.bot.send_message(
                            chat_id=user_id,
                            text=(f"❌ Post #{post_id} failed: Telegram no longer accepts its file and the bot "
                                  f"has no copy of it (files over 20 MB are kept only on Telegram). "
                                  f"Upload the file again."))
                    )
                    return

                # Check if file exists before trying to open it
                if not file_id and (not actual_file_path or not os.path.exists(actual_file_path)):
                    logger.error(f"File not found for post {post_id}: {actual_file_path}")
                    await self._fail_and_notify(
                        post_id, user_id, f"File not found: {actual_file_path}",
                        self.bot.send_message(
                            chat_id=user_id, text=f"❌ Post #{post_id} failed: Media file not found."
                        )
                    )
                    return

                if not await self._wait_to_send(post_id, target_channel, 1, state):
                    return

                # Send media to channel based on type
                # Use caption_entities for native Telegram formatting (bold/italic from menu)
                # No parse_mode when entities are absent to avoid HTML parsing issues with special chars like </3
                with _media_input(file_id, actual_file_path) as media_file:
                    send_started = True
                    sending_by_id = bool(file_id)
                    common = {'chat_id': target_channel, 'caption': description,
                              'caption_entities': caption_entities, 'reply_markup': markup,
                              **send_kwargs(options, media_type)}
                    logger.info(f"Post {post_id}: Sending {media_type} to {target_channel}")
                    if media_type == 'photo':
                        sent = await self.bot.send_photo(photo=media_file, **common)
                    elif media_type == 'video':
                        sent = await self.bot.send_video(video=media_file, **common)
                    elif media_type == 'audio':
                        sent = await self.bot.send_audio(audio=media_file, **common)
                    elif media_type == 'animation':
                        sent = await self.bot.send_animation(animation=media_file, **common)
                    else:
                        # Documents (and unknown types) go as files, preserving quality
                        sent = await self.bot.send_document(document=media_file, **common)

            except asyncio.CancelledError:
                raise

            except RetryAfter as e:
                # Flood control: Telegram refused this request, so nothing was posted.
                # Wait as asked (the chat's other posts wait too) and send again; the
                # wait doesn't use up the post's retries.
                state['phase'] = 'waiting'
                wait_time = _retry_after_seconds(e) + 1
                flood_waited += wait_time
                logger.warning(f"Post {post_id}: flood control, waiting {wait_time:.0f}s (total {flood_waited:.0f}s)")
                if flood_waited > MAX_FLOOD_WAIT_SECONDS:
                    diagnosis = await self._diagnose_telegram_error(e, post_id)
                    diagnosis['solution'] = (
                        "Telegram kept asking the bot to slow down for over an hour. "
                        "Press Retry later."
                    )
                    await self._fail_and_notify(post_id, user_id, diagnosis['error_message'],
                                                self._notify_post_failure(post_id, user_id, diagnosis))
                    return
                self._hold_chat(target_channel, wait_time)
                await asyncio.sleep(wait_time)
                continue

            except TelegramError as e:
                state['phase'] = 'waiting'
                error_msg = str(e)
                logger.error(f"Telegram error posting {post_id} (attempt {retries + 1}/{max_retries + 1}): {error_msg}")

                if not send_started:
                    # Before the send only the failure notices above call Telegram,
                    # and the post's outcome is already stored
                    return

                if sending_by_id and not id_refused and file_id_rejected(e):
                    # Telegram refused the file id itself, so nothing was posted:
                    # send the local file instead (not counted as a retry)
                    logger.warning(f"Post {post_id}: Telegram refused the file id ({error_msg}); "
                                   f"sending the local file")
                    id_refused = True
                    album_media = None
                    continue

                # Diagnose the error and determine if retry is needed
                diagnosis = await self._diagnose_telegram_error(e, post_id)

                if diagnosis['retry_possible'] and retries < max_retries:
                    wait_time = diagnosis.get('wait_time', 2 ** (retries + 1))
                    retries += 1
                    logger.info(f"Will retry post {post_id} in {wait_time} seconds...")
                    await asyncio.sleep(wait_time)
                    continue
                # Final failure - notify user with diagnosis
                await self._fail_and_notify(post_id, user_id, diagnosis['error_message'],
                                            self._notify_post_failure(post_id, user_id, diagnosis))
                return

            except FileNotFoundError as e:
                logger.error(f"File not found for post {post_id}: {e}")
                await self._fail_and_notify(post_id, user_id, "File not found",
                                            self._notify_file_error(post_id, user_id, file_path))
                return

            except Exception as e:
                state['phase'] = 'waiting'
                logger.error(f"Unexpected error posting {post_id} (attempt {retries + 1}/{max_retries + 1}): {e}")

                if send_started:
                    # The send itself failed in an unexpected way: the post may be in
                    # the channel already, so it is not sent again
                    diagnosis = _uncertain_delivery_diagnosis(e)
                    await self._fail_and_notify(post_id, user_id, diagnosis['error_message'],
                                                self._notify_post_failure(post_id, user_id, diagnosis))
                    return
                if retries < max_retries:
                    wait_time = 2 ** (retries + 1)  # Exponential backoff
                    retries += 1
                    logger.info(f"Will retry post {post_id} in {wait_time} seconds...")
                    await asyncio.sleep(wait_time)
                    continue
                await self._fail_and_notify(post_id, user_id, f"Unexpected error: {e}",
                                            self._notify_unexpected_error(post_id, user_id, str(e)))
                return

            else:
                break

        # The post is in the channel. From here on nothing may send it again.
        state['phase'] = 'sent'
        logger.info(f"Successfully posted {post_id} to channel")
        messages = _sent_messages(sent)
        link = None
        if messages:
            chat = messages[0].chat
            link = message_link(chat.id, messages[0].message_id, getattr(chat, 'username', None))
        try:
            if messages:
                Database.save_published_message(post_id, messages[0].chat.id, [m.message_id for m in messages])
            is_recurring, recorded = await self._record_published_post(post_id, post_data, description)
        except Exception as e:
            logger.error(f"CRITICAL: Post {post_id} was sent to the channel but recording it failed: {e}")
            try:
                Database.fail_sending_post(
                    post_id,
                    f"Published to the channel, but saving the result failed ({e}). "
                    f"Check the channel before pressing Retry."
                )
            except Exception as db_err:
                logger.error(f"Post {post_id}: could not record the publish failure either: {db_err}")
            return

        if not recorded:
            # Deleted (or removed with its channel) while the upload was in flight:
            # it stays deleted, but this one copy did reach the channel
            await self._notify_published_after_delete(post_id, user_id, link)
            return

        # Pin, and arm the auto-delete, as the post's options say
        option_notes = await self._after_publish(post_id, user_id, messages, options)

        if media_type == 'album' and not is_recurring:
            # As before: a published album's files are left out of the daily file cleanup
            try:
                Database.set_post_cleanup_date(post_id, get_current_kyiv_time() + timedelta(days=7))
            except Exception as e:
                logger.warning(f"Post {post_id}: could not set the cleanup date: {e}")

        # Notify user (only in 'all' mode - digest/errors-only users
        # get their summary from the daily digest instead)
        try:
            if Database.get_notify_mode(user_id) == 'all':
                recurring_text = " (recurring)" if is_recurring else ""
                text = f"✅ Post #{post_id} has been successfully published to the channel!{recurring_text}"
                if link:
                    text += f"\n🔗 {link}"
                for note in option_notes:
                    text += f"\n{note}"
                rows = []
                if messages and not is_recurring:
                    # The published post's caption can still be changed from here
                    rows.append([InlineKeyboardButton("✏️ Edit caption", callback_data=f"pubedit_{post_id}")])
                reuse = await _reuse_toggle(user_id, post_id, post_data, is_recurring)
                if reuse:
                    rows.extend(reuse['reply_markup'].inline_keyboard)
                extra = {'reply_markup': InlineKeyboardMarkup(rows)} if rows else {}
                await self.bot.send_message(chat_id=user_id, text=text, **extra)
        except Exception as e:
            logger.warning(f"Could not notify user {user_id}: {e}")

    async def _notify_published_after_delete(self, post_id: int, user_id, link: Optional[str]):
        """Tell the owner that a post deleted during its send still went out once."""
        logger.warning(f"Post {post_id} was deleted while it was being sent; it reached the channel")
        if user_id is None or not _user_allowed(user_id):
            return
        text = (
            f"ℹ️ Post #{post_id} was deleted while it was being sent, but it had already gone out, "
            f"so it is in the channel now. It won't be posted again."
        )
        if link:
            text += f"\n🔗 {link}"
        try:
            await self.bot.send_message(chat_id=user_id, text=text)
        except Exception as e:
            logger.warning(f"Could not notify user {user_id}: {e}")

    # --- Channel options: pin and auto-delete after a publish ---------------------------

    async def _after_publish(self, post_id: int, user_id, messages: list, options: Optional[dict]) -> list:
        """Pin the published post and arm its auto-delete, as its options say.

        Returns plain-text lines for the "published" notice. A pin or an auto-delete
        that can't be set up is told to the owner in a message of its own (the
        notice goes only to owners who get every notice). Never raises: the post
        is published whatever happens here.
        """
        notes = []
        if not options:
            return notes
        pin = options.get('pin')
        delete_after = options.get('delete_after')
        if pin not in ('silent', 'notify') and not delete_after:
            return notes
        if not messages:
            # Without the message id there is nothing to pin or delete
            logger.warning(f"Post {post_id}: no message id came back, so it is not pinned or auto-deleted")
            await self._notify_option_problem(
                user_id, f"⚠️ Post #{post_id} was published, but Telegram didn't return its message, "
                         f"so it can't be pinned or deleted automatically.")
            return notes
        chat_id = messages[0].chat.id
        if pin in ('silent', 'notify'):
            try:
                await self.bot.pin_chat_message(chat_id=chat_id, message_id=messages[0].message_id,
                                                disable_notification=(pin == 'silent'))
                notes.append("📌 Pinned in the channel.")
            except Exception as e:
                logger.warning(f"Post {post_id}: pinning failed: {e}")
                await self._notify_option_problem(
                    user_id,
                    f"⚠️ Post #{post_id} was published but couldn't be pinned: {html.escape(str(e))}\n\n"
                    f"To pin posts in a channel the bot must be an admin with the right to edit "
                    f"messages of others.")
        if delete_after:
            due = get_current_kyiv_time() + timedelta(minutes=delete_after)
            try:
                deletion_id = add_deletion(post_id, user_id, chat_id, [m.message_id for m in messages], due)
                self._arm_deletion(deletion_id, due)
                notes.append(f"🗑 It will be deleted from the channel on {due.strftime('%d.%m at %H:%M')} "
                             f"(Kyiv time).")
            except Exception as e:
                logger.error(f"Post {post_id}: could not arm its auto-delete: {e}")
                await self._notify_option_problem(
                    user_id, f"⚠️ Post #{post_id} was published, but its auto-delete couldn't be set up, "
                             f"so it stays in the channel. Delete it yourself when it's time.")
        return notes

    async def _notify_option_problem(self, user_id, text: str):
        """Tell an owner (HTML) about a pin or auto-delete that didn't work."""
        if user_id is None or not _user_allowed(user_id):
            return
        try:
            await self.bot.send_message(chat_id=user_id, text=text, parse_mode='HTML')
        except Exception as e:
            logger.warning(f"Could not tell user {user_id} about a pin/auto-delete problem: {e}")

    def _arm_deletion(self, deletion_id: int, when: datetime):
        """Add (or replace) the job that deletes a published post. It runs however late it fires."""
        self.scheduler.add_job(
            self._run_deletion,
            trigger=DateTrigger(run_date=when),
            args=[deletion_id],
            id=f"autodelete_{deletion_id}",
            replace_existing=True,
            misfire_grace_time=None,
            coalesce=True,
        )

    def _schedule_existing_deletions(self):
        """At startup: arm every pending auto-delete; overdue ones go a second apart, shortly after."""
        try:
            deletions = pending_deletions()
        except Exception as e:
            logger.error(f"Could not read pending auto-deletes: {e}")
            return
        now = get_current_kyiv_time()
        start = now + timedelta(seconds=DELETION_CATCH_UP_DELAY_SECONDS)
        late = 0
        for deletion in deletions:
            when = deletion['due_at']
            if when is None or when <= start:
                when = start + timedelta(seconds=late)
                late += 1
            self._arm_deletion(deletion['id'], when)
        if deletions:
            logger.info(f"Armed {len(deletions)} auto-delete job(s) ({late} overdue)")

    async def _run_deletion(self, deletion_id: int):
        """Delete one published post (every message of an album) from its channel.

        A message that is already gone counts as deleted. Flood control and network
        trouble are tried again later (a few times); Telegram refusing the delete
        (too old, no right to delete, bot removed) ends it and the owner is told.
        """
        deletion = get_deletion(deletion_id)
        if not deletion or deletion['status'] != 'pending':
            return
        chat_id, message_ids = deletion['chat_id'], deletion['message_ids']
        if not message_ids:
            finish_deletion(deletion_id, 'failed', "No message ids")
            return
        try:
            if len(message_ids) == 1:
                await self.bot.delete_message(chat_id=chat_id, message_id=message_ids[0])
            else:
                await self.bot.delete_messages(chat_id=chat_id, message_ids=message_ids)
        except RetryAfter as e:
            await self._retry_deletion(deletion, _retry_after_seconds(e) + 1, str(e))
            return
        except (BadRequest, Forbidden, ChatMigrated) as e:
            reason = str(e)
            if "not found" in reason.lower() and "chat" not in reason.lower():
                # Deleted by hand already: nothing left to do
                finish_deletion(deletion_id, 'done', reason)
                logger.info(f"Auto-delete {deletion_id}: post #{deletion['post_id']} was already gone")
                return
            await self._deletion_failed(deletion, reason)
            return
        except (NetworkError, TelegramError) as e:
            wait = DELETION_RETRY_BASE_SECONDS * (2 ** deletion['attempts'])
            await self._retry_deletion(deletion, wait, str(e))
            return
        except Exception as e:
            logger.error(f"Auto-delete {deletion_id} failed unexpectedly: {e}")
            await self._deletion_failed(deletion, str(e))
            return
        finish_deletion(deletion_id, 'done')
        logger.info(f"Auto-delete {deletion_id}: post #{deletion['post_id']} deleted from {chat_id}")

    async def _retry_deletion(self, deletion: dict, wait_seconds: float, reason: str):
        if deletion['attempts'] + 1 >= DELETION_MAX_ATTEMPTS:
            await self._deletion_failed(deletion, reason)
            return
        when = get_current_kyiv_time() + timedelta(seconds=wait_seconds)
        postpone_deletion(deletion['id'], when, reason)
        logger.warning(f"Auto-delete {deletion['id']}: {reason} - trying again in {wait_seconds:.0f}s")
        self._arm_deletion(deletion['id'], when)

    async def _deletion_failed(self, deletion: dict, reason: str):
        """Record a delete Telegram refused (or that kept failing) and tell the owner."""
        if not finish_deletion(deletion['id'], 'failed', reason):
            return
        logger.warning(f"Auto-delete {deletion['id']} of post #{deletion['post_id']} failed: {reason}")
        link = message_link(deletion['chat_id'], deletion['message_ids'][0]) if deletion['message_ids'] else None
        count = len(deletion['message_ids'])
        what = f"post #{deletion['post_id']}" if deletion['post_id'] else "a post"
        text = (
            f"⚠️ <b>Auto-delete failed</b>\n\n"
            f"The bot couldn't delete {what}{' (an album of ' + str(count) + ')' if count > 1 else ''} "
            f"from the channel: {html.escape(reason)}\n\n"
            f"Telegram lets bots delete only posts under 48 hours old, unless the bot is an admin "
            f"with the right to delete messages. Please delete it yourself."
        )
        if link:
            text += f"\n🔗 {html.escape(link)}"
        await self._notify_option_problem(deletion['user_id'], text)

    async def _may_send(self, post_id: int, post_data: dict) -> bool:
        """Checks made right before each send; False after recording why the post is not sent."""
        user_id = post_data['user_id']
        channel_id = post_data['channel_id']

        # Check if channel_id is provided
        if not channel_id:
            logger.error(f"No channel specified for post {post_id}")
            await self._fail_and_notify(
                post_id, user_id, "No channel specified",
                self.bot.send_message(
                    chat_id=user_id,
                    text=f"❌ Post #{post_id} failed: No channel specified. Please set up channels first."
                )
            )
            return False

        # A user taken off ALLOWED_USER_IDS gets nothing published (and no messages)
        if not _user_allowed(user_id):
            logger.warning(f"Post {post_id}: user {user_id} is no longer in ALLOWED_USER_IDS - not published")
            Database.fail_sending_post(post_id, ALLOWLIST_REASON)
            return False

        # SECURITY CHECK: Verify user owns the channel before posting
        if not Database.user_has_channel(user_id, channel_id):
            error_msg = f"Security violation: User {user_id} does not own channel {channel_id}"
            logger.error(f"SECURITY ALERT: Post {post_id} - {error_msg}")
            await self._fail_and_notify(
                post_id, user_id, "Channel access denied - security violation",
                self.bot.send_message(
                    chat_id=user_id,
                    text=f"❌ Post #{post_id} failed: You don't have permission to post to this channel. "
                         f"Security violation detected."
                )
            )
            return False

        # A recurring series never sends past its end date or its number of runs
        if post_data.get('is_recurring') and not self._series_may_run(post_id, post_data):
            await self._finish_recurring_series(post_id, post_data)
            return False

        # The owner must still be an admin of the channel who may post there
        refusal = await self._owner_refusal(user_id, channel_id)
        if refusal:
            diagnosis = {
                'retry_possible': False,
                'wait_time': 0,
                'error_message': refusal,
                'solution': "Ask a channel admin to give you back admin rights with \"Post messages\", "
                            "then press Retry.",
                'user_action_required': True,
                'error_type': 'not_channel_admin',
            }
            await self._fail_and_notify(post_id, user_id, refusal,
                                        self._notify_post_failure(post_id, user_id, diagnosis))
            return False
        return True

    def _series_may_run(self, post_id: int, post_data: dict) -> bool:
        """Whether a recurring post's series still has this run: not past its end date or run count."""
        end_date = _parse_end_date(post_data.get('recurring_end_date'))
        if end_date and get_current_kyiv_time() > end_date:
            logger.info(f"Recurring post {post_id}: its end date {end_date} has passed - not sending")
            return False
        count = post_data.get('recurring_count')
        if count:
            if self._recurring_posted_count(post_id) >= count:
                logger.info(f"Recurring post {post_id}: all {count} runs are done - not sending")
                return False
        return True

    @staticmethod
    def _recurring_posted_count(post_id: int) -> int:
        conn = Database.get_connection()
        try:
            found = conn.execute("SELECT recurring_posted_count FROM posts WHERE id = ?", (post_id,)).fetchone()
        finally:
            conn.close()
        return (found[0] or 0) if found else 0

    async def _finish_recurring_series(self, post_id: int, post_data: dict):
        """End a series whose next run would fall after its end: done if it ran, failed if it never did."""
        if self._recurring_posted_count(post_id) > 0:
            if Database.mark_sending_post_posted(post_id):
                logger.info(f"Recurring post {post_id} completed")
            return
        user_id = post_data['user_id']
        await self._fail_and_notify(
            post_id, user_id, "The recurring post's end date passed before its first run",
            self.bot.send_message(
                chat_id=user_id,
                text=f"⚠️ Recurring post #{post_id} was not published: its end date passed before its first run."
            )
        )

    async def _owner_refusal(self, user_id: int, channel_id) -> Optional[str]:
        """Why the owner may no longer post in the channel through the bot, or None.

        Asks Telegram (getChatMember) and trusts the answer for a while, so a busy
        channel costs one call every OWNER_CHECK_TTL_SECONDS, not one per post. If
        Telegram can't be asked, the post goes ahead: the send gives the real error.
        """
        cache = self._runtime('_owner_checks', dict)
        key = (str(channel_id), user_id)
        now = time.monotonic()
        cached = cache.get(key)
        if cached and cached[0] > now:
            return cached[1]
        try:
            member = await self.bot.get_chat_member(chat_id=_as_chat_ref(channel_id), user_id=user_id)
        except Exception as e:
            logger.warning(f"Could not check user {user_id}'s rights in {channel_id}: {e}")
            cache[key] = (now + OWNER_DENIED_TTL_SECONDS, None)
            return None
        status = getattr(member, 'status', None)
        if status == 'creator':
            refusal = None
        elif status == 'administrator':
            if getattr(member, 'can_post_messages', None) is False:
                refusal = "You're an admin of this channel but may not post messages there any more"
            else:
                refusal = None
        else:
            refusal = "You're no longer an admin of this channel, so the bot did not post for you"
        cache[key] = (now + (OWNER_DENIED_TTL_SECONDS if refusal else OWNER_CHECK_TTL_SECONDS), refusal)
        return refusal

    # --- pacing --------------------------------------------------------------------------

    def _hold_chat(self, chat_id, seconds: float):
        """Telegram asked to wait (RetryAfter): no send to this chat before then."""
        holds = self._runtime('_chat_holds', dict)
        until = time.monotonic() + seconds
        holds[str(chat_id)] = max(holds.get(str(chat_id), 0.0), until)

    async def _wait_for_send_slot(self, chat_id, count: int):
        """Wait until `count` messages may go to this chat without tripping the flood limits.

        Reserves the slot before waiting, so posts queue in order: at most
        CHAT_MESSAGES_PER_MINUTE messages in any 60 s per chat, sends at least
        CHAT_MIN_SEND_GAP_SECONDS apart, none before a RetryAfter's time is up.
        The global limit is a short bounded wait.
        """
        chat = str(chat_id)
        count = max(1, min(count, CHAT_MESSAGES_PER_MINUTE))
        log = self._runtime('_chat_sends', dict).setdefault(chat, [])
        now = time.monotonic()
        while log and log[0] <= now - 60:
            log.pop(0)
        start = max(now, self._runtime('_chat_holds', dict).get(chat, 0.0))
        if log:
            start = max(start, log[-1] + CHAT_MIN_SEND_GAP_SECONDS)
            # The messages that must have left the 60 s window first
            must_leave = len(log) - (CHAT_MESSAGES_PER_MINUTE - count)
            if must_leave > 0:
                start = max(start, log[must_leave - 1] + 60)
        log.extend([start] * count)
        if start > now:
            await asyncio.sleep(start - now)

        recent = self._runtime('_global_sends', deque)
        for _ in range(40):  # at most ~2 s
            now = time.monotonic()
            while recent and recent[0] <= now - 1:
                recent.popleft()
            if len(recent) + count <= GLOBAL_MESSAGES_PER_SECOND:
                break
            await asyncio.sleep(0.05)
        recent.extend([time.monotonic()] * count)

    async def _wait_to_send(self, post_id: int, chat_id, count: int, state: dict) -> bool:
        """Wait for the chat's pacing slot; False if the post was deleted meanwhile."""
        await self._wait_for_send_slot(chat_id, count)
        # The send starts now: a long pacing wait must not look like a stuck send
        if not Database.touch_sending_post(post_id):
            logger.info(f"Post {post_id} was deleted while waiting to be sent - not sending")
            return False
        state['phase'] = 'sending'
        return True

    async def _record_published_post(self, post_id: int, post_data: dict, description):
        """Store a successful send: the next run of a recurring post, or 'posted'.

        Returns (is_recurring, recorded). recorded is False when the post was
        deleted (or otherwise changed) while it was being sent: it is left as it is.
        """
        conn = Database.get_connection()
        cursor = conn.cursor()
        cursor.execute('''
            SELECT is_recurring, recurring_interval_hours, recurring_end_date,
                   recurring_count, recurring_posted_count, recurring_slot_time
            FROM posts
            WHERE id = ?
        ''', (post_id,))

        recurring_row = cursor.fetchone()
        conn.close()

        if recurring_row and recurring_row[0]:  # is_recurring is True
            is_recurring, interval_hours, end_date, total_count, posted_count, slot = recurring_row
            current_post = {
                'id': post_id,
                'is_recurring': is_recurring,
                'recurring_interval_hours': interval_hours,
                'recurring_end_date': end_date,
                'recurring_count': total_count,
                'recurring_posted_count': posted_count or 0,
                'recurring_slot_time': slot,
                'scheduled_time': post_data['scheduled_time'],
                'user_id': post_data['user_id'],
                'file_path': post_data['file_path'],
                'media_type': post_data['media_type'],
                'description': description,
                'channel_id': post_data['channel_id']
            }
            recorded = await self._handle_recurring_post(current_post)
            return True, recorded

        if recurring_row is None:
            return False, False
        recorded = Database.mark_sending_post_posted(post_id)
        if recorded:
            logger.info(f"Post {post_id} marked as posted in DB")
        return False, recorded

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
            cleaned_files = await asyncio.to_thread(cleanup_old_media_files)

            # Hard-delete soft-deleted posts and their media
            purged = await asyncio.to_thread(Database.purge_deleted_posts)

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

            # Posts stuck in 'sending' (the upload died, or its result could not be
            # saved) may be in the channel: fail them instead of sending again
            stuck = self._fail_stuck_sending_posts(max_age_minutes=30)
            if stuck:
                await self._notify_stuck_posts(stuck)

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
                await self._recover_overdue_posts(overdue_posts)

            # Check scheduler health
            if not self.scheduler.running:
                logger.error("Scheduler is not running! Attempting restart...")
                self.scheduler.start()
            
            # Log monitoring stats
            job_count = len(self.scheduler.get_jobs())
            logger.info(f"Post monitor completed. Active jobs: {job_count}, Overdue posts: {len(overdue_posts)}")
            
        except Exception as e:
            logger.error(f"Error during post monitoring: {e}")
    
    async def _recover_overdue_posts(self, overdue_posts: list):
        """Re-arm overdue posts that lost their job (spread out), give up on looping ones.

        Every write is conditional on the post still being pending and overdue: the
        list may be stale, as the web board (which writes from other threads) or the
        post's own job can have deleted, unscheduled, re-timed or claimed a post
        since. Each owner gets at most one message for the whole pass.
        """
        max_monitor_reschedules = 5
        to_rearm = []
        delayed = {}   # user_id -> post ids re-armed for the first time
        failed = {}    # user_id -> [(post_id, attempts)]

        for post in sorted(overdue_posts, key=lambda p: p['scheduled_time']):
            post_id = post['id']
            user_id = post['user_id']
            if self.scheduler.get_job(f"post_{post_id}"):
                # Job exists but didn't execute - might be a scheduler issue
                logger.warning(f"Post {post_id} has job but didn't execute")
                continue

            # How many times this post has already been rescheduled; 0 means it
            # is no longer pending and overdue - leave it as it is
            current_retry = Database.increment_retry_count(post_id)
            if current_retry == 0:
                logger.info(f"Post {post_id} changed since the overdue check - leaving it alone")
            elif current_retry > max_monitor_reschedules:
                # Post is stuck in a loop - give up and mark as failed
                logger.error(
                    f"Post {post_id} has been rescheduled {current_retry} times without posting. "
                    f"Marking as failed to stop infinite loop."
                )
                if Database.fail_overdue_post(
                    post_id,
                    f"Exceeded max reschedule attempts ({max_monitor_reschedules}). "
                    f"Post fired but was never marked as sent — check file path and channel access."
                ):
                    failed.setdefault(user_id, []).append((post_id, current_retry))
                else:
                    logger.info(f"Post {post_id} changed since the overdue check - not marked failed")
            else:
                logger.error(
                    f"Post {post_id} has no scheduled job - rescheduling "
                    f"(attempt {current_retry}/{max_monitor_reschedules})"
                )
                to_rearm.append((post, current_retry))

        if to_rearm:
            # Size and channel come from the stored row (albums count per item)
            sized = []
            for post, _ in to_rearm:
                stored = Database.get_post_by_id(post['id']) or {}
                sized.append({
                    'id': post['id'],
                    'channel_id': post.get('channel_id'),
                    'media_type': stored.get('media_type', post.get('media_type')),
                    'media_bundle_json': stored.get('media_bundle_json'),
                })
            times = self._catch_up_times(sized, get_current_kyiv_time() + timedelta(seconds=10))
            for post, current_retry in to_rearm:
                post_id = post['id']
                new_time = times[post_id]
                # The time is stored first and the job armed only if that write
                # applied; a board change committing after it cancels or moves
                # the job itself once its write is done.
                if not Database.reschedule_overdue_post(post_id, new_time):
                    logger.info(f"Post {post_id} changed since the overdue check - not rescheduled")
                    continue
                self._schedule_single_post(post_id, new_time)
                # Only tell the owner on the first reschedule to avoid spam
                if current_retry == 1:
                    delayed.setdefault(post['user_id'], []).append(post_id)

        for user_id in list(dict.fromkeys(list(failed) + list(delayed))):
            if not _user_allowed(user_id):
                continue
            text = _monitor_summary(delayed.get(user_id, []), failed.get(user_id, []))
            try:
                await self.bot.send_message(chat_id=user_id, text=text)
            except Exception as e:
                logger.error(f"Could not notify user {user_id} about overdue posts: {e}")

    async def _check_channel_rights(self):
        """Daily: warn owners whose channels with pending posts the bot can no longer post to.

        For each channel that has pending posts the bot asks Telegram for its own
        membership once. A channel where it is not an admin, may not post messages,
        or was removed is reported to each owner of those posts in one message.
        An unclear answer (network trouble) reports nothing.
        """
        try:
            channels = await asyncio.to_thread(Database.get_channels_with_pending_posts)
        except Exception as e:
            logger.error(f"Daily channel check could not read channels: {e}")
            return

        if not channels:
            return
        try:
            bot_id = self.bot.id
        except RuntimeError:  # a standalone Bot that was never initialized
            try:
                bot_id = (await self.bot.get_me()).id
            except Exception as e:
                logger.warning(f"Daily channel check skipped, bot id unknown: {e}")
                return

        problems = {}
        for channel_id in dict.fromkeys(entry['channel_id'] for entry in channels):
            try:
                member = await self.bot.get_chat_member(chat_id=_as_chat_ref(channel_id), user_id=bot_id)
            except (Forbidden, BadRequest, ChatMigrated):
                problems[channel_id] = "the bot was removed from it or can't see it"
                continue
            except Exception as e:
                logger.warning(f"Daily channel check: no answer for channel {channel_id}: {e}")
                continue
            status = str(getattr(member, 'status', '') or '').lower()
            if status not in ('administrator', 'creator'):
                problems[channel_id] = "the bot is no longer an admin there"
            elif getattr(member, 'can_post_messages', None) is False:
                problems[channel_id] = "the bot is an admin but may not post messages"

        by_owner = {}
        for entry in channels:
            if entry['channel_id'] in problems:
                by_owner.setdefault(entry['user_id'], []).append(entry)

        for user_id, entries in by_owner.items():
            if not _user_allowed(user_id):
                continue
            lines = ["⚠️ <b>The bot can't post in some of your channels</b>", ""]
            for entry in entries:
                count = entry['post_count']
                posts = f"{count} post" if count == 1 else f"{count} posts"
                when = ""
                if entry['next_time']:
                    when = f", next at {entry['next_time'].strftime('%d.%m %H:%M')}"
                lines.append(
                    f"• <b>{html.escape(entry['channel_name'])}</b>: "
                    f"{html.escape(problems[entry['channel_id']])} ({posts} waiting{when})"
                )
            lines += ["", ("Make the bot an admin with the right to post messages, "
                           "or these posts will fail when they come due.")]
            try:
                await self.bot.send_message(chat_id=user_id, text="\n".join(lines), parse_mode='HTML')
            except Exception as e:
                logger.error(f"Could not send the channel check warning to user {user_id}: {e}")
        if problems:
            logger.warning(f"Daily channel check: problems in {len(problems)} channel(s)")

    async def _send_daily_digests(self):
        """Send the daily summary to users on 'digest' notification mode."""
        try:
            digests = await asyncio.to_thread(Database.get_digest_data, hours=24)
            for user_id, counts in digests.items():
                if not _user_allowed(user_id):
                    continue
                try:
                    lines = ["📮 <b>Daily posting digest</b>", ""]
                    if counts['posted']:
                        lines.append(f"✅ Published in the last 24h: <b>{counts['posted']}</b>")
                    if counts['failed']:
                        lines.append(f"⚠️ Currently failed: <b>{counts['failed']}</b>")
                    keyboard = None
                    if counts['failed']:
                        keyboard = InlineKeyboardMarkup([
                            [InlineKeyboardButton("🔄 Review failed posts", callback_data="main_retry")]
                        ])
                    await self.bot.send_message(
                        chat_id=user_id,
                        text="\n".join(lines),
                        parse_mode='HTML',
                        reply_markup=keyboard
                    )
                except Exception as e:
                    logger.warning(f"Could not send digest to user {user_id}: {e}")
            if digests:
                logger.info(f"Sent daily digests to {len(digests)} users")
        except Exception as e:
            logger.error(f"Error sending daily digests: {e}")

    async def _refill_evergreen_queues(self):
        """Put published posts marked for reuse back into channels whose queue runs low.

        Runs at the start of the hourly reminder check, so a refilled channel does not
        also get a low-queue reminder. Tells the owner what went back; never raises.
        """
        try:
            channels = await asyncio.to_thread(evergreen.enabled_channels)
        except Exception as e:
            logger.error(f"Evergreen: could not read the channels: {e}")
            return
        for channel in channels:
            user_id, channel_id = channel['user_id'], channel['channel_id']
            if not _user_allowed(user_id):
                continue
            try:
                result = await asyncio.to_thread(evergreen.refill_queue, user_id, channel_id)
            except Exception as e:
                logger.error(f"Evergreen: refill failed for channel {channel_id}: {e}")
                continue
            post_ids = result['post_ids']
            if not post_ids:
                continue
            count = len(post_ids)
            posts_word = "older post" if count == 1 else "older posts"
            left = result['upcoming']
            text = (
                f"♻️ <b>Queue refilled: {html.escape(str(result['channel_name']))}</b>\n\n"
                f"Only {left} {'post was' if left == 1 else 'posts were'} left to go, so I put "
                f"{count} {posts_word} back in the queue: "
                f"{', '.join(f'#{post_id}' for post_id in post_ids)}.\n"
                f"They wait in the queue until you schedule them."
            )
            keyboard = InlineKeyboardMarkup([
                [InlineKeyboardButton("📅 Schedule now", callback_data="upload_done")],
                [InlineKeyboardButton("♻️ Reuse settings", callback_data=f"evg_ch_{channel_id}")],
            ])
            try:
                await self.bot.send_message(chat_id=user_id, text=text, parse_mode='HTML',
                                            reply_markup=keyboard)
            except Exception as e:
                logger.warning(f"Evergreen: could not tell user {user_id}: {e}")

    async def _check_and_send_reminders(self):
        """Check for users with low post counts and send reminders"""
        await self._refill_evergreen_queues()
        try:
            logger.info("Checking for users who need post reminders...")
            
            # Get users who need reminders
            users_to_remind = await asyncio.to_thread(Database.get_users_for_reminders)
            
            for user_id, post_count in users_to_remind:
                if not _user_allowed(user_id):
                    # No longer on ALLOWED_USER_IDS: the bot doesn't write to them
                    continue
                try:
                    # Get reminder settings for context
                    enabled, threshold, _ = await asyncio.to_thread(Database.get_reminder_settings, user_id)
                    
                    # Send reminder message
                    message = (
                        f"⚠️ <b>Low Post Alert!</b>\n\n"
                        f"You currently have only <b>{post_count}</b> unscheduled posts remaining.\n\n"
                        f"Your reminder threshold is set to {threshold} posts.\n"
                        f"Consider uploading more content to maintain consistent posting!\n\n"
                        f"Use /mode1 or /mode2 to upload new posts.\n"
                        f"Use /settings to adjust reminder preferences."
                    )
                    
                    await self.bot.send_message(
                        chat_id=user_id,
                        text=message,
                        parse_mode='HTML'
                    )
                    
                    # Update last reminder sent
                    await asyncio.to_thread(Database.update_last_reminder_sent, user_id)
                    logger.info(f"Sent reminder to user {user_id} (posts: {post_count})")
                    
                except Exception as e:
                    logger.error(f"Error sending reminder to user {user_id}: {e}")
            
            if users_to_remind:
                logger.info(f"Sent reminders to {len(users_to_remind)} users")
            else:
                logger.info("No users need reminders at this time")
                
        except Exception as e:
            logger.error(f"Error during reminder check: {e}")

    async def _handle_recurring_post(self, post) -> bool:
        """Arm the next run of a recurring post after a successful send, or complete the series.

        The next run keeps to the series' grid: it is computed from the run's own
        slot (recurring_slot_time, kept when Retry, Post now, an edit or a rescue
        moved this run), not from when this run went out. No run is armed after the
        series' end date. Returns False when the post was deleted during the send
        (nothing is re-armed then).
        """
        post_id = post['id']
        
        # Increment the posted count
        Database.increment_recurring_post_count(post_id)
        
        # Check if we should schedule the next occurrence
        should_continue = True
        
        # Check count limit
        if post['recurring_count'] and post['recurring_posted_count'] + 1 >= post['recurring_count']:
            should_continue = False

        next_time = None
        if should_continue and post['recurring_interval_hours']:
            anchor = Database._parse_datetime(post.get('recurring_slot_time')) or post.get('scheduled_time')
            next_time = _next_recurring_time(anchor, post['recurring_interval_hours'], get_current_kyiv_time())
            end_date = _parse_end_date(post['recurring_end_date'])
            if end_date and next_time > end_date:
                should_continue = False

        if should_continue and next_time is not None:
            # Set the next occurrence and return the post to 'pending'
            # (it was claimed as 'sending' for this send)
            if not Database.schedule_next_recurring_run(post_id, next_time):
                return False

            # Create new job for next occurrence
            self._arm_job(post_id, next_time)

            logger.info(f"Scheduled next recurring post {post_id} for {next_time}")
            return True

        # Mark as completed
        if not Database.mark_sending_post_posted(post_id):
            return False
        logger.info(f"Recurring post {post_id} completed")
        return True

    async def _prepare_album(self, post_id: int, media_bundle_json: str, description: str,
                             user_id: int, caption_entities=None, options=None, by_id: bool = True):
        """The InputMedia list for an album post, or None after recording why it can't be sent.

        Photos and videos with a Telegram file id are sent by id (by_id); the other
        items' file contents are read into the InputMedia objects here, so the
        same list can be sent again when a send is retried.
        """
        import json
        from telegram import InputMediaPhoto, InputMediaVideo

        try:
            media_bundle = json.loads(media_bundle_json)
        except (ValueError, TypeError) as e:
            logger.error(f"Album post {post_id} has an unreadable media bundle: {e}")
            Database.fail_sending_post(post_id, "Unreadable media bundle")
            return None

        if not media_bundle:
            logger.error(f"Empty media bundle for album post {post_id}")
            Database.fail_sending_post(post_id, "Empty media bundle")
            return None

        if len(media_bundle) > 10:
            logger.error(f"Album post {post_id} has {len(media_bundle)} items, exceeding Telegram's 10-item limit")
            Database.fail_sending_post(post_id, "Album too large (>10 items)")
            return None

        media_group = []
        missing_files = []
        for media_item in media_bundle:
            file_path = media_item.get('file_path')
            media_type = media_item['media_type']

            source = album_item_source(media_item, by_id)
            if source is None:
                # Legacy posts stored "uploads/..." relative paths; new posts store absolute paths
                if file_path and not os.path.isabs(file_path):
                    file_path = os.path.join(DATA_DIR, file_path)
                missing_files.append(file_path or "(a file over 20 MB kept only on Telegram)")
                continue

            # Caption only on the first item; no parse_mode, so text like </3 is sent as is
            first = not media_group
            if media_type in ['photo', 'document_image']:
                media_cls = InputMediaPhoto
            elif media_type in ['video', 'document_video']:
                media_cls = InputMediaVideo
            else:
                logger.warning(f"Unsupported media type for album: {media_type}, skipping")
                continue
            if source[0] == 'id':
                media_group.append(media_cls(
                    media=source[1],
                    caption=description if first else None,
                    caption_entities=caption_entities if first else None,
                    **album_item_kwargs(options, media_type, first)
                ))
                continue
            with open(source[1], 'rb') as f:
                media_group.append(media_cls(
                    media=f,  # read here, with its file name
                    caption=description if first else None,
                    caption_entities=caption_entities if first else None,
                    **album_item_kwargs(options, media_type, first)
                ))

        if missing_files:
            error_msg = f"Missing files: {', '.join(missing_files)}"
            logger.error(f"Album post {post_id}: {error_msg}")
            await self._fail_and_notify(post_id, user_id, error_msg,
                                        self.bot.send_message(
                                            chat_id=user_id,
                                            text=f"❌ Album post #{post_id} failed: Some media files not found."))
            return None

        if not media_group:
            logger.error(f"No valid media found for album post {post_id}")
            await self._fail_and_notify(post_id, user_id, "No valid media files",
                                        self.bot.send_message(
                                            chat_id=user_id,
                                            text=f"❌ Album post #{post_id} failed: No valid media files found."))
            return None

        logger.info(f"Post {post_id}: Album caption ({len(description or '')} chars) on first media")
        return media_group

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

        # The group became a supergroup: the stored chat id no longer works
        elif isinstance(error, ChatMigrated):
            diagnosis.update({
                'retry_possible': False,
                'solution': 'This group was upgraded to a supergroup and has a new ID. Remove the channel and add it again.',
                'user_action_required': True,
                'error_type': 'chat_not_found'
            })

        elif isinstance(error, Forbidden):
            diagnosis.update({
                'retry_possible': False,
                'solution': 'The bot has been blocked or removed from the channel. Please re-add the bot as an admin.',
                'user_action_required': True,
                'error_type': 'bot_blocked'
            })

        # Telegram answered and refused the post: nothing was published, and sending
        # the same request again would be refused again. PTB strips the "Bad Request: "
        # prefix, so the message itself is matched.
        elif isinstance(error, BadRequest):
            diagnosis.update(_rejection_diagnosis(error_msg))

        # A 413 from Telegram's server: the upload was refused for its size, nothing posted
        elif isinstance(error, NetworkError) and (
                'request entity too large' in error_msg or '(413)' in error_msg):
            diagnosis.update({
                'retry_possible': False,
                'solution': 'The file is too large for Telegram (bots can upload up to 50 MB). Please use a smaller file.',
                'user_action_required': True,
                'error_type': 'file_too_large'
            })

        # Other network errors. Retry only when the request never reached Telegram -
        # otherwise the post may already be in the channel and a retry would publish it twice.
        elif isinstance(error, NetworkError):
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
🚨 <b>Post #{post_id} Failed to Publish</b>

<b>Error Type:</b> {html.escape(diagnosis.get('error_type', 'Unknown').replace('_', ' ').title())}
<b>Error:</b> {html.escape(diagnosis['error_message'][:200])}

<b>📋 Diagnosis:</b>
{html.escape(diagnosis.get('solution', 'An unexpected error occurred.'))}

"""
            
            if diagnosis.get('user_action_required'):
                message += """
<b>⚠️ Action Required:</b>
Please resolve the issue above and try again.
You can use /retry to attempt posting again.
"""
            else:
                message += """
<b>ℹ️ Status:</b>
The system has attempted automatic recovery but was unsuccessful.
"""
            
            message += """
<b>🔧 Troubleshooting Steps:</b>
1. Check if the bot is still admin in your channel
2. Verify channel ID is correct
3. Ensure file size is under 50MB
4. Check caption length (max 1024 chars)

Use /help for more assistance.
"""
            
            await self.bot.send_message(
                chat_id=user_id,
                text=message,
                parse_mode='HTML',
                reply_markup=_failure_keyboard(post_id)
            )
        except Exception as e:
            logger.error(f"Failed to notify user {user_id} about post {post_id} failure: {e}")
    
    async def _notify_file_error(self, post_id: int, user_id: int, file_path: str = None):
        """Notify user about file-related errors"""
        try:
            message = f"""
🚨 <b>Post #{post_id} Failed - File Error</b>

<b>Problem:</b> The media file for this post could not be found.

<b>Possible Causes:</b>
• File was deleted after scheduling
• File path changed
• Storage issue

<b>File Path:</b> {html.escape(file_path) if file_path else 'Unknown'}

<b>💡 Solution:</b>
Please re-upload the media and schedule it again.
Use /mode1 or /mode2 to upload new content.
"""
            
            await self.bot.send_message(
                chat_id=user_id,
                text=message,
                parse_mode='HTML',
                reply_markup=_failure_keyboard(post_id)
            )
        except Exception as e:
            logger.error(f"Failed to notify user {user_id} about file error: {e}")
    
    async def _notify_unexpected_error(self, post_id: int, user_id: int, error: str):
        """Notify user about unexpected errors"""
        try:
            message = f"""
⚠️ <b>Post #{post_id} Encountered an Issue</b>

An unexpected error occurred while trying to publish your post.

<b>Error Details:</b> {html.escape(error[:200])}

<b>🔄 What We Did:</b>
• Attempted automatic retry 3 times
• Checked network connectivity
• Verified post parameters

<b>📋 Next Steps:</b>
1. Check bot status with /start
2. Verify channel settings with /channels
3. Try posting manually with /retry
4. Contact support if issue persists

The post has been marked for manual review.
"""
            
            await self.bot.send_message(
                chat_id=user_id,
                text=message,
                parse_mode='HTML',
                reply_markup=_failure_keyboard(post_id)
            )
        except Exception as e:
            logger.error(f"Failed to notify user {user_id} about unexpected error: {e}")
    
