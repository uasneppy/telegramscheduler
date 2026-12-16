"""
Utility functions for the bot
"""

import html
import os
import re
import uuid
import logging
from datetime import datetime, timedelta
import pytz
import calendar
from typing import List, Tuple, Dict, Optional
from config import UPLOADS_DIR, TIMEZONE, LEGACY_TIMEZONE

logger = logging.getLogger(__name__)

def get_kyiv_timezone():
    """Get Kyiv timezone object"""
    try:
        return pytz.timezone(TIMEZONE)
    except pytz.UnknownTimeZoneError:
        # pytz before 2022b knows only the old name of the same zone
        if TIMEZONE != "Europe/Kyiv":
            raise
        return pytz.timezone(LEGACY_TIMEZONE)

def get_current_kyiv_time():
    """Get current time in Kyiv timezone"""
    return datetime.now(get_kyiv_timezone())

def generate_unique_filename(original_filename: str) -> str:
    """Generate a unique filename for uploaded files"""
    file_extension = os.path.splitext(original_filename)[1]
    unique_id = str(uuid.uuid4())
    return f"{unique_id}{file_extension}"

def get_organized_media_path(user_id: int, media_type: str = 'photo') -> tuple[str, str]:
    """
    Generate organized path for media storage with date-based folders
    Returns: (full_path, relative_path_for_db)
    """
    current_date = get_current_kyiv_time()
    year_month = current_date.strftime('%Y-%m')
    day = current_date.strftime('%d')
    
    # Create organized folder structure: uploads/YYYY-MM/DD/user_id/media_type/
    folder_structure = os.path.join(year_month, day, str(user_id), media_type)
    full_folder_path = os.path.join(UPLOADS_DIR, folder_structure)
    
    # Create directories if they don't exist
    os.makedirs(full_folder_path, exist_ok=True)
    
    return full_folder_path, folder_structure

def cleanup_old_media_files():
    """
    Clean up media files that are 7+ days old and have been successfully posted
    This function should be called periodically
    """
    from bot.database import Database, serialize_dt
    from config import DATA_DIR

    current_time = get_current_kyiv_time()
    # Serialize the cutoff the same way posted_at is stored so the SQL
    # string comparison is format-consistent
    cleanup_cutoff = serialize_dt(current_time - timedelta(days=7))

    logger.info(f"Starting media cleanup for files posted before {cleanup_cutoff}")

    # Get all posted files that are ready for cleanup
    conn = Database.get_connection()
    cursor = conn.cursor()

    cursor.execute('''
        SELECT id, file_path, user_id, media_type, posted_at
        FROM posts
        WHERE status = 'posted'
        AND posted_at < ?
        AND cleanup_date IS NULL
    ''', (cleanup_cutoff,))

    cleanup_candidates = cursor.fetchall()
    cleaned_count = 0
    now_iso = serialize_dt(current_time)

    # Files that a post not yet published (or a deleted one that can be restored)
    # still uses stay: rows can share a file after a backup restore
    cursor.execute("SELECT file_path, media_bundle_json FROM posts WHERE status != 'posted'")
    still_needed = {
        Database._media_path_key(path)
        for row in cursor.fetchall()
        for path in Database._post_media_paths(*row)
    }

    for post_id, file_path, user_id, media_type, posted_at in cleanup_candidates:
        try:
            # Resolve legacy relative paths against DATA_DIR (same rule as the scheduler)
            actual_path = file_path if os.path.isabs(file_path) else os.path.join(DATA_DIR, file_path)

            # Delete the file; a missing file also counts as handled
            if Database._media_path_key(file_path) in still_needed:
                # Leave cleanup_date unset so a later run removes the file once
                # the other post no longer needs it (purge keeps it while this
                # row still points at it)
                logger.info(f"Kept media file {actual_path}: another post still uses it")
                continue
            if os.path.exists(actual_path):
                os.remove(actual_path)
                logger.info(f"Cleaned up media file: {actual_path}")
                cleaned_count += 1

            # Mark as cleaned up in database
            cursor.execute('''
                UPDATE posts
                SET cleanup_date = ?
                WHERE id = ?
            ''', (now_iso, post_id))

        except Exception as e:
            logger.error(f"Failed to cleanup file {file_path}: {e}")

    conn.commit()
    conn.close()

    logger.info(f"Media cleanup completed: {cleaned_count} files cleaned up")
    return cleaned_count

