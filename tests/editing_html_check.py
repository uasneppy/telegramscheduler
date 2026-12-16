"""A checker for Telegram's HTML parse mode, for the tests (not a test module itself).

Telegram rejects a message sent with parse_mode="HTML" when it holds a tag it does
not know, an unclosed or crossed tag, or a bare <, > or & outside a tag or entity.
check_telegram_html raises BadRequest the way Telegram does, so a test catches a
message that would fail.

install(monkeypatch) makes the handler fakes (tests/handler_helpers.py) check every
text and caption they are given with parse_mode="HTML"; they already check legacy
Markdown. Loaded as a pytest plugin (PYTHONPATH=tests pytest -p editing_html_check)
it does that for every test in the run.
"""

import re
from html.parser import HTMLParser

import pytest
from telegram.error import BadRequest

# Telegram's tags (https://core.telegram.org/bots/api#html-style) and the attributes each may carry
ALLOWED_TAGS = {
    'b': set(), 'strong': set(), 'i': set(), 'em': set(), 'u': set(), 'ins': set(),
    's': set(), 'strike': set(), 'del': set(), 'span': {'class'}, 'tg-spoiler': set(),
    'a': {'href'}, 'code': {'class'}, 'pre': set(), 'blockquote': {'expandable'},
    'tg-emoji': {'emoji-id'},
}

_ENTITY = re.compile(r'&(?:lt|gt|amp|quot|#\d+|#x[0-9a-fA-F]+);')


class _Parser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.stack = []

    def error(self, message):  # pragma: no cover - older Python versions only
        raise BadRequest(f"Can't parse entities: {message}")

    def handle_starttag(self, tag, attrs):
        if tag not in ALLOWED_TAGS:
            raise BadRequest(f"Can't parse entities: unsupported start tag \"{tag}\"")
        names = {name for name, _ in attrs}
        if not names <= ALLOWED_TAGS[tag]:
            raise BadRequest(f"Can't parse entities: unsupported attribute in tag \"{tag}\"")
        if tag == 'a' and not dict(attrs).get('href'):
            raise BadRequest("Can't parse entities: a link has no href")
        if tag == 'span' and dict(attrs).get('class') != 'tg-spoiler':
            raise BadRequest("Can't parse entities: span without class tg-spoiler")
        self.stack.append(tag)

    def handle_startendtag(self, tag, attrs):
        raise BadRequest(f"Can't parse entities: unsupported self-closing tag \"{tag}\"")

    def handle_endtag(self, tag):
        if not self.stack or self.stack[-1] != tag:
            raise BadRequest(f"Can't parse entities: can't find start tag for end tag \"{tag}\"")
        self.stack.pop()

    def handle_comment(self, data):
        raise BadRequest("Can't parse entities: comments are not supported")

    def handle_decl(self, decl):
        raise BadRequest("Can't parse entities: declarations are not supported")

    def handle_pi(self, data):
        raise BadRequest("Can't parse entities: processing instructions are not supported")

    def unknown_decl(self, data):
        raise BadRequest("Can't parse entities: unsupported declaration")


def check_telegram_html(text):
    """Raise BadRequest if Telegram would refuse text as parse_mode="HTML"."""
    if text is None:
        return
    # Every < and > must open, close or end a tag; every & must start one of Telegram's entities
    outside = re.sub(r'</?[a-zA-Z][a-zA-Z-]*(?:\s+[a-zA-Z-]+(?:="[^"<>]*")?)*\s*/?>', '', text)
    if '<' in outside or '>' in outside:
        raise BadRequest("Can't parse entities: unescaped < or > in the text")
    if '&' in _ENTITY.sub('', outside):
        raise BadRequest("Can't parse entities: unescaped & in the text")
    parser = _Parser()
    parser.feed(text)
    parser.close()
    if parser.stack:
        raise BadRequest(f"Can't parse entities: can't find end tag corresponding to start tag \"{parser.stack[-1]}\"")


def install(monkeypatch):
    """Make the handler fakes check HTML as well as legacy Markdown."""
    import handler_helpers

    original = handler_helpers._check

    def check(text, kwargs):
        original(text, kwargs)
        if kwargs.get('parse_mode') in ('HTML', 'html'):
            check_telegram_html(text)

    monkeypatch.setattr(handler_helpers, '_check', check)


@pytest.fixture(autouse=True)
def _check_html_everywhere(monkeypatch):
    """Active only when this module is loaded as a plugin (-p editing_html_check)."""
    install(monkeypatch)
