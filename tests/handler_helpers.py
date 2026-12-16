"""Fakes for driving the Telegram handlers end to end in tests.

The handlers only touch a small part of python-telegram-bot's objects, so these
stand-ins record what the bot would have sent instead of calling Telegram:

    user = FakeUser()
    ctx = FakeContext(scheduler=RecordingScheduler())
    await press(user, "mode1_channel_-1001", ctx)         # a button press
    await send_text(user, "New caption", ctx)              # a typed message
    ctx.sent / query.log / message.sent                    # what came back

Two Telegram rules are enforced so tests catch real failures:
- a callback query may be answered only once (a second answer raises BadRequest);
- text sent with parse_mode="Markdown" must parse as Telegram's legacy Markdown, and
  text sent with parse_mode="HTML" must use only the tags Telegram accepts, properly escaped
  (an unclosed *, _, ` or [ raises BadRequest "Can't parse entities").
"""

import asyncio
import itertools

from telegram.error import BadRequest

_ids = itertools.count(1000)


# --- legacy Markdown checker ---------------------------------------------------

def check_legacy_markdown(text: str) -> None:
    """Raise BadRequest the way Telegram does for unparseable legacy Markdown."""
    if text is None:
        return
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ch == '\\' and i + 1 < n and text[i + 1] in '*_`[':
            i += 2
            continue
        if ch == '`' and text.startswith('```', i):
            end = text.find('```', i + 3)
            if end < 0:
                raise BadRequest(f"Can't parse entities: can't find end of pre entity at byte offset {i}")
            i = end + 3
            continue
        if ch in '*_`':
            end = text.find(ch, i + 1)
            if end < 0:
                raise BadRequest(f"Can't parse entities: can't find end of the entity starting at byte offset {i}")
            i = end + 1
            continue
        if ch == '[':
            close = text.find(']', i + 1)
            if close < 0:
                raise BadRequest(f"Can't parse entities: can't find end of the entity starting at byte offset {i}")
            if close + 1 < n and text[close + 1] == '(':
                paren = text.find(')', close + 2)
                if paren < 0:
                    raise BadRequest(f"Can't parse entities: can't find end of the url at byte offset {i}")
                i = paren + 1
            else:
                i = close + 1
            continue
        i += 1


def _check(text, kwargs):
    if kwargs.get('parse_mode') in ('Markdown', 'markdown'):
        check_legacy_markdown(text)
    elif kwargs.get('parse_mode') in ('HTML', 'html'):
        # Telegram rejects HTML with unknown tags or unbalanced/unescaped markup
        from editing_html_check import check_telegram_html
        check_telegram_html(text)


# --- users, messages, queries ----------------------------------------------------

class FakeUser:
    def __init__(self, user_id=42, first_name="Tester", username="tester"):
        self.id = user_id
        self.first_name = first_name
        self.username = username
        self.is_bot = False


class FakeChat:
    def __init__(self, chat_id, chat_type="private", title=None, username=None):
        self.id = chat_id
        self.type = chat_type
        self.title = title
        self.username = username


class FakeMessage:
    """A message the user sent, or one the bot sent (reply targets)."""

    def __init__(self, user=None, text=None, entities=None, caption=None, caption_entities=None,
                 photo=None, video=None, document=None, audio=None, animation=None,
                 media_group_id=None, chat=None):
        self.message_id = next(_ids)
        self.from_user = user
        self.chat = chat or FakeChat(user.id if user else 0)
        self.chat_id = self.chat.id
        self.text = text
        self.entities = entities or []
        self.caption = caption
        self.caption_entities = caption_entities or []
        self.photo = photo or []
        self.video = video
        self.document = document
        self.audio = audio
        self.animation = animation
        self.media_group_id = media_group_id
        self.forward_origin = None
        self.forward_from_chat = None
        self.sent = []          # replies the bot made to this message
        self.edits = []         # edits the bot made to this message
        self.deleted = False

    async def reply_text(self, text, **kwargs):
        _check(text, kwargs)
        self.sent.append(('text', text, kwargs))
        return FakeMessage(chat=self.chat, text=text)

    async def reply_photo(self, photo=None, caption=None, **kwargs):
        _check(caption, kwargs)
        self.sent.append(('photo', caption, kwargs))
        return FakeMessage(chat=self.chat, caption=caption)

    async def reply_video(self, video=None, caption=None, **kwargs):
        _check(caption, kwargs)
        self.sent.append(('video', caption, kwargs))
        return FakeMessage(chat=self.chat, caption=caption)

    async def reply_document(self, document=None, caption=None, **kwargs):
        _check(caption, kwargs)
        self.sent.append(('document', caption, kwargs))
        return FakeMessage(chat=self.chat, caption=caption)

    async def reply_media_group(self, media=None, **kwargs):
        self.sent.append(('media_group', media, kwargs))
        return [FakeMessage(chat=self.chat)]

    async def edit_text(self, text, **kwargs):
        _check(text, kwargs)
        self.edits.append(('text', text, kwargs))
        return self

    async def edit_reply_markup(self, reply_markup=None, **kwargs):
        self.edits.append(('markup', reply_markup, kwargs))
        return self

    async def delete(self):
        self.deleted = True
        return True

    def texts(self):
        return [t for kind, t, _ in self.sent if kind == 'text']


