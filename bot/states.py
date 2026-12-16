"""Named conversation states.

A user's state is stored as a string in user_sessions.current_mode (and read
back from Database.get_user_session). The values below are exactly the strings
the bot has always stored, so sessions saved by an older version keep working:
never change a value, only add new names.
"""


class BotStates:
    """Values of user_sessions.current_mode: what the bot expects the user to send next."""

    IDLE = "idle"

    # Upload modes
    MODE1_PHOTOS = "mode1_photos"
    MODE2_PHOTOS = "mode2_photos"
    MODE2_DESCRIPTION = "mode2_description"
    MODE3_UPLOADING = "mode3_uploading"
    MODE3_CAPTIONING = "mode3_captioning"

    # Scheduling
    WAITING_SCHEDULE_INPUT = "waiting_schedule_input"
    WAITING_DATE_INPUT = "waiting_date_input"
    WAITING_DESCRIPTION_INPUT = "waiting_description_input"
    WAITING_BULK_EDIT_INPUT = "waiting_bulk_edit_input"
    AWAITING_RESCHEDULE_SETTINGS = "awaiting_reschedule_settings"

    # Channels
    WAITING_CHANNEL_ID = "waiting_channel_id"
    WAITING_CHANNEL_NAME = "waiting_channel_name"
    WAITING_CHANNEL_SIGNATURE = "waiting_channel_signature"
    WAITING_CHANNEL_SCHEDULE = "waiting_channel_schedule"
    WAITING_CHANNEL_BLACKOUTS = "waiting_channel_blackouts"

    # Recurring posts
    RECURRING_MODE = "recurring_mode"
    RECURRING_DESCRIPTION = "recurring_description"
    RECURRING_SCHEDULE = "recurring_schedule"
    WAITING_RECURRING_HOURS = "waiting_recurring_hours"
    WAITING_RECURRING_COUNT = "waiting_recurring_count"
    WAITING_RECURRING_DATE = "waiting_recurring_date"
    WAITING_RECURRING_START_TIME = "waiting_recurring_start_time"
    # These four were stored in upper case from the start; keep them that way.
    RECURRING_BULK_CHANNEL = "RECURRING_BULK_CHANNEL"
    RECURRING_START_TIME = "RECURRING_START_TIME"
    RECURRING_END_CONDITION = "RECURRING_END_CONDITION"
    RECURRING_MANAGE = "RECURRING_MANAGE"
    RECURRING_EDIT_CAPTION = "RECURRING_EDIT_CAPTION"
    RECURRING_EDIT_END_DATE = "RECURRING_EDIT_END_DATE"

    # Batches
    BATCH_MODE1_PHOTOS = "batch_mode1_photos"
    BATCH_MODE2_PHOTOS = "batch_mode2_photos"
    BATCH_MODE2_DESCRIPTION = "batch_mode2_description"
    WAITING_BATCH_NAME = "waiting_batch_name"
    MULTI_BATCH_MENU = "multi_batch_menu"

    # Preview and editing
    PREVIEW_MODE = "preview_mode"
    EDIT_POSTS_MENU = "edit_posts_menu"
    EDIT_POST_CAPTION = "edit_post_caption"
    EDIT_POST_MEDIA = "edit_post_media"
    EDIT_POST_SCHEDULE = "edit_post_schedule"
    WAITING_CAPTION_EDIT = "waiting_caption_edit"
    EDITING_CAPTION = "editing_caption"
    AWAITING_CAPTION_INPUT = "awaiting_caption_input"

    # Settings and backups
    WAITING_BACKUP_NAME = "waiting_backup_name"

    # Content (round 3): link buttons for one post, picking several channels for an upload
    WAITING_POST_BUTTONS = "waiting_post_buttons"
    PICKING_UPLOAD_CHANNELS = "picking_upload_channels"
    # Channel options: a custom auto-delete delay; a new caption for a published post
    WAITING_AUTODELETE_CUSTOM = "waiting_autodelete_custom"
    EDIT_PUBLISHED_CAPTION = "edit_published_caption"


class RecurringSetup:
    """Values of session_data['mode'] / recurring_config['mode'] while a recurring post is set up."""

    # One post, already saved (its id is in post_id)
    INDIVIDUAL_WITH_ID = "individual_with_id"
    # Every queued post of a channel
    BULK = "bulk"
