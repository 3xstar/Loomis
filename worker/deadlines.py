"""Nested active-time budgets for a step and its individual requests."""
import asyncio
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar


_timers = ContextVar("active_timers", default=())


def request_seconds(default):
    timers = _timers.get()
    return timers[-1][1] if timers else default


@asynccontextmanager
async def active_timeout(seconds):
    async with asyncio.timeout(seconds) as timer:
        token = _timers.set((*_timers.get(), (timer, seconds)))
        try:
            yield timer
            if timer.expired():
                raise TimeoutError
        finally:
            _timers.reset(token)


@contextmanager
def human_wait():
    clock = asyncio.get_running_loop()
    start = clock.time()
    suspended = []
    for timer, _ in _timers.get():
        if not timer.expired() and timer.when() is not None and timer.when() > start:
            suspended.append((timer, timer.when() - start))
            timer.reschedule(None)
    try:
        yield
    finally:
        for timer, remaining in suspended:
            # An approval may outlive the call that requested it on a worker.
            try:
                timer.reschedule(clock.time() + remaining)
            except RuntimeError:
                pass
