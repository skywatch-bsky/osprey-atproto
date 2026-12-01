"""Negative control for the ``run_responsive`` harness (AC.4).

A harness that cannot fail proves nothing: this test deliberately blocks the
event loop thread and asserts ``run_responsive`` detects the starvation. If
the heartbeat assertions in ``run_responsive`` regress, THIS test fails —
that is the tripwire.
"""

import asyncio
import time

import pytest


async def test_healthy_operation_passes(responsive_runner):
    async def _well_behaved():
        await asyncio.sleep(0.02)
        return 42

    assert await responsive_runner(_well_behaved(), timeout=1.0) == 42


async def test_blocking_loop_thread_fails_the_harness(responsive_runner):
    """Sync ``time.sleep`` starves the loop: run_responsive must raise."""

    async def _loop_blocker():
        time.sleep(0.3)  # deliberately synchronous — blocks the loop thread
        return 'done'

    with pytest.raises(RuntimeError, match='event loop starvation detected'):
        await responsive_runner(_loop_blocker(), timeout=2.0)


async def test_deadline_still_enforced(responsive_runner):
    async def _hangs():
        await asyncio.sleep(30)

    with pytest.raises(asyncio.TimeoutError):
        await responsive_runner(_hangs(), timeout=0.1)


async def test_healthy_prefix_with_blocking_tail_fails(responsive_runner):
    """Finding B negative control: a healthy prefix must NOT mask a blocking
    tail — the last-heartbeat→completion interval is part of the gap bound."""

    async def _prefix_then_block():
        await asyncio.sleep(0.1)  # healthy prefix: plenty of heartbeats
        time.sleep(0.12)  # blocking tail: starves the final stretch
        return 'done'

    with pytest.raises(RuntimeError, match='event loop starvation detected'):
        await responsive_runner(_prefix_then_block(), timeout=2.0)


async def test_blocking_tail_with_raised_error_still_reports_starvation(responsive_runner):
    """Finding B2 negative control: an exception raised after a blocking tail
    must surface the starvation diagnosis (chained), not a silent pass."""

    async def _block_then_raise():
        await asyncio.sleep(0.1)  # healthy prefix
        time.sleep(0.12)  # blocking tail
        raise ValueError('operation failure')

    with pytest.raises(RuntimeError, match='event loop starvation detected') as exc_info:
        await responsive_runner(_block_then_raise(), timeout=2.0)

    assert isinstance(exc_info.value.__cause__, ValueError)


async def test_exception_without_starvation_reraises_unchanged(responsive_runner):
    """An operation exception on a healthy loop re-raises as-is (no false
    starvation diagnosis)."""

    async def _fails_fast():
        raise ValueError('boom')

    with pytest.raises(ValueError, match='boom'):
        await responsive_runner(_fails_fast(), timeout=1.0)