async def cleanup_empty_directories(base_path: str = None):
    """
    Clean up empty directories in the organized media structure
    """
    if base_path is None:
        base_path = UPLOADS_DIR
    
    cleaned_dirs = 0
    
    # Walk through directory tree from bottom up
    for root, dirs, files in os.walk(base_path, topdown=False):
        for directory in dirs:
            dir_path = os.path.join(root, directory)
            try:
                # Try to remove directory if it's empty
                if not os.listdir(dir_path):
                    os.rmdir(dir_path)
                    logger.info(f"Cleaned up empty directory: {dir_path}")
                    cleaned_dirs += 1
            except OSError:
                # Directory not empty or permission error, skip
                continue
    
    logger.info(f"Directory cleanup completed: {cleaned_dirs} empty directories removed")
    return cleaned_dirs

def get_user_disk_usage(user_id: int) -> int:
    """Total bytes of stored media belonging to a user.

    Media is stored under uploads/YYYY-MM/DD/<user_id>/<type>/, so we sum
    every file inside directories named after the user id.
    """
    total = 0
    user_dir = str(user_id)
    for root, dirs, files in os.walk(UPLOADS_DIR):
        if user_dir in root.split(os.sep):
            for f in files:
                try:
                    total += os.path.getsize(os.path.join(root, f))
                except OSError:
                    pass
    return total

def check_storage_quota(user_id: int, incoming_bytes: int):
    """Raise ValueError if storing incoming_bytes would exceed the user's quota."""
    from config import MAX_USER_STORAGE_MB
    if not MAX_USER_STORAGE_MB or not user_id:
        return
    quota = MAX_USER_STORAGE_MB * 1024 * 1024
    used = get_user_disk_usage(user_id)
    if used + (incoming_bytes or 0) > quota:
        used_mb = used / (1024 * 1024)
        raise ValueError(
            f"Storage quota reached ({used_mb:.0f} of {MAX_USER_STORAGE_MB} MB used). "
            f"Schedule or discard some queued posts to free space - published "
            f"media is cleaned up automatically after 7 days."
        )

async def save_media_streaming(telegram_file, filename: str, media_type: str = 'photo', user_id: int = None) -> str:
    """Stream download and save media directly to disk for heavy files (memory optimized)"""
    check_storage_quota(user_id, getattr(telegram_file, 'file_size', None) or 0)
    if user_id:
        # Use organized storage
        organized_folder, relative_path = get_organized_media_path(user_id, media_type)
        file_path = os.path.join(organized_folder, filename)
        logger.info(f"Organized storage path: {relative_path}/{filename}")
    else:
        # Fallback to old method
        file_path = os.path.join(UPLOADS_DIR, filename)
    
    try:
        # Stream download directly to file to avoid loading into memory
        logger.info(f"Starting streaming download for {media_type}: {filename}")
        await telegram_file.download_to_drive(file_path)
        
        # Get file size after download
        file_size = os.path.getsize(file_path)
        file_size_mb = file_size / (1024 * 1024)
        logger.info(f"Successfully streamed {media_type} file: {file_size_mb:.2f} MB -> {file_path}")
        
        return file_path
        
    except Exception as e:
        logger.error(f"Failed to stream download {media_type} file {filename}: {e}")
        # Clean up partial file if it exists
        if os.path.exists(file_path):
            os.remove(file_path)
        raise ValueError(f"Could not download file: {e}")

