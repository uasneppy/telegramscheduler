"""Named session states: the stored strings never change, and handlers use the names."""

import ast
import glob
import os

import config
from bot.states import BotStates, RecurringSetup

from handler_helpers import FakeContext, FakeUser, run, send_text
from bot.database import Database

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Every value a released version has written to user_sessions.current_mode.
# A session saved before an upgrade must still be understood after it.
STORED_VALUES = {
    "IDLE": "idle",
    "MODE1_PHOTOS": "mode1_photos",
    "MODE2_PHOTOS": "mode2_photos",
    "MODE2_DESCRIPTION": "mode2_description",
    "MODE3_UPLOADING": "mode3_uploading",
    "MODE3_CAPTIONING": "mode3_captioning",
    "WAITING_SCHEDULE_INPUT": "waiting_schedule_input",
    "WAITING_DATE_INPUT": "waiting_date_input",
    "WAITING_DESCRIPTION_INPUT": "waiting_description_input",
    "WAITING_BULK_EDIT_INPUT": "waiting_bulk_edit_input",
    "AWAITING_RESCHEDULE_SETTINGS": "awaiting_reschedule_settings",
    "WAITING_CHANNEL_ID": "waiting_channel_id",
    "WAITING_CHANNEL_NAME": "waiting_channel_name",
    "WAITING_CHANNEL_SIGNATURE": "waiting_channel_signature",
    "RECURRING_MODE": "recurring_mode",
    "RECURRING_DESCRIPTION": "recurring_description",
    "RECURRING_SCHEDULE": "recurring_schedule",
    "WAITING_RECURRING_HOURS": "waiting_recurring_hours",
    "WAITING_RECURRING_COUNT": "waiting_recurring_count",
    "WAITING_RECURRING_DATE": "waiting_recurring_date",
    "WAITING_RECURRING_START_TIME": "waiting_recurring_start_time",
    "RECURRING_BULK_CHANNEL": "RECURRING_BULK_CHANNEL",
    "RECURRING_START_TIME": "RECURRING_START_TIME",
    "RECURRING_END_CONDITION": "RECURRING_END_CONDITION",
    "RECURRING_MANAGE": "RECURRING_MANAGE",
    "RECURRING_EDIT_CAPTION": "RECURRING_EDIT_CAPTION",
    "RECURRING_EDIT_END_DATE": "RECURRING_EDIT_END_DATE",
    "BATCH_MODE1_PHOTOS": "batch_mode1_photos",
    "BATCH_MODE2_PHOTOS": "batch_mode2_photos",
    "BATCH_MODE2_DESCRIPTION": "batch_mode2_description",
    "WAITING_BATCH_NAME": "waiting_batch_name",
    "MULTI_BATCH_MENU": "multi_batch_menu",
    "PREVIEW_MODE": "preview_mode",
    "EDIT_POSTS_MENU": "edit_posts_menu",
    "EDIT_POST_CAPTION": "edit_post_caption",
    "EDIT_POST_MEDIA": "edit_post_media",
    "EDIT_POST_SCHEDULE": "edit_post_schedule",
    "WAITING_CAPTION_EDIT": "waiting_caption_edit",
    "EDITING_CAPTION": "editing_caption",
    "AWAITING_CAPTION_INPUT": "awaiting_caption_input",
    "WAITING_BACKUP_NAME": "waiting_backup_name",
}


def _states(cls):
    return {name: value for name, value in vars(cls).items() if name.isupper()}


def test_state_values_are_the_stored_strings():
    states = _states(BotStates)
    for name, value in STORED_VALUES.items():
        assert states.get(name) == value, name
    assert len(set(states.values())) == len(states), "two names share one stored value"


def test_recurring_setup_values_are_the_stored_strings():
    assert _states(RecurringSetup) == {"INDIVIDUAL_WITH_ID": "individual_with_id", "BULK": "bulk"}


def test_config_still_exports_bot_states():
    assert config.BotStates is BotStates


def test_an_empty_session_reads_as_idle():
    assert Database.get_user_session(424242) == (BotStates.IDLE, {})


def test_handlers_store_named_states_only():
    """Each state the bot stores goes through a BotStates name, not a bare string."""
    literals = []
    for path in sorted(glob.glob(os.path.join(ROOT, "bot", "**", "*.py"), recursive=True)):
        tree = ast.parse(open(path, encoding="utf-8").read())
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and getattr(node.func, "attr", None) == "update_user_session":
                state = node.args[1] if len(node.args) > 1 else next(
                    (k.value for k in node.keywords if k.arg == "mode"), None)
                if isinstance(state, ast.Constant):
                    literals.append(f"{os.path.relpath(path, ROOT)}:{node.lineno} {state.value!r}")
    assert literals == []


def test_a_session_stored_as_a_bare_string_still_routes():
    """A user mid-way through a step when the bot was upgraded keeps going."""
    user = FakeUser()
    Database.add_user_channel(user.id, "@foundations_chan", "Chan")
    Database.update_user_session(user.id, "waiting_channel_signature",
                                 {"signature_channel_id": "@foundations_chan"})
    run(send_text(user, "— my sign-off", FakeContext()))
    assert Database.get_channel_signature(user.id, "@foundations_chan") == "— my sign-off"
    assert Database.get_user_session(user.id)[0] == BotStates.IDLE
