"""An asyncio lock that lets clients go ahead of polling, without starving it."""

import asyncio
import contextlib
import heapq
import itertools

CLIENT = 0
POLL = 1
# How long a waiter of a lower priority lets later, more urgent ones go first.
YIELD_SECONDS = 0.5


class PriorityLock:
    def __init__(self):
        self._locked = False
        self._waiters = []
        self._order = itertools.count()

    def locked(self):
        return self._locked

    @contextlib.asynccontextmanager
    async def __call__(self, priority=CLIENT):
        await self.acquire(priority)
        try:
            yield
        finally:
            self.release()

    async def acquire(self, priority=CLIENT):
        if not self._locked:
            self._locked = True
            return
        loop = asyncio.get_running_loop()
        future = loop.create_future()
        rank = loop.time() + priority * YIELD_SECONDS
        heapq.heappush(self._waiters, (rank, next(self._order), future))
        try:
            await future
        except asyncio.CancelledError:
            # The lock may have been handed over just before the cancellation.
            if future.done() and not future.cancelled():
                self.release()
            raise

    def release(self):
        while self._waiters:
            future = heapq.heappop(self._waiters)[2]
            if not future.done():
                future.set_result(None)
                return
        self._locked = False