def save_media(file_data: bytes, filename: str, media_type: str = 'photo', user_id: int = None) -> str:
    """Save media data to the uploads directory with optimized heavy file handling (fallback method)"""
    check_storage_quota(user_id, len(file_data))
    file_size_mb = len(file_data) / (1024 * 1024)
    logger.info(f"Processing {media_type} file: {file_size_mb:.2f} MB")
    
    if user_id:
        # Use organized storage
        organized_folder, relative_path = get_organized_media_path(user_id, media_type)
        file_path = os.path.join(organized_folder, filename)
        logger.info(f"Organized storage path: {relative_path}/{filename}")
    else:
        # Fallback to old method
        file_path = os.path.join(UPLOADS_DIR, filename)
    
    # Use buffered writing for large files to prevent memory issues
    try:
        with open(file_path, 'wb') as f:
            # Write in chunks for memory efficiency with large files
            chunk_size = 64 * 1024  # 64KB chunks
            if len(file_data) > chunk_size:
                for i in range(0, len(file_data), chunk_size):
                    f.write(file_data[i:i + chunk_size])
            else:
                f.write(file_data)
    except IOError as e:
        logger.error(f"Failed to save {media_type} file {filename}: {e}")
        raise ValueError(f"Could not save file: {e}")
    
    logger.info(f"Saved {media_type}: {file_path}")
    return file_path

def delete_media_file(file_path: str) -> bool:
    """Delete a media file from the uploads directory"""
    try:
        if os.path.exists(file_path):
            os.remove(file_path)
            logger.info(f"Deleted media file: {file_path}")
            return True
        else:
            logger.warning(f"File not found: {file_path}")
            return False
    except Exception as e:
        logger.error(f"Error deleting file {file_path}: {e}")
        return False

def get_media_type_from_extension(filename: str) -> str:
    """Get media type from file extension"""
    ext = os.path.splitext(filename)[1].lower()
    if ext in ['.jpg', '.jpeg', '.png', '.webp']:
        return 'photo'
    elif ext in ['.mp4', '.avi', '.mov', '.mkv', '.webm']:
        return 'video'
    elif ext in ['.mp3', '.wav', '.ogg', '.m4a', '.aac']:
        return 'audio'
    elif ext in ['.gif']:
        return 'animation'
    else:
        return 'document'

def _to_kyiv_wall_clock(dt: datetime) -> datetime:
    """Return dt as a naive Kyiv wall-clock datetime (naive input is taken as Kyiv)."""
    if dt.tzinfo is not None:
        return dt.astimezone(get_kyiv_timezone()).replace(tzinfo=None)
    return dt

def _window_slots(start_hour: int, end_hour: int, interval_hours: int, first_day: datetime):
    """Yield naive Kyiv slots on the daily grid, starting on first_day's date.

    The one window rule every scheduling path uses: slots are
    start_hour, start_hour + interval, ... while the hour is < end_hour,
    then the next day starts again at start_hour.
    """
    day = first_day.replace(hour=0, minute=0, second=0, microsecond=0)
    step = max(1, interval_hours)
    while True:
        hour = start_hour
        while hour < end_hour:
            yield day.replace(hour=hour)
            hour += step
        day += timedelta(days=1)

def calculate_schedule_times(start_hour: int, end_hour: int, interval_hours: int,
                           num_posts: int, start_date: Optional[datetime] = None) -> List[datetime]:
    """Calculate schedule times for posts with proper timezone handling.

    Slots follow the daily grid (see _window_slots). The first slot is the
    first grid slot at or after start_date - pass a midnight to start at that
    day's window start, or a time of day to start at the next slot from there.
    Without start_date the schedule starts tomorrow.

    Arithmetic runs on naive Kyiv wall-clock times and each result is
    localized at the end - replace()/timedelta on pytz-localized datetimes
    keeps a stale UTC offset across DST transitions.
    """
    kyiv_tz = get_kyiv_timezone()

    if start_date is None:
        start_date = get_current_kyiv_time().replace(tzinfo=None, hour=0, minute=0, second=0, microsecond=0)
        start_date += timedelta(days=1)  # Start from tomorrow

    # Work in naive Kyiv wall-clock time
    start_date = _to_kyiv_wall_clock(start_date)

    schedule_times = []
    if num_posts <= 0:
        return schedule_times

    for slot in _window_slots(start_hour, end_hour, interval_hours, start_date):
        if slot < start_date:
            continue
        schedule_times.append(slot)
        if len(schedule_times) >= num_posts:
            break

    # Localize each wall-clock time with its correct DST offset
    return [kyiv_tz.localize(t) for t in schedule_times]