class FakeCallbackQuery:
    """An inline-button press. Telegram accepts only one answer per query."""

    def __init__(self, data, user, message=None):
        self.id = str(next(_ids))
        self.data = data
        self.from_user = user
        self.message = message or FakeMessage(chat=FakeChat(user.id))
        self.log = []           # ('answer'|'edit'|'markup', payload, kwargs)
        self.answers = 0

    async def answer(self, text=None, show_alert=False, **kwargs):
        self.answers += 1
        if self.answers > 1:
            raise BadRequest("Query is too old and response timeout expired or query id is invalid")
        self.log.append(('answer', text, {'show_alert': show_alert, **kwargs}))
        return True

    async def edit_message_text(self, text, **kwargs):
        _check(text, kwargs)
        self.log.append(('edit', text, kwargs))
        return self.message

    async def edit_message_reply_markup(self, reply_markup=None, **kwargs):
        self.log.append(('markup', reply_markup, kwargs))
        return self.message

    async def edit_message_caption(self, caption=None, **kwargs):
        _check(caption, kwargs)
        self.log.append(('edit_caption', caption, kwargs))
        return self.message

    async def delete_message(self):
        self.log.append(('delete', None, {}))
        return True

    def last_text(self):
        for kind, payload, _ in reversed(self.log):
            if kind == 'edit':
                return payload
        sent = self.message.texts()
        return sent[-1] if sent else None

    def alert(self):
        for kind, payload, _ in self.log:
            if kind == 'answer':
                return payload
        return None


class FakeUpdate:
    def __init__(self, user, message=None, callback_query=None):
        self.update_id = next(_ids)
        self.effective_user = user
        self.message = message
        self.callback_query = callback_query
        self.effective_message = message or (callback_query.message if callback_query else None)
        self.effective_chat = self.effective_message.chat if self.effective_message else None


# --- bot, scheduler, context -------------------------------------------------------

class FakeBot:
    """Records every API call. send_* return a FakeMessage."""

    def __init__(self):
        self.calls = []
        self.fail_with = {}     # method name -> exception to raise once

    def _record(self, method, kwargs):
        exc = self.fail_with.pop(method, None)
        if exc is not None:
            raise exc
        if 'text' in kwargs:
            _check(kwargs['text'], kwargs)
        if 'caption' in kwargs:
            _check(kwargs['caption'], kwargs)
        self.calls.append((method, kwargs))
        return FakeMessage(chat=FakeChat(kwargs.get('chat_id', 0)), text=kwargs.get('text'))

    def __getattr__(self, name):
        if name.startswith(('send_', 'edit_', 'delete_', 'copy_', 'forward_', 'answer_', 'pin_')):
            async def call(*args, **kwargs):
                if args:
                    kwargs.setdefault('chat_id', args[0])
                return self._record(name, kwargs)
            return call
        if name in ('get_chat_member', 'get_chat', 'get_file', 'get_me'):
            async def missing(*args, **kwargs):
                raise NotImplementedError(f"FakeBot.{name} needs a test-specific stub")
            return missing
        raise AttributeError(name)

    def sent(self, method='send_message'):
        return [kw for m, kw in self.calls if m == method]


class RecordingScheduler:
    """Stands in for PostScheduler: records job changes, keeps a job table."""

    def __init__(self):
        self.calls = []
        self.jobs = {}          # post_id -> datetime

    def _schedule_single_post(self, post_id, scheduled_time):
        self.calls.append(('schedule', post_id, scheduled_time))
        self.jobs[post_id] = scheduled_time

    async def schedule_single_post(self, post_id, scheduled_time):
        self._schedule_single_post(post_id, scheduled_time)

    async def schedule_posts(self, post_ids, scheduled_times):
        from bot.database import Database, serialize_dt
        conn = Database.get_connection()
        for pid, when in zip(post_ids, scheduled_times):
            self._schedule_single_post(pid, when)
            conn.execute('UPDATE posts SET scheduled_time = ? WHERE id = ?', (serialize_dt(when), pid))
        conn.commit()
        conn.close()

    def cancel_post_job_sync(self, post_id):
        self.calls.append(('cancel', post_id))
        self.jobs.pop(post_id, None)

    async def cancel_post_job(self, post_id):
        self.cancel_post_job_sync(post_id)

    def cancel_user_posts(self, user_id, clear_queue=True):
        self.calls.append(('cancel_user_posts', user_id, clear_queue))

    def __getattr__(self, name):
        # Methods the handlers call that a test did not anticipate are recorded, not fatal
        def record(*args, **kwargs):
            self.calls.append((name, args, kwargs))
        return record


class FakeApplication:
    def __init__(self, bot, scheduler):
        self.bot = bot
        self.bot_data = {'scheduler': scheduler} if scheduler is not None else {}


class FakeContext:
    def __init__(self, scheduler=None, bot=None):
        self.bot = bot or FakeBot()
        self.application = FakeApplication(self.bot, scheduler)
        self.bot_data = self.application.bot_data
        self.user_data = {}
        self.chat_data = {}
        self.args = []
        self.job_queue = None
        self.error = None

    @property
    def scheduler(self):
        return self.bot_data.get('scheduler')


# --- drivers -------------------------------------------------------------------

async def press(user, data, context=None, message=None):
    """Press an inline button; returns the FakeCallbackQuery."""
    from bot.handlers import callback_query_handler
    query = FakeCallbackQuery(data, user, message=message)
    await callback_query_handler(FakeUpdate(user, callback_query=query), context or FakeContext())
    return query


async def send_text(user, text, context=None, entities=None):
    """Send a plain text message through the real text/media entry point; returns the FakeMessage."""
    from bot.handlers import media_handler
    message = FakeMessage(user=user, text=text, entities=entities)
    await media_handler(FakeUpdate(user, message=message), context or FakeContext())
    return message


async def run_command(handler, user, context=None, args=None, text=None):
    """Run a command handler such as cancel_handler; returns the FakeMessage."""
    message = FakeMessage(user=user, text=text)
    ctx = context or FakeContext()
    ctx.args = args or []
    await handler(FakeUpdate(user, message=message), ctx)
    return message


def run(coro):
    return asyncio.run(coro)
