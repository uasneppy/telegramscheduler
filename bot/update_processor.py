"""
Update processor: different users' updates run concurrently, one user's run in order
"""

import asyncio
from typing import Awaitable, Dict, List, Optional

from telegram.ext import BaseUpdateProcessor


def _user_key(update: object) -> Optional[int]:
    """The id whose updates must not overlap: the user, else the chat."""
    user = getattr(update, 'effective_user', None)
    if user is not None:
        return user.id
    chat = getattr(update, 'effective_chat', None)
    return chat.id if chat is not None else None


class PerUserUpdateProcessor(BaseUpdateProcessor):
    """Processes updates concurrently across users and strictly in arrival order per user.

    The Application's default handles one update at a time, so one user's
    5-minute file download held up every other user's buttons. Here each user
    gets an asyncio.Lock that their updates take in arrival order (asyncio.Lock
    wakes waiters first come, first served, and the Application starts one task
    per update in the order they arrive). The lock is taken before a concurrency
    slot, so a user's queued updates never hold slots other users need. A lock is
    dropped once no update of its user is running or waiting.

    Handler groups (e.g. the group -1 auth gate) still run in order within each
    update. SQLite access stays synchronous: it blocks the event loop for the
    duration of each query, as before.
    """

    __slots__ = ('_locks',)

    def __init__(self, max_concurrent_updates: int = 32):
        super().__init__(max_concurrent_updates)
        # user id -> [lock, number of this user's updates running or waiting]
        self._locks: Dict[int, List] = {}

    async def process_update(self, update: object, coroutine: Awaitable) -> None:
        key = _user_key(update)
        if key is None:
            await super().process_update(update, coroutine)
            return

        entry = self._locks.get(key)
        if entry is None:
            entry = self._locks[key] = [asyncio.Lock(), 0]
        entry[1] += 1
        try:
            async with entry[0]:
                await super().process_update(update, coroutine)
        except asyncio.CancelledError:
            # Cancelled while waiting its turn (e.g. at shutdown): close the handler
            # coroutine so it isn't reported as never awaited
            if asyncio.iscoroutine(coroutine):
                coroutine.close()
            raise
        finally:
            entry[1] -= 1
            if entry[1] == 0:
                del self._locks[key]

    async def do_process_update(self, update: object, coroutine: Awaitable) -> None:
        await coroutine

    async def initialize(self) -> None:
        pass

    async def shutdown(self) -> None:
        pass
