"""A channel signature that would push a caption past 1024 characters is skipped when
the post is published; the user is told so when they set the signature and when they
save a caption that is too long for it, instead of finding out from the channel.
"""

import os

import pytest

from editing_html_check import install
from handler_helpers import FakeBot, FakeChat, FakeContext, FakeMessage, FakeUpdate, FakeUser, RecordingScheduler, \
    press, run, send_text

from bot.database import Database
from bot.states import BotStates
from config import UPLOADS_DIR

CHANNEL = "-1001"
SIGNATURE = "— Follow us: @example_channel"     # 30 characters
FITS = "a" * (1024 - len(SIGNATURE) - 2)        # caption + "\n\n" + signature = 1024
TOO_LONG = FITS + "b"                           # one over


@pytest.fixture(autouse=True)
def html_checked(monkeypatch):
    install(monkeypatch)


@pytest.fixture
def user():
    u = FakeUser()
    Database.add_user_channel(u.id, CHANNEL, "Chan")
    return u


def _file(name):
    os.makedirs(UPLOADS_DIR, exist_ok=True)
    path = os.path.join(UPLOADS_DIR, name)
    with open(path, "wb") as f:
        f.write(b"x")
    return path


_n = iter(range(10_000))


def _post(user, caption):
    return Database.add_post(user.id, _file(f"s{next(_n)}.jpg"), mode=2, channel_id=CHANNEL, description=caption)


def _warned(text):
    return "without the signature" in text


# --- setting the signature ---------------------------------------------------------------


def _set_signature(user, signature=SIGNATURE):
    Database.update_user_session(user.id, BotStates.WAITING_CHANNEL_SIGNATURE, {'signature_channel_id': CHANNEL})
    return run(send_text(user, signature, FakeContext())).texts()[-1]


def test_setting_a_signature_names_queued_posts_it_does_not_fit(user):
    _post(user, TOO_LONG)
    _post(user, TOO_LONG)
    _post(user, FITS)
    text = _set_signature(user)
    assert Database.get_channel_signature(user.id, CHANNEL) == SIGNATURE
    assert _warned(text) and "2 queued posts" in text


def test_setting_a_signature_that_fits_everything_says_nothing_extra(user):
    _post(user, FITS)
    _post(user, None)
    assert not _warned(_set_signature(user))


# --- saving a caption for a channel with a signature ---------------------------------------


@pytest.fixture
def signed(user):
    Database.set_channel_signature(user.id, CHANNEL, SIGNATURE)
    return user


class _File:
    async def download_to_drive(self, path):
        with open(path, "wb") as f:
            f.write(b"x")

    async def download_as_bytearray(self):
        return bytearray(b"x")


class _Photo:
    file_id = "p1"
    file_size = 1

    async def get_file(self):
        return _File()


@pytest.mark.parametrize("caption,warned", [(TOO_LONG, True), (FITS, False)])
def test_mode2_upload(signed, caption, warned):
    from bot.handlers import media_handler
    Database.update_user_session(signed.id, BotStates.MODE2_PHOTOS, {'selected_channel_id': CHANNEL})
    ctx = FakeContext()

    async def get_file(file_id):
        return _File()
    ctx.bot.get_file = get_file
    message = FakeMessage(user=signed, caption=caption, photo=[_Photo()])
    run(media_handler(FakeUpdate(signed, message=message), ctx))
    assert Database.get_unscheduled_posts(signed.id)[0]['description'] == caption
    assert _warned(message.texts()[-1]) is warned


@pytest.mark.parametrize("caption,warned", [(TOO_LONG, True), (FITS, False)])
def test_editposts_caption(signed, caption, warned):
    post_id = _post(signed, "short")
    ctx = FakeContext(scheduler=RecordingScheduler())
    run(press(signed, f"editposts_caption_{post_id}", ctx))
    msg = run(send_text(signed, caption, ctx))
    assert Database.get_post_by_id(post_id)['description'] == caption
    assert _warned(msg.texts()[-1]) is warned


@pytest.mark.parametrize("state,key", [
    (BotStates.WAITING_CAPTION_EDIT, 'editing_post_id'),
    (BotStates.WAITING_DESCRIPTION_INPUT, 'editing_post_id'),
])
def test_other_caption_edits(signed, state, key):
    post_id = _post(signed, "short")
    Database.update_user_session(signed.id, state, {key: post_id})
    msg = run(send_text(signed, TOO_LONG, FakeContext()))
    assert Database.get_post_by_id(post_id)['description'] == TOO_LONG
    assert any(_warned(t) for t in msg.texts())


def test_edit_captions_flow(signed):
    post_id = _post(signed, "short")
    Database.update_user_session(signed.id, BotStates.AWAITING_CAPTION_INPUT,
                                 {'channel_id': CHANNEL, 'post_index': 0, 'post_id': post_id})
    msg = run(send_text(signed, TOO_LONG, FakeContext()))
    assert any(_warned(t) for t in msg.texts())


class BotMessage(FakeMessage):
    def __init__(self, user, bot, text=None):
        super().__init__(user=user, text=text, chat=FakeChat(user.id))
        self._bot = bot

    def get_bot(self):
        return self._bot


@pytest.mark.parametrize("caption,warned", [(TOO_LONG, True), (FITS, False)])
def test_guided_caption(signed, caption, warned):
    from bot.handlers.editing import handle_mode3_caption_input
    Database.update_user_session(signed.id, BotStates.MODE3_CAPTIONING, {
        'selected_channel_id': CHANNEL, 'current_caption_index': 0,
        'media_items': [{'file_path': _file("g.jpg"), 'media_type': 'photo'},
                        {'file_path': _file("h.jpg"), 'media_type': 'photo'}],
    })
    bot = FakeBot()
    message = BotMessage(signed, bot, text=caption)
    _, session = Database.get_user_session(signed.id)
    run(handle_mode3_caption_input(FakeUpdate(signed, message=message), signed, session, FakeContext(bot=bot)))
    assert Database.get_unscheduled_posts(signed.id)[0]['description'] == caption
    assert any(_warned(t) for t in message.texts()) is warned


def test_no_signature_no_warning(user):
    post_id = _post(user, "short")
    ctx = FakeContext(scheduler=RecordingScheduler())
    run(press(user, f"editposts_caption_{post_id}", ctx))
    msg = run(send_text(user, TOO_LONG, ctx))
    assert not _warned(msg.texts()[-1])
