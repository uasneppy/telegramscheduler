"""A channel typed as @username is stored by its numeric id.

The id never changes, so the same channel can't be added twice (once as @name, once as
-100...) and keeps working after the channel is renamed. Rows saved as @username by
older versions are moved to the numeric id when the channel is added again or when
/channels is opened; one that can't be found any more is kept and pointed out.
"""

import os
from types import SimpleNamespace

import pytest
from telegram.error import BadRequest

from editing_html_check import install
from handler_helpers import FakeBot, FakeContext, FakeMessage, FakeUpdate, FakeUser, press, run, run_command

from bot.database import Database
from bot.states import BotStates
from config import UPLOADS_DIR

NUMERIC = "-1001234567"
USERNAME = "@MyChan"


@pytest.fixture(autouse=True)
def html_checked(monkeypatch):
    install(monkeypatch)


class ChannelBot(FakeBot):
    """get_chat knows the channels in `chats` ({'@name' or id: (id, username)}); the user is admin everywhere."""

    def __init__(self, chats):
        super().__init__()
        self.chats = chats

    async def get_chat(self, chat_id):
        self.calls.append(('get_chat', {'chat_id': chat_id}))
        key = chat_id.lower() if isinstance(chat_id, str) else str(chat_id)
        for ref, (cid, username) in self.chats.items():
            if ref.lower() == key or str(cid) == key:
                return SimpleNamespace(id=cid, username=username, title="My Channel", type="channel")
        raise BadRequest("Chat not found")

    async def get_chat_member(self, chat_id, user_id):
        self.calls.append(('get_chat_member', {'chat_id': chat_id, 'user_id': user_id}))
        return SimpleNamespace(status='administrator')


def _bot():
    return ChannelBot({USERNAME: (int(NUMERIC), "MyChan")})


class BotUpdate(FakeUpdate):
    def __init__(self, user, message, bot):
        super().__init__(user, message=message)
        self._bot = bot

    def get_bot(self):
        return self._bot


def _type(user, bot, text):
    from bot.handlers.channels import handle_channel_input
    message = FakeMessage(user=user, text=text)
    _, session = Database.get_user_session(user.id)
    run(handle_channel_input(BotUpdate(user, message, bot), user, text, session))
    return message


def _add(user, bot, ref, name="My Channel"):
    Database.update_user_session(user.id, BotStates.WAITING_CHANNEL_ID)
    first = _type(user, bot, ref)
    return first, _type(user, bot, name)


def _channel_ids(user):
    return [c['channel_id'] for c in Database.get_user_channels(user.id)]


def _file(name):
    os.makedirs(UPLOADS_DIR, exist_ok=True)
    path = os.path.join(UPLOADS_DIR, name)
    with open(path, "wb") as f:
        f.write(b"x")
    return path


def _old_username_row(user):
    """A channel as older versions stored it: by @username, with a post, a signature and a batch."""
    Database.add_user_channel(user.id, USERNAME, "Old name")
    Database.set_channel_signature(user.id, USERNAME, "sig")
    post_id = Database.add_post(user.id, _file("old.jpg"), mode=1, channel_id=USERNAME)
    conn = Database.get_connection()
    conn.execute("INSERT INTO post_batches (user_id, batch_name, channel_id) VALUES (?, ?, ?)",
                 (user.id, "b1", USERNAME))
    conn.commit()
    conn.close()
    return post_id


def _batch_channel(user):
    conn = Database.get_connection()
    row = conn.execute("SELECT channel_id FROM post_batches WHERE user_id = ?", (user.id,)).fetchone()
    conn.close()
    return row[0]


def test_username_is_stored_as_numeric_id():
    user, bot = FakeUser(), _bot()
    _, done = _add(user, bot, USERNAME)
    assert _channel_ids(user) == [NUMERIC]
    assert "Channel Added" in done.texts()[-1] and NUMERIC in done.texts()[-1]
    # Admin check and test post went to the numeric id
    assert {kw['chat_id'] for m, kw in bot.calls if m in ('get_chat_member', 'send_message')} == {int(NUMERIC)}


def test_same_channel_by_username_and_by_id_is_one_row():
    user, bot = FakeUser(), _bot()
    _add(user, bot, USERNAME)
    _add(user, bot, USERNAME.lower())
    _add(user, bot, NUMERIC)
    assert _channel_ids(user) == [NUMERIC]


def test_unknown_username_is_not_stored():
    user, bot = FakeUser(), _bot()
    _, done = _add(user, bot, "@nosuchchannel")
    assert _channel_ids(user) == []
    assert "Could not verify" in done.texts()[-1]


@pytest.mark.parametrize("ref", [USERNAME, NUMERIC])
def test_adding_again_moves_an_old_username_row(ref):
    user, bot = FakeUser(), _bot()
    post_id = _old_username_row(user)

    _add(user, bot, ref, name="New name")

    assert _channel_ids(user) == [NUMERIC]
    channel = Database.get_user_channels(user.id)[0]
    assert channel['channel_name'] == "New name" and channel['signature'] == "sig"
    assert Database.get_post_by_id(post_id)['channel_id'] == NUMERIC
    assert _batch_channel(user) == NUMERIC


def test_forwarded_post_moves_an_old_username_row():
    from bot.handlers.channels import handle_forwarded_channel
    user, bot = FakeUser(), _bot()
    post_id = _old_username_row(user)
    message = FakeMessage(user=user)
    chat = SimpleNamespace(id=int(NUMERIC), username="MyChan", title="My Channel", type="channel")
    run(handle_forwarded_channel(BotUpdate(user, message, bot), user, chat, {}))
    assert _channel_ids(user) == [NUMERIC]
    assert Database.get_post_by_id(post_id)['channel_id'] == NUMERIC


def test_opening_channels_moves_old_username_rows():
    from bot.handlers import channels_handler
    user, bot = FakeUser(), _bot()
    post_id = _old_username_row(user)
    Database.update_user_session(user.id, BotStates.MODE1_PHOTOS, {'selected_channel_id': USERNAME})

    msg = run(run_command(channels_handler, user, FakeContext(bot=bot)))

    assert _channel_ids(user) == [NUMERIC]
    channel = Database.get_user_channels(user.id)[0]
    assert channel['channel_name'] == "Old name" and channel['signature'] == "sig"
    assert Database.get_post_by_id(post_id)['channel_id'] == NUMERIC
    assert _batch_channel(user) == NUMERIC
    assert Database.get_user_session(user.id)[1]['selected_channel_id'] == NUMERIC
    assert NUMERIC in msg.texts()[-1]


def test_username_row_that_cannot_be_found_is_kept_and_pointed_out():
    from bot.handlers import channels_handler
    user = FakeUser()
    Database.add_user_channel(user.id, "@renamed_away", "Lost")
    msg = run(run_command(channels_handler, user, FakeContext(bot=ChannelBot({}))))
    assert _channel_ids(user) == ["@renamed_away"]
    assert "could not be found" in msg.texts()[-1]


def test_channel_list_button_moves_old_username_rows():
    user, bot = FakeUser(), _bot()
    _old_username_row(user)
    query = run(press(user, "channels_list", FakeContext(bot=bot)))
    assert _channel_ids(user) == [NUMERIC]
    assert NUMERIC in query.last_text()
