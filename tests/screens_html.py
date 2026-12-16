"""Checks for messages sent with parse_mode='HTML' (used by the tests/test_screens_*.py files).

Telegram rejects a message whose HTML it cannot parse ("Can't parse entities"),
so every text the screens send is run through check_telegram_html: only the
tags Telegram supports, properly nested and closed, and every <, > and & that
is not part of a tag or entity escaped.
"""

import re

from telegram.error import BadRequest

# Tag -> attributes it may carry (Telegram Bot API, "HTML style")
ALLOWED_TAGS = {
    'b': set(), 'strong': set(), 'i': set(), 'em': set(), 'u': set(), 'ins': set(),
    's': set(), 'strike': set(), 'del': set(), 'span': {'class'}, 'tg-spoiler': set(),
    'a': {'href'}, 'code': {'class'}, 'pre': set(), 'blockquote': {'expandable'},
    'tg-emoji': {'emoji-id'},
}
_TAG_RE = re.compile(r'<(/?)([a-z][a-z-]*)((?:\s+[a-z-]+(?:="[^"<>]*")?)*)\s*>')
_ATTR_RE = re.compile(r'([a-z-]+)(?:="([^"<>]*)")?')
_ENTITY_RE = re.compile(r'&(?:lt|gt|amp|quot|#\d+|#x[0-9a-fA-F]+);')


def check_telegram_html(text):
    """Raise BadRequest the way Telegram would for HTML it cannot parse."""
    if text is None:
        return
    stack = []
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ch == '<':
            m = _TAG_RE.match(text, i)
            if not m:
                raise BadRequest(f"Can't parse entities: unexpected '<' at byte offset {i}: {text[i:i + 20]!r}")
            closing, tag, attrs = m.group(1), m.group(2), m.group(3)
            if tag not in ALLOWED_TAGS:
                raise BadRequest(f"Can't parse entities: unsupported start tag \"{tag}\" at byte offset {i}")
            if closing:
                if attrs.strip():
                    raise BadRequest(f"Can't parse entities: attributes in an end tag at byte offset {i}")
                if not stack or stack[-1] != tag:
                    raise BadRequest(f"Can't parse entities: unmatched end tag at byte offset {i}, expected "
                                     f"\"</{stack[-1] if stack else ''}>\", found \"</{tag}>\"")
                stack.pop()
            else:
                for name, _value in _ATTR_RE.findall(attrs):
                    if name not in ALLOWED_TAGS[tag]:
                        raise BadRequest(f"Can't parse entities: unsupported attribute {name} of <{tag}>")
                if tag == 'span' and 'class="tg-spoiler"' not in attrs:
                    raise BadRequest("Can't parse entities: <span> needs class=\"tg-spoiler\"")
                stack.append(tag)
            i = m.end()
            continue
        if ch == '>':
            raise BadRequest(f"Can't parse entities: unexpected '>' at byte offset {i}")
        if ch == '&':
            m = _ENTITY_RE.match(text, i)
            if not m:
                raise BadRequest(f"Can't parse entities: unsupported HTML entity at byte offset {i}")
            i = m.end()
            continue
        i += 1
    if stack:
        raise BadRequest(f"Can't parse entities: can't find end tag corresponding to start tag \"{stack[-1]}\"")


def visible_text(html_text):
    """The text a user sees for an HTML message (tags dropped, entities decoded)."""
    import html
    return html.unescape(re.sub(r'<[^>]+>', '', html_text))


def check_message(text, kwargs):
    """Every bot message of the screens: valid HTML when it has markup, never legacy Markdown."""
    mode = (kwargs or {}).get('parse_mode')
    assert mode not in ('Markdown', 'markdown', 'MarkdownV2'), (mode, text)
    if mode == 'HTML':
        check_telegram_html(text)
    elif text and _TAG_RE.search(text):
        raise AssertionError(f"HTML tags in a message sent without parse_mode='HTML': {text!r}")


def all_messages(query=None, message=None, ctx=None):
    """(text, kwargs) of everything a press / typed message / context sent or edited."""
    out = []
    if query is not None:
        out += [(p, kw) for kind, p, kw in query.log if kind in ('edit', 'edit_caption')]
        out += [(t, kw) for kind, t, kw in query.message.sent if kind == 'text']
    if message is not None:
        out += [(t, kw) for kind, t, kw in message.sent if kind == 'text']
    if ctx is not None:
        out += [(kw.get('text'), kw) for m, kw in ctx.bot.calls if m in ('send_message', 'edit_message_text')]
    return out


def assert_valid_messages(query=None, message=None, ctx=None):
    msgs = all_messages(query, message, ctx)
    for text, kwargs in msgs:
        check_message(text, kwargs)
    return msgs
