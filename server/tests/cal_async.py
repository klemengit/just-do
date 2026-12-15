"""Run `async def` tests without a pytest plugin."""
import asyncio
import functools


def sync(fn):
    @functools.wraps(fn)
    def wrapper(*a, **kw):
        return asyncio.run(fn(*a, **kw))
    return wrapper
