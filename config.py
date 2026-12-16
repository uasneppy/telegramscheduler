"""
Configuration settings for the Telegram bot
"""

import os

# Bot configuration
BOT_TOKEN = os.getenv("BOT_TOKEN", None)

# Access control: comma-separated list of Telegram user IDs allowed to use the bot,
# e.g. ALLOWED_USER_IDS="123456789,987654321".
# SECURITY: if unset or empty, the bot is open to EVERY Telegram user who finds it
# (a warning is logged at startup). Set this in any real deployment.
def _parse_allowed_user_ids(raw):
    ids = set()
    for part in (raw or "").split(","):
        part = part.strip()
        if part:
            try:
                ids.add(int(part))
            except ValueError:
                raise ValueError(f"ALLOWED_USER_IDS contains a non-numeric entry: {part!r}")
    if raw and not ids:
        # Set, but to nothing usable (" , ", "   "): a typo must not open the bot to everyone
        raise ValueError(
            f"ALLOWED_USER_IDS is set to {raw!r} but lists no user ID. "
            "Fix it, or remove the variable to run the bot open to everyone."
        )
    return ids

ALLOWED_USER_IDS = _parse_allowed_user_ids(os.getenv("ALLOWED_USER_IDS"))

# Optional: chat ID that receives unexpected-error reports (e.g. your own
# Telegram user ID). Unset = errors only go to the log.
ADMIN_CHAT_ID = os.getenv("ADMIN_CHAT_ID") or None


def _parse_bool(raw, default):
    """An on/off env switch: false/0/no/off is off, true/1/yes/on is on, unset or empty is the default."""
    value = (raw or "").strip().lower()
    if value in ("false", "0", "no", "off"):
        return False
    if value in ("true", "1", "yes", "on"):
        return True
    return default


def _parse_hour(raw, default):
    """An hour of the day (0-23); anything else is the default."""
    try:
        hour = int((raw or "").strip())
    except ValueError:
        return default
    return hour if 0 <= hour <= 23 else default


# Nightly off-site backup: once a night a compressed copy of the database is sent to
# ADMIN_CHAT_ID as a document (only when ADMIN_CHAT_ID is set). NIGHTLY_DB_BACKUP=false
# turns it off; NIGHTLY_DB_BACKUP_HOUR is the hour it runs, Kyiv time (default 4).
NIGHTLY_DB_BACKUP = _parse_bool(os.getenv("NIGHTLY_DB_BACKUP"), default=True)
NIGHTLY_DB_BACKUP_HOUR = _parse_hour(os.getenv("NIGHTLY_DB_BACKUP_HOUR"), default=4)

# Channel configuration (optional - bot supports multi-channel)
CHANNEL_ID = os.getenv("TELEGRAM_CHANNEL_ID", None)

# File paths — use DATA_DIR env var (default /data) so Docker volume mounts work
DATA_DIR = os.getenv("DATA_DIR", "/data")
DATABASE_PATH = os.path.join(DATA_DIR, "bot_data.db")
UPLOADS_DIR = os.path.join(DATA_DIR, "uploads")
THUMBS_DIR = os.path.join(DATA_DIR, "thumbs")

# Web board (optional): the board is off unless WEB_BASE_URL is set, e.g.
# WEB_BASE_URL="https://board.example.com". A trailing "/" is stripped.
WEB_BASE_URL = (os.getenv("WEB_BASE_URL") or "").strip().rstrip("/") or None
WEB_HOST = os.getenv("WEB_HOST", "0.0.0.0")
try:
    WEB_PORT = int(os.getenv("WEB_PORT", "8080"))
except ValueError:
    WEB_PORT = 8080

# Timezone settings. "Europe/Kyiv" is the current IANA name; "Europe/Kiev" is the
# deprecated alias of the same zone (bot/utils.py falls back to it on a pytz too old
# to know the new name).
TIMEZONE = "Europe/Kyiv"
LEGACY_TIMEZONE = "Europe/Kiev"

# Default scheduling settings
DEFAULT_START_HOUR = 10  # 10 AM
DEFAULT_END_HOUR = 20    # 8 PM
DEFAULT_INTERVAL_HOURS = 2  # Every 2 hours

# File size limits (in bytes) - REMOVED FOR UNLIMITED UPLOADS
# MAX_FILE_SIZE = 20 * 1024 * 1024  # 20 MB - DISABLED
MAX_FILE_SIZE = None  # No file size limit

# Per-user storage quota in MB for uploaded media (0 = unlimited).
# Protects the server disk from one careless user filling it.
try:
    MAX_USER_STORAGE_MB = int(os.getenv("MAX_USER_STORAGE_MB", "2048"))
except ValueError:
    MAX_USER_STORAGE_MB = 2048

# Conversation states live in bot/states.py; the name stays importable from here.
from bot.states import BotStates  # noqa: E402,F401
