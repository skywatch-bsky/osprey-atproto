"""Failure-safe primitives for deterministic async property traces."""

import asyncio
from collections.abc import Awaitable, Callable, Iterable  # noqa: TC003  # annotation runtime-resolved (get_type_hints)
from contextlib import suppress
from typing import TypeVar

_T = TypeVar('_T')

WATCHDOG_SECONDS = 0.25


async def bounded[T](awaitable: Awaitable[_T], *, timeout: float = WATCHDOG_SECONDS) -> _T:
    """Await a modeled event with a watchdog that only detects nontermination."""
    return await asyncio.wait_for(awaitable, timeout=timeout)


async def release_and_drain(
    tasks: Iterable[asyncio.Task[object]],
    *,
    release: Iterable[Callable[[], None]] = (),
    timeout: float = WATCHDOG_SECONDS,
) -> None:
    """Release fake gates, then cancel and consume every owned task."""
    for release_gate in release:
        release_gate()
    pending = tuple(task for task in tasks if not task.done())
    for task in pending:
        task.cancel()
    if pending:
        done, still_pending = await asyncio.wait(pending, timeout=timeout)
        for task in done:
            if not task.cancelled():
                with suppress(BaseException):
                    task.exception()
        assert not still_pending, f'async cleanup did not terminate tasks: {still_pending!r}'
    for task in tasks:
        if task.done() and not task.cancelled():
            with suppress(BaseException):
                task.exception()


async def assert_no_live_tasks(baseline: set[asyncio.Task[object]]) -> None:
    """Fail when a trace leaves a task it created alive."""
    current = asyncio.current_task()
    leaked = [
        task
        for task in asyncio.all_tasks()
        if task is not current and task not in baseline and not task.done()
    ]
    assert not leaked, f'async trace leaked tasks: {leaked!r}'
