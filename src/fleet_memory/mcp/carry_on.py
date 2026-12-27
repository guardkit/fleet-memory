"""A write the door has started runs to its end, even if the caller stops waiting.

A caller that gives up waiting may tell the door the call is cancelled (newer MCP
client libraries do). Stopping the write there would lose a record its caller has
been told may still be stored. So each write tool runs its storing step through
``carry_on``: a cancel abandons the reply to that caller, never the storing. Checks
and refusals before the storing step are untouched, and searches are not run this
way: an abandoned search is still stopped.

What ends on its own is logged by the kind of record and, for a failure, the kind
of failure only; never the record's text. On shutdown the door waits a short time
for these writes and logs any still unfinished as not stored.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable

logger = logging.getLogger(__name__)

SHUTDOWN_WAIT_SECONDS = 5.0

# Writes in progress and the kind of record each stores.
_running: dict[asyncio.Future, str] = {}


async def carry_on[T](storing: Awaitable[T], kind: str) -> T:
    """Await ``storing``; if this caller is cancelled, let the storing finish anyway."""
    task = asyncio.ensure_future(storing)
    _running[task] = kind
    task.add_done_callback(lambda done: _running.pop(done, None))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        if not task.done():
            logger.warning(
                "memory door: the caller stopped waiting for a %s write; storing it anyway", kind
            )
            task.add_done_callback(lambda done: _log_end(done, kind))
        raise


def _log_end(task: asyncio.Future, kind: str) -> None:
    if task.cancelled():
        logger.warning("memory door: a %s write the caller left was stopped; not stored", kind)
    elif (error := task.exception()) is not None:
        logger.warning(
            "memory door: a %s write the caller left failed (%s); not stored",
            kind,
            type(error).__name__,
        )
    else:
        logger.info("memory door: a %s write the caller left is stored", kind)


async def wait_for_running_writes() -> None:
    """At shutdown: wait up to SHUTDOWN_WAIT_SECONDS, then stop what is left."""
    if not _running:
        return
    _done, unfinished = await asyncio.wait(list(_running), timeout=SHUTDOWN_WAIT_SECONDS)
    for task in unfinished:
        logger.warning(
            "memory door: shutting down before a %s write finished; it is not stored",
            _running.get(task, "memory"),
        )
        task.cancel()
    if unfinished:
        await asyncio.wait(unfinished, timeout=1.0)