def calculate_next_slot_times(start_hour: int, end_hour: int, interval_hours: int, num_posts: int,
                              after: Optional[datetime] = None,
                              not_before: Optional[datetime] = None) -> List[datetime]:
    """Schedule times starting at the first free grid slot.

    The first slot is strictly after both the current time and `after`
    (typically the latest already-scheduled post, so new posts never land on
    or before it), and no earlier than `not_before` when given.
    """
    threshold = _to_kyiv_wall_clock(get_current_kyiv_time())
    if after is not None:
        threshold = max(threshold, _to_kyiv_wall_clock(after))
    # Slots are on the hour, so one second past the threshold means "strictly after"
    start = threshold.replace(microsecond=0) + timedelta(seconds=1)
    if not_before is not None:
        start = max(start, _to_kyiv_wall_clock(not_before))
    return calculate_schedule_times(start_hour, end_hour, interval_hours, num_posts, start)

def format_schedule_summary(schedule_times: List[datetime], max_days: int = 7) -> str:
    """Format schedule times as a compact per-day grid.

    One line per day with the times inline, so the user sees the SHAPE of
    the schedule at a glance instead of a long numbered list:
        Mon 01.09: 10:00 · 12:00 · 14:00
    """
    if not schedule_times:
        return "No posts scheduled."

    total = len(schedule_times)

    # Group times by date, preserving order
    by_day = {}
    for t in schedule_times:
        by_day.setdefault(t.date(), []).append(t)

    days = list(by_day.keys())
    num_days = (schedule_times[-1].date() - schedule_times[0].date()).days + 1

    lines = [f"📅 {total} posts over {num_days} day{'s' if num_days > 1 else ''}:", ""]
    for day in days[:max_days]:
        times = " · ".join(t.strftime('%H:%M') for t in by_day[day])
        lines.append(f"• {day.strftime('%a %d.%m')}:  {times}")

    if len(days) > max_days:
        remaining_posts = sum(len(by_day[d]) for d in days[max_days:])
        lines.append(f"• ... {remaining_posts} more posts through {days[-1].strftime('%a %d.%m')}")

    return "\n".join(lines)

# Bug 15: limits for dates and intervals typed by the user
MAX_DAYS_AHEAD = 730          # about two years
MAX_INTERVAL_HOURS = 168      # one week
TOO_FAR_AHEAD_MESSAGE = "That's too far ahead. Pick a date within 2 years from now."
TOO_LONG_INTERVAL_MESSAGE = (f"That's too far ahead. The interval can be at most "
                             f"{MAX_INTERVAL_HOURS} hours (one week).")
_DATE_SHAPE = re.compile(r'^(\d+)-(\d{1,2})-(\d{1,2})$')


def is_too_far_ahead(when: datetime, now: Optional[datetime] = None) -> bool:
    """True when a Kyiv time lies more than MAX_DAYS_AHEAD days after now."""
    now = now or get_current_kyiv_time()
    return when > now + timedelta(days=MAX_DAYS_AHEAD)


def explain_bad_date(date_str: str, fallback: str) -> str:
    """Plain reason a typed YYYY-MM-DD date was refused.

    A year past the limit is "too far ahead"; a well-shaped date that does not
    exist (2027-02-29, 2027-13-01) is "not a real date"; anything else gets
    the fallback text.
    """
    match = _DATE_SHAPE.match(date_str.strip())
    if not match:
        return fallback
    if int(match.group(1)) > get_current_kyiv_time().year + MAX_DAYS_AHEAD // 365:
        return TOO_FAR_AHEAD_MESSAGE
    try:
        datetime(*(int(g) for g in match.groups()))
    except (ValueError, OverflowError):
        return f"{date_str.strip()} is not a real date"
    return fallback


