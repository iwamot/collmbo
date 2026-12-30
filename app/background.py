"""
Work that goes on in the background.
"""

import asyncio
from collections.abc import AsyncGenerator, Coroutine
from contextlib import asynccontextmanager


@asynccontextmanager
async def in_background(
    work: Coroutine[None, None, None], *, name: str
) -> AsyncGenerator[None]:
    """
    Have work go on while the body runs.

    Args:
        work (Coroutine[None, None, None]): The work, cancelled when the body
            ends.
        name (str): What its task is called.
    """
    task = asyncio.create_task(work, name=name)
    try:
        yield
    finally:
        task.cancel()
        await asyncio.wait([task])
