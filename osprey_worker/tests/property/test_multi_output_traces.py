"""Delivery schedules and concurrency boundaries for async output fan-out."""

import asyncio
from dataclasses import dataclass
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from hypothesis import example, given
from hypothesis import strategies as st
from osprey.async_worker.sinks.sink.output_sink import AsyncMultiOutputSink

from .async_harness import bounded, release_and_drain


@dataclass(frozen=True)
class Delivery:
    enabled: bool
    retries: int
    outcomes: tuple[str, ...]


def expected_delivery(spec: Delivery) -> tuple[list[str], list[float]]:
    if not spec.enabled:
        return [], []
    outcomes = list(spec.outcomes[: spec.retries + 1])
    if 'ok' in outcomes:
        outcomes = outcomes[: outcomes.index('ok') + 1]
    waits = [0.5 * (i + 1) for i, outcome in enumerate(outcomes[:-1]) if outcome == 'error']
    return outcomes, waits


class ScheduledSink:
    timeout = 10

    def __init__(self, spec: Delivery) -> None:
        self.spec = spec
        self.max_retries = spec.retries
        self.seen: list[str] = []
        self.results: list[object] = []

    def will_do_work(self, result: object) -> bool:
        return self.spec.enabled

    async def push(self, result: object) -> None:
        outcome = self.spec.outcomes[len(self.seen)]
        self.seen.append(outcome)
        self.results.append(result)
        if outcome == 'error':
            raise RuntimeError('scheduled output failure')
        if outcome == 'timeout':
            raise TimeoutError('scheduled timeout')

    async def stop(self) -> None:
        pass


specs = st.builds(
    Delivery,
    enabled=st.booleans(),
    retries=st.integers(0, 3),
    outcomes=st.lists(st.sampled_from(['ok', 'error', 'timeout']), min_size=4, max_size=4).map(tuple),
)


@given(st.lists(specs, max_size=5))
@example([])
def test_fanout_attempts_and_backoff_match_schedule(deliveries: list[Delivery]) -> None:
    async def run() -> None:
        sinks = [ScheduledSink(spec) for spec in deliveries]
        delays: list[float] = []

        async def backoff(delay: float) -> None:
            delays.append(delay)

        result = object()
        multi = AsyncMultiOutputSink(sinks)
        assert multi.will_do_work(result) == any(spec.enabled for spec in deliveries)
        # Replace only this module's reference, leaving the event loop's sleep intact.
        seam = SimpleNamespace(
            gather=asyncio.gather,
            get_running_loop=asyncio.get_running_loop,
            timeout=asyncio.timeout,
            sleep=backoff,
        )
        with patch('osprey.async_worker.sinks.sink.output_sink.asyncio', seam):
            await bounded(multi.push(result))
        expected = [expected_delivery(spec) for spec in deliveries]
        assert [sink.seen for sink in sinks] == [outcomes for outcomes, _ in expected]
        assert sorted(delays) == sorted(delay for _, waits in expected for delay in waits)
        assert all(item is result for sink in sinks for item in sink.results)

    asyncio.run(run())


@pytest.mark.asyncio
async def test_all_selected_outputs_start_before_any_finishes() -> None:
    entered = [asyncio.Event(), asyncio.Event()]
    release = asyncio.Event()
    completed: list[int] = []

    class GatedSink(ScheduledSink):
        def __init__(self, index: int) -> None:
            super().__init__(Delivery(True, 0, ('ok',)))
            self.index = index

        async def push(self, result: object) -> None:
            entered[self.index].set()
            await release.wait()
            completed.append(self.index)

    task = asyncio.create_task(AsyncMultiOutputSink([GatedSink(0), GatedSink(1)]).push(object()))
    try:
        await bounded(asyncio.gather(*(event.wait() for event in entered)))
        assert completed == []
        assert not task.done()
        release.set()
        await bounded(task)
        assert sorted(completed) == [0, 1]
    finally:
        await release_and_drain([task], release=[release.set])


@pytest.mark.asyncio
async def test_cancellation_reaches_every_inflight_output_without_retry() -> None:
    entered = [asyncio.Event(), asyncio.Event()]
    cancelled: list[int] = []
    calls = [0, 0]

    class BlockingSink(ScheduledSink):
        def __init__(self, index: int) -> None:
            super().__init__(Delivery(True, 3, ('ok',)))
            self.index = index

        async def push(self, result: object) -> None:
            calls[self.index] += 1
            entered[self.index].set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.append(self.index)
                raise

    task = asyncio.create_task(AsyncMultiOutputSink([BlockingSink(0), BlockingSink(1)]).push(object()))
    try:
        await bounded(asyncio.gather(*(event.wait() for event in entered)))
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await bounded(task)
        assert sorted(cancelled) == [0, 1]
        assert calls == [1, 1]
    finally:
        await release_and_drain([task])


@pytest.mark.asyncio
async def test_stop_currently_short_circuits_at_first_error() -> None:
    """Characterize sequential stop without prescribing best-effort teardown."""
    trace: list[int] = []

    class StopSink:
        def __init__(self, index: int) -> None:
            self.index = index

        async def stop(self) -> None:
            trace.append(self.index)
            if self.index == 1:
                raise RuntimeError('stop failed')

    with pytest.raises(RuntimeError, match='stop failed'):
        await AsyncMultiOutputSink([StopSink(0), StopSink(1), StopSink(2)]).stop()
    assert trace == [0, 1]