def parse_date_input(text: str) -> Tuple[bool, Optional[datetime], int, str]:
    """Parse custom date input string"""
    try:
        parts = text.strip().split()
        if len(parts) != 3:
            return False, None, 0, "Please provide date, time and interval (e.g., '2025-07-25 10:00 2')"
        
        date_str, time_str, interval_str = parts
        
        # Parse date
        try:
            date_parts = date_str.split('-')
            if len(date_parts) != 3:
                return False, None, 0, "Date must be in YYYY-MM-DD format"
            year, month, day = map(int, date_parts)
        except ValueError:
            return False, None, 0, "Invalid date format. Use YYYY-MM-DD"
        bad_date = explain_bad_date(date_str, "")
        if bad_date:
            return False, None, 0, bad_date
        
        # Parse time
        try:
            time_parts = time_str.split(':')
            if len(time_parts) != 2:
                return False, None, 0, "Time must be in HH:MM format"
            hour, minute = map(int, time_parts)
            if not (0 <= hour <= 23) or not (0 <= minute <= 59):
                return False, None, 0, "Invalid time. Hour: 0-23, Minute: 0-59"
        except ValueError:
            return False, None, 0, "Invalid time format. Use HH:MM"
        
        # Parse interval
        try:
            interval_hours = int(interval_str)
            if interval_hours <= 0:
                return False, None, 0, "Interval must be a positive number"
            if interval_hours > MAX_INTERVAL_HOURS:
                return False, None, 0, TOO_LONG_INTERVAL_MESSAGE
        except ValueError:
            return False, None, 0, "Interval must be a number"
        
        # Create datetime in Kyiv timezone
        kyiv_tz = get_kyiv_timezone()
        start_datetime = kyiv_tz.localize(datetime(year, month, day, hour, minute))
        
        # Check if date is in the past
        current_time = get_current_kyiv_time()
        if start_datetime <= current_time:
            return False, None, 0, "Start time must be in the future"
        if is_too_far_ahead(start_datetime, current_time):
            return False, None, 0, TOO_FAR_AHEAD_MESSAGE
        
        return True, start_datetime, interval_hours, "Valid"
        
    except Exception as e:
        logger.info(f"Unreadable custom date input {text!r}: {e}")
        return False, None, 0, "Please provide date, time and interval (e.g., '2025-07-25 10:00 2')"

def calculate_custom_date_schedule(start_datetime: datetime, interval_hours: int, num_posts: int,
                                   start_hour: Optional[int] = None,
                                   end_hour: Optional[int] = None) -> List[datetime]:
    """Calculate schedule times starting from a custom date.

    Posts are interval_hours apart in Kyiv wall-clock time. With a daily
    window, a slot that falls outside start_hour <= hour < end_hour moves to
    the next day's start_hour and the sequence continues from there.
    Arithmetic is done on naive wall-clock times and localized at the end so
    each slot keeps its own DST offset.
    """
    kyiv_tz = get_kyiv_timezone()
    current_time = _to_kyiv_wall_clock(start_datetime)
    has_window = start_hour is not None and end_hour is not None
    schedule_times = []

    while len(schedule_times) < num_posts:
        if has_window and not (start_hour <= current_time.hour < end_hour):
            next_day = current_time if current_time.hour < start_hour else current_time + timedelta(days=1)
            current_time = next_day.replace(hour=start_hour, minute=0, second=0, microsecond=0)
            continue
        schedule_times.append(current_time)
        current_time += timedelta(hours=interval_hours)

    return [kyiv_tz.localize(t) for t in schedule_times]

