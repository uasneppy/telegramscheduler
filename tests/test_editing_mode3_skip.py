"""Bug 11: guided captioning's Skip button refers to one media item.

A double tap on Skip sends two presses of the same button; the second one arrives
after the first already saved that item and showed the next one. It must not skip
the next item, which the user never saw.
"""

import os

import pytest

from editing_html_check import install
from handler_helpers import FakeBot, FakeChat, FakeContext, FakeMessage, FakeUser, press, run

from bot.database import Database
from bot.states import BotStates
from config import UPLOADS_DIR

CHANNEL = "-1001"


@pytest.fixture(autouse=True)
def html_checked(monkeypatch):
    install(monkeypatch)


class BotMessage(FakeMessage):
    """A message whose get_bot() is the context's bot, as in PTB."""

    def __init__(self, user, bot):
        super().__init__(chat=FakeChat(user.id))
        self._bot = bot

    def get_bot(self):
        return self._bot


def _file(name):
    os.makedirs(UPLOADS_DIR, exist_ok=True)
    path = os.path.join(UPLOADS_DIR, name)
    with open(path, "wb") as f:
        f.write(b"x")
    return path


@pytest.fixture
def user():
    u = FakeUser()
    Database.add_user_channel(u.id, CHANNEL, "Chan")
    return u


def _start_captioning(user, count=3):
    items = [{'file_path': _file(f"m3_{i}.jpg"), 'media_type': 'photo'} for i in range(count)]
    Database.update_user_session(user.id, BotStates.MODE3_CAPTIONING, {
        'selected_channel_id': CHANNEL, 'current_caption_index': 0, 'media_items': items,
    })
    return items


def _skip_button(bot):
    """The callback data of the Skip button on the newest prompt the bot sent."""
    for method, kwargs in reversed(bot.calls):
        markup = kwargs.get('reply_markup')
        if markup is None:
            continue
        for row in markup.inline_keyboard:
            for button in row:
                if button.callback_data.startswith("mode3_skip_caption"):
                    return button.callback_data
    raise AssertionError("no Skip button sent")


def _show_first_prompt(user, ctx):
    from bot.handlers.editing import show_mode3_caption_prompt
    _, session = Database.get_user_session(user.id)
    run(show_mode3_caption_prompt(BotMessage(user, ctx.bot), user, session, 0))
    return _skip_button(ctx.bot)


def _saved(user):
    return [p for p in Database.get_unscheduled_posts(user.id) if p['mode'] == 3]


def test_second_press_of_the_same_skip_button_is_ignored(user):
    ctx = FakeContext(bot=FakeBot())
    _start_captioning(user)
    first_skip = _show_first_prompt(user, ctx)

    run(press(user, first_skip, ctx, message=BotMessage(user, ctx.bot)))
    second = run(press(user, first_skip, ctx, message=BotMessage(user, ctx.bot)))

    _, session = Database.get_user_session(user.id)
    assert session['current_caption_index'] == 1
    assert len(_saved(user)) == 1
    assert 'post_id' not in session['media_items'][1]
    assert second.alert() and "already" in second.alert().lower()


def test_each_prompt_skips_its_own_item(user):
    ctx = FakeContext(bot=FakeBot())
    items = _start_captioning(user, 2)
    first_skip = _show_first_prompt(user, ctx)
    run(press(user, first_skip, ctx, message=BotMessage(user, ctx.bot)))
    second_skip = _skip_button(ctx.bot)

    assert second_skip != first_skip
    run(press(user, second_skip, ctx, message=BotMessage(user, ctx.bot)))

    mode, session = Database.get_user_session(user.id)
    assert [p['file_path'] for p in _saved(user)] == [i['file_path'] for i in items]
    assert all(p['description'] is None for p in _saved(user))
    assert session.get('mode3_ready_to_schedule')


def test_skip_from_an_older_guided_upload_is_ignored(user):
    """Index 0 of an earlier upload is not index 0 of this one."""
    ctx = FakeContext(bot=FakeBot())
    _start_captioning(user, 2)
    old_skip = _show_first_prompt(user, ctx)
    new_items = [{'file_path': _file(f"n_{i}.jpg"), 'media_type': 'photo'} for i in range(2)]
    Database.update_user_session(user.id, BotStates.MODE3_CAPTIONING, {
        'selected_channel_id': CHANNEL, 'current_caption_index': 0, 'media_items': new_items,
    })

    query = run(press(user, old_skip, ctx, message=BotMessage(user, ctx.bot)))

    assert _saved(user) == []
    assert Database.get_user_session(user.id)[1]['current_caption_index'] == 0
    assert query.alert()
