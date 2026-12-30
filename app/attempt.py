"""
Doing something whose failing is not to stop the rest.
"""

import logging
from collections.abc import Awaitable, Callable, Sequence

logger = logging.getLogger(__name__)


async def attempt[T](
    work: Callable[[], Awaitable[T]],
    *,
    failure: str,
    about: Sequence[object] = (),
    level: int = logging.WARNING,
) -> T | Exception:
    """
    Do something whose failing is not to stop the rest.

    Args:
        work (Callable[[], Awaitable[T]]): Does it.
        failure (str): What the log is told when it fails.
        about (Sequence[object]): What fills the `%s` of `failure`.
        level (int): The logging level that is worth.

    Returns:
        T | Exception: What it gives, or what it failed with.
    """
    try:
        return await work()
    except Exception as error:
        logger.log(level, failure, *about, exc_info=True)
        return error
