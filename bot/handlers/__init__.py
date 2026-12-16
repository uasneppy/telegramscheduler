"""Telegram bot handlers, split into thematic modules.

Each module imports what it uses. The handler modules call one another in
cycles (the dispatcher calls every module, and they call back into menus and
pickers), so imports from sibling handler modules sit at the bottom of each
module, after its own definitions; the order the modules are imported in
below then never matters. Shared helpers and constants live in .common.

To monkeypatch a function for a test, patch it on the module that calls it:
every module holds its own reference.

The package re-exports every module's names, so `from bot.handlers import X`
keeps working for main.py and the tests.
"""

import sys

from . import common
from . import dispatch
from . import recurring
from . import batches
from . import channels
from . import editing
from . import scheduling
from . import uploads
from . import menu
from . import misc
from . import content
from . import chanopts
from . import channel_schedule
from . import evergreen

_modules = [common, dispatch, recurring, batches, channels, editing, scheduling, uploads, menu, misc, content, chanopts,
            channel_schedule, evergreen]

# Re-export everything at package level (from bot.handlers import X). Only the
# package gets these names; the submodules import what they need themselves.
_pkg = sys.modules[__name__]
for _m in _modules:
    for _k, _v in vars(_m).items():
        if not _k.startswith('__') and not hasattr(_pkg, _k):
            setattr(_pkg, _k, _v)