def calculate_evenly_distributed_schedule(start_hour: int, end_hour: int, num_posts: int,
                                          start_date: Optional[datetime] = None,
                                          interval_hours: Optional[int] = None,
                                          not_before: Optional[datetime] = None) -> List[datetime]:
    """Calculate evenly distributed schedule times for posts within the daily window.

    All slots satisfy start_hour <= hour < end_hour. Slots at or before
    not_before (normally "now") are skipped, so a start date of today never
    produces times in the past.
    """
    kyiv_tz = get_kyiv_timezone()

    if start_date is None:
        start_date = get_current_kyiv_time().replace(tzinfo=None, hour=0, minute=0, second=0, microsecond=0)
        start_date += timedelta(days=1)  # Start from tomorrow

    # Work in naive Kyiv wall-clock time; localize at the end so each slot
    # gets its correct DST offset (see calculate_schedule_times)
    start_date = _to_kyiv_wall_clock(start_date).replace(hour=0, minute=0, second=0, microsecond=0)
    cutoff = _to_kyiv_wall_clock(not_before) if not_before is not None else None

    schedule_times = []

    if num_posts <= 0:
        return schedule_times

    if interval_hours and interval_hours > 0:
        # Fixed interval: the same grid as normal scheduling
        for slot in _window_slots(start_hour, end_hour, interval_hours, start_date):
            if cutoff is not None and slot <= cutoff:
                continue
            schedule_times.append(slot)
            if len(schedule_times) >= num_posts:
                break
    else:
        # Auto-distribute: fill each day's window with up to one post per
        # hour, spaced evenly so the last one is still before end_hour
        current_date = start_date
        while len(schedule_times) < num_posts:
            window_start = start_hour * 60
            if cutoff is not None and current_date.date() == cutoff.date():
                # Today: only whole hours after now
                minutes_now = cutoff.hour * 60 + cutoff.minute
                window_start = max(window_start, (minutes_now // 60 + 1) * 60)
            elif cutoff is not None and current_date.date() < cutoff.date():
                current_date += timedelta(days=1)
                continue
            window_minutes = end_hour * 60 - window_start
            if window_minutes > 0:
                remaining = num_posts - len(schedule_times)
                posts_today = min(remaining, window_minutes // 60)
                spacing = window_minutes / posts_today
                for i in range(posts_today):
                    total_minutes = window_start + int(i * spacing)
                    schedule_times.append(current_date.replace(hour=total_minutes // 60,
                                                               minute=total_minutes % 60))
            current_date += timedelta(days=1)

    # Localize each wall-clock time with its correct DST offset
    return [kyiv_tz.localize(t) for t in schedule_times]

def parse_bulk_edit_input(text: str) -> Tuple[bool, int, int, int, Optional[datetime], str]:
    """Parse bulk edit input: (valid, start_hour, end_hour, interval_hours, start_date, message).

    interval_hours is 0 for auto intervals; start_date is None for tomorrow.
    Formats: "10 20", "10 20 2", "10 20 2025-07-25", "10 20 2 2025-07-25".
    """
    usage = ("Please provide start hour, end hour, and optionally interval and date.\nExamples:\n"
             "• 10 20 (auto interval, tomorrow)\n• 10 20 2 (2 hour intervals, tomorrow)\n"
             "• 10 20 2 2025-07-25 (2 hour intervals, specific date)")

    def parse_date(date_str, bad_format_message):
        """Return (start_date, error_message)."""
        try:
            start_date = datetime.strptime(date_str, '%Y-%m-%d')
        except ValueError:
            return None, explain_bad_date(date_str, bad_format_message)
        now = get_current_kyiv_time()
        today = now.replace(tzinfo=None, hour=0, minute=0, second=0, microsecond=0)
        if start_date < today:
            return None, "Start date cannot be in the past"
        if is_too_far_ahead(get_kyiv_timezone().localize(start_date), now):
            return None, TOO_FAR_AHEAD_MESSAGE
        return get_kyiv_timezone().localize(start_date), ""

    try:
        parts = text.strip().split()
        if len(parts) < 2 or len(parts) > 4:
            return False, 0, 0, 0, None, usage

        start_hour = int(parts[0])
        end_hour = int(parts[1])
        interval_hours = None  # auto
        start_date = None
        error = ""

        if len(parts) >= 3:
            if parts[2].isdigit():
                interval_hours = int(parts[2])
                if len(parts) == 4:
                    start_date, error = parse_date(
                        parts[3], "Invalid date format. Use YYYY-MM-DD format.\nExample: 2025-07-25")
            elif len(parts) == 3:
                start_date, error = parse_date(
                    parts[2], "Third parameter must be either interval (1-24) or date (YYYY-MM-DD)")
            else:
                error = usage
        if error:
            return False, 0, 0, 0, None, error

        # Same window/interval rules as the schedule settings; auto interval checks as 1h
        valid, message = validate_schedule_params(start_hour, end_hour,
                                                  1 if interval_hours is None else interval_hours)
        if not valid:
            return False, 0, 0, 0, None, message

        return True, start_hour, end_hour, interval_hours or 0, start_date, ""

    except ValueError:
        return False, 0, 0, 0, None, "Invalid format. Use numbers for hours/interval and YYYY-MM-DD for date.\nExample: 10 20 2 2025-07-25"
    except Exception as e:
        logger.info(f"Unreadable bulk edit input {text!r}: {e}")
        return False, 0, 0, 0, None, usage

def validate_schedule_params(start_hour: int, end_hour: int, interval_hours: int) -> Tuple[bool, str]:
    """Validate scheduling parameters"""
    if not (0 <= start_hour <= 23):
        return False, "Start hour must be between 0 and 23"
    
    if not (0 <= end_hour <= 23):
        return False, "End hour must be between 0 and 23"
    
    if start_hour >= end_hour:
        return False, "Start hour must be less than end hour"
    
    if not (1 <= interval_hours <= 24):
        return False, "Interval must be between 1 and 24 hours"
    
    daily_hours = end_hour - start_hour
    if interval_hours > daily_hours:
        return False, f"Interval ({interval_hours}h) is longer than daily window ({daily_hours}h)"
    
    return True, "Valid parameters"

def parse_schedule_input(text: str) -> Tuple[bool, int, int, int, str]:
    """Parse schedule input text"""
    try:
        # Expected format: "start_hour end_hour interval_hours"
        # Example: "10 20 2" for 10am to 8pm every 2 hours
        parts = text.strip().split()
        
        if len(parts) != 3:
            return False, 0, 0, 0, "Please provide 3 numbers: start_hour end_hour interval_hours\nExample: 10 20 2"
        
        start_hour = int(parts[0])
        end_hour = int(parts[1])
        interval_hours = int(parts[2])
        
        valid, message = validate_schedule_params(start_hour, end_hour, interval_hours)
        
        return valid, start_hour, end_hour, interval_hours, message
        
    except ValueError:
        return False, 0, 0, 0, "Please provide valid numbers for scheduling parameters"

def get_media_icon(media_type: str) -> str:
    """Get emoji icon for media type"""
    icons = {
        'photo': '📸',
        'video': '🎥',
        'audio': '🎵',
        'animation': '🎬',
        'document': '📄',
        'document_image': '🖼️',  # Uncompressed image
        'document_video': '🎬'   # Uncompressed video
    }
    return icons.get(media_type, '📎')

def generate_mini_calendar(year: int, month: int, posts_by_date: Dict[str, List[Dict]]) -> str:
    """Generate a mini-calendar view with scheduled posts indicators (HTML)"""
    cal = calendar.monthcalendar(year, month)
    month_name = calendar.month_name[month]
    
    # Calendar header
    calendar_str = f"📅 <b>{month_name} {year}</b>\n\n"
    calendar_str += "<pre>"
    calendar_str += "Mo Tu We Th Fr Sa Su\n"
    
    # Calendar grid
    for week in cal:
        week_str = ""
        for day in week:
            if day == 0:
                week_str += "   "
            else:
                date_key = f"{year:04d}-{month:02d}-{day:02d}"
                if date_key in posts_by_date:
                    count = len(posts_by_date[date_key])
                    if count > 9:
                        week_str += "9+ "
                    else:
                        week_str += f"{count}● "
                else:
                    week_str += f"{day:2d} "
        calendar_str += week_str + "\n"
    
    calendar_str += "</pre>\n"
    calendar_str += "\n<b>Legend:</b> Number = posts scheduled that day • ● = indicator\n"
    
    return calendar_str

def escape_markdown(text: str) -> str:
    """Escape special characters for Telegram's LEGACY Markdown parse mode.

    The bot sends messages with parse_mode='Markdown' (legacy), where only
    _ * ` [ are special. Escaping MarkdownV2-only characters (. - ! etc.)
    here would render visible backslashes in messages.
    """
    if not text:
        return text

    for char in ('_', '*', '`', '['):
        text = text.replace(char, f'\\{char}')

    return text

def format_daily_schedule(date_str: str, posts: List[Dict]) -> str:
    """Format posts for a specific day as HTML (parse_mode='HTML')."""
    if not posts:
        return f"📅 <b>{html.escape(date_str)}</b>\n\nNo posts scheduled for this day."
    
    date_obj = datetime.strptime(date_str, '%Y-%m-%d')
    formatted_date = date_obj.strftime('%B %d, %Y')
    
    schedule_str = f"📅 <b>{formatted_date}</b>\n\n"
    
    # Group posts by time
    posts_by_time = {}
    for post in posts:
        time_key = post['scheduled_time'].strftime('%H:%M')
        if time_key not in posts_by_time:
            posts_by_time[time_key] = []
        posts_by_time[time_key].append(post)
    
    # Display posts ordered by time
    for time_key in sorted(posts_by_time.keys()):
        time_posts = posts_by_time[time_key]
        schedule_str += f"🕐 <b>{time_key}</b>\n"
        
        for post in time_posts:
            icon = get_media_icon(post['media_type'])
            recurring_icon = "🔄 " if post['is_recurring'] else ""
            
            # Channel name and caption are user text: escape after shortening
            channel_name = post['channel_name'][:15] + "..." if len(post['channel_name']) > 15 else post['channel_name']
            channel_name = html.escape(channel_name)
            
            desc_preview = ""
            if post['description']:
                desc_preview = post['description'][:30] + "..." if len(post['description']) > 30 else post['description']
                desc_preview = html.escape(desc_preview)
                desc_preview = f" - {desc_preview}"
            
            schedule_str += f"  {icon} {recurring_icon}→ {channel_name}{desc_preview}\n"
        
        schedule_str += "\n"
    
    return schedule_str

def get_calendar_navigation_dates(current_date: datetime) -> Tuple[datetime, datetime]:
    """Get previous and next month dates for navigation"""
    # Previous month
    if current_date.month == 1:
        prev_month = current_date.replace(year=current_date.year - 1, month=12)
    else:
        prev_month = current_date.replace(month=current_date.month - 1)
    
    # Next month
    if current_date.month == 12:
        next_month = current_date.replace(year=current_date.year + 1, month=1)
    else:
        next_month = current_date.replace(month=current_date.month + 1)
    
    return prev_month, next_month


def message_link(chat_id, message_id, username: Optional[str] = None) -> Optional[str]:
    """The t.me link of a message in a channel or supergroup, or None when it has none.

    A public chat (with a username) links as t.me/<username>/<id>; a private one as
    t.me/c/<internal id>/<id>, where the internal id is the chat id without its -100.
    Basic groups and private chats have no message links.
    """
    if message_id is None or chat_id is None:
        return None
    if username:
        return f"https://t.me/{username}/{message_id}"
    chat = str(chat_id)
    if chat.startswith("-100") and chat[4:].isdigit():
        return f"https://t.me/c/{chat[4:]}/{message_id}"
    return None
