"""Deterministic cache histories and event-controlled external-service requests."""

import asyncio
from collections import Counter
from collections.abc import AsyncIterator, Sequence  # noqa: TC003  # annotation runtime-resolved (get_type_hints)
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from unittest.mock import patch

import pytest
from hypothesis import example, given
from hypothesis import strategies as st
from osprey.async_worker.lib.external_service import AsyncExternalService, ExternalServiceAccessor
from result import Err, Ok, Result

from .async_harness import assert_no_live_tasks, bounded, release_and_drain

pytestmark = pytest.mark.property
KEYS = st.integers(min_value=0, max_value=3)
KEY_LISTS = st.lists(KEYS, max_size=8)


class ServiceFailure(Exception):
    pass


class ControlledService(AsyncExternalService[int, str | None]):
    def __init__(self, *, ttl: timedelta | None = None, once: bool = False) -> None:
        self.ttl = ttl
        self.once = once
        self.release = asyncio.Event()
        self.started: asyncio.Queue[tuple[int, ...]] = asyncio.Queue()
        self.calls: list[tuple[int, ...]] = []
        self.failures: set[int] = set()
        self.batch_failure: Exception | None = None
        self.cardinality_delta = 0

    def cache_ttl(self) -> timedelta | None:
        return self.ttl

    def count_error_once(self) -> bool:
        return self.once

    def value(self, key: int) -> str:
        return f'{key}:read-{sum(key in call for call in self.calls)}'

    async def get_from_service(self, key: int) -> str | None:
        self.calls.append((key,))
        self.started.put_nowait((key,))
        value = self.value(key)
        await self.release.wait()
        if key in self.failures:
            raise ServiceFailure(f'failed key {key}')
        return value

    async def batch_get_from_service(
        self, keys: Sequence[int]
    ) -> Sequence[Result[str | None, Exception]]:
        self.calls.append(tuple(keys))
        self.started.put_nowait(tuple(keys))
        values = [self.value(key) for key in keys]
        await self.release.wait()
        if self.batch_failure is not None:
            raise self.batch_failure
        results: list[Result[str | None, Exception]] = [
            Err(ServiceFailure(f'failed key {key}')) if key in self.failures else Ok(value)
            for key, value in zip(keys, values)
        ]
        if self.cardinality_delta < 0:
            return results[: self.cardinality_delta]
        return results + [Ok('extra')] * self.cardinality_delta


@asynccontextmanager
async def service_trace(
    service: ControlledService,
) -> AsyncIterator[ExternalServiceAccessor[int, str | None]]:
    baseline = asyncio.all_tasks()
    try:
        yield ExternalServiceAccessor(service)
    finally:
        owned = asyncio.all_tasks() - baseline
        await release_and_drain(owned, release=(service.release.set,))
        await assert_no_live_tasks(baseline)


async def entered_get(
    accessor: ExternalServiceAccessor[int, str | None], key: int, entered: asyncio.Event
) -> str | None:
    entered.set()
    return await accessor.get(key)


@given(history=st.lists(st.tuples(st.sampled_from(('get', 'refresh', 'batch')), KEY_LISTS), max_size=16))
@example(history=[('get', [0]), ('refresh', [0]), ('batch', [0, 0, 1]), ('get', [0, 1])])
@example(history=[('batch', []), ('batch', [0, 0]), ('batch', [0, 1, 0])])
async def test_key_histories_match_cache_model(history: list[tuple[str, list[int]]]) -> None:
    service = ControlledService()
    service.release.set()
    model: dict[int, str] = {}
    reads: Counter[int] = Counter()
    expected_calls: list[tuple[int, ...]] = []
    async with service_trace(service) as accessor:
        for operation, keys in history:
            if operation == 'batch':
                missing = tuple(dict.fromkeys(key for key in keys if key not in model))
                if missing:
                    expected_calls.append(missing)
                    for key in missing:
                        reads[key] += 1
                        model[key] = f'{key}:read-{reads[key]}'
                assert await bounded(accessor.batch_get(keys)) == [Ok(model[key]) for key in keys]
            else:
                for key in keys:
                    if operation == 'refresh' or key not in model:
                        expected_calls.append((key,))
                        reads[key] += 1
                        model[key] = f'{key}:read-{reads[key]}'
                    read = accessor.get_without_cache if operation == 'refresh' else accessor.get
                    assert await bounded(read(key)) == model[key]
            assert service.calls == expected_calls


@given(key=KEYS, waiters=st.integers(min_value=1, max_value=5), cancel_owner=st.booleans())
async def test_single_flight_survives_caller_cancellation(
    key: int, waiters: int, cancel_owner: bool
) -> None:
    service = ControlledService()
    async with service_trace(service) as accessor:
        owner = asyncio.create_task(accessor.get(key))
        assert await bounded(service.started.get()) == (key,)
        followers = []
        for _ in range(waiters):
            entered = asyncio.Event()
            followers.append(asyncio.create_task(entered_get(accessor, key, entered)))
            await bounded(entered.wait())
        victim = owner if cancel_owner else followers.pop()
        victim.cancel()
        with pytest.raises(asyncio.CancelledError):
            await bounded(victim)
        service.release.set()
        survivors = followers if cancel_owner else [owner, *followers]
        assert await bounded(asyncio.gather(*survivors)) == [f'{key}:read-1'] * len(survivors)
        assert await bounded(accessor.get(key)) == f'{key}:read-1'
        assert service.calls == [(key,)]


@given(keys=st.lists(KEYS, min_size=1, max_size=8), cancel_batch=st.booleans())
@example(keys=[0, 0, 1, 0], cancel_batch=True)
async def test_batch_duplicates_share_inflight_work_with_single_reads(
    keys: list[int], cancel_batch: bool
) -> None:
    service = ControlledService()
    async with service_trace(service) as accessor:
        batch = asyncio.create_task(accessor.batch_get(keys))
        distinct = tuple(dict.fromkeys(keys))
        assert await bounded(service.started.get()) == distinct
        followers = []
        for key in keys:
            entered = asyncio.Event()
            followers.append(asyncio.create_task(entered_get(accessor, key, entered)))
            await bounded(entered.wait())
        if cancel_batch:
            batch.cancel()
            with pytest.raises(asyncio.CancelledError):
                await bounded(batch)
        service.release.set()
        expected = [f'{key}:read-1' for key in keys]
        assert await bounded(asyncio.gather(*followers)) == expected
        if not cancel_batch:
            assert await bounded(batch) == [Ok(value) for value in expected]
        assert await bounded(accessor.batch_get(keys)) == [Ok(value) for value in expected]
        assert service.calls == [distinct]


@given(keys=st.lists(KEYS, min_size=1, max_size=8))
@example(keys=[0, 1, 0, 2])
async def test_batch_joins_single_reads_and_only_fetches_missing_keys(keys: list[int]) -> None:
    service = ControlledService()
    async with service_trace(service) as accessor:
        key = keys[0]
        owner = asyncio.create_task(accessor.get(key))
        assert await bounded(service.started.get()) == (key,)
        entered = asyncio.Event()

        async def read_batch() -> Sequence[Result[str | None, Exception]]:
            entered.set()
            return await accessor.batch_get(keys)

        batch = asyncio.create_task(read_batch())
        await bounded(entered.wait())
        missing = tuple(dict.fromkeys(item for item in keys if item != key))
        if missing:
            assert await bounded(service.started.get()) == missing
        service.release.set()
        assert await bounded(owner) == f'{key}:read-1'
        assert await bounded(batch) == [Ok(f'{item}:read-1') for item in keys]
        assert service.calls == [(key,), *([missing] if missing else [])]


@given(key=KEYS, once=st.booleans())
async def test_cancelled_refresh_still_replaces_cached_value(key: int, once: bool) -> None:
    service = ControlledService(once=once)
    service.release.set()
    async with service_trace(service) as accessor:
        assert await bounded(accessor.get(key)) == f'{key}:read-1'
        assert await bounded(service.started.get()) == (key,)
        service.release.clear()
        refresh = asyncio.create_task(accessor.get_without_cache(key))
        assert await bounded(service.started.get()) == (key,)
        refresh.cancel()
        with pytest.raises(asyncio.CancelledError):
            await bounded(refresh)
        service.release.set()
        assert await bounded(accessor.get(key)) == f'{key}:read-2'
        assert service.calls == [(key,), (key,)]


@given(key=KEYS, batch_first=st.booleans())
async def test_expiration_during_inflight_read_does_not_mix_replacement_results(
    key: int, batch_first: bool
) -> None:
    class Clock:
        current = datetime(2026, 1, 1)

        @classmethod
        def now(cls) -> datetime:
            return cls.current

    service = ControlledService(ttl=timedelta(seconds=1))
    with patch('osprey.async_worker.lib.external_service.datetime', Clock):
        async with service_trace(service) as accessor:
            first = asyncio.create_task(accessor.batch_get([key]) if batch_first else accessor.get(key))
            assert await bounded(service.started.get()) == (key,)
            Clock.current += timedelta(seconds=2)
            second = asyncio.create_task(accessor.get(key))
            assert await bounded(service.started.get()) == (key,)
            service.release.set()
            expected_first = [Ok(f'{key}:read-1')] if batch_first else f'{key}:read-1'
            assert await bounded(first) == expected_first
            assert await bounded(second) == f'{key}:read-2'
            assert await bounded(accessor.get(key)) == f'{key}:read-2'
            assert service.calls == [(key,), (key,)]


@given(keys=st.lists(KEYS, min_size=1, max_size=8), delta=st.sampled_from((-1, 1, 2)))
@example(keys=[0, 0], delta=-1)
async def test_bad_batch_cardinality_resolves_every_waiter(keys: list[int], delta: int) -> None:
    service = ControlledService()
    service.cardinality_delta = delta
    service.release.set()
    async with service_trace(service) as accessor:
        results = await bounded(accessor.batch_get(keys))
        expected = f'batch service returned {len(set(keys)) + delta} results for {len(set(keys))} keys'
        assert len(results) == len(keys)
        for result in results:
            assert result.is_err()
            assert isinstance(result.unwrap_err(), ValueError)
            assert str(result.unwrap_err()) == expected
        for key in set(keys):
            with pytest.raises(ValueError, match='batch service returned'):
                await bounded(accessor.get(key))
        assert service.calls == [tuple(dict.fromkeys(keys))]


@given(keys=KEY_LISTS, failures=st.sets(KEYS), whole_batch=st.booleans(), once=st.booleans())
@example(keys=[0, 1, 0], failures={0}, whole_batch=False, once=True)
async def test_batch_errors_preserve_positions_and_are_not_suppressed(
    keys: list[int], failures: set[int], whole_batch: bool, once: bool
) -> None:
    service = ControlledService(once=once)
    service.failures = failures
    if whole_batch:
        service.batch_failure = ServiceFailure('whole batch failed')
    service.release.set()
    async with service_trace(service) as accessor:
        for _ in range(2):
            results = await bounded(accessor.batch_get(keys))
            assert len(results) == len(keys)
            for key, result in zip(keys, results):
                if whole_batch or key in failures:
                    assert result.is_err()
                    assert isinstance(result.unwrap_err(), ServiceFailure)
                    message = 'whole batch failed' if whole_batch else f'failed key {key}'
                    assert str(result.unwrap_err()) == message
                else:
                    assert result == Ok(f'{key}:read-1')
        assert service.calls == ([tuple(dict.fromkeys(keys))] if keys else [])
        for key in set(keys):
            if whole_batch or key in failures:
                with pytest.raises(ServiceFailure):
                    await bounded(accessor.get(key))


@given(key=KEYS, once=st.booleans())
async def test_count_error_once_only_suppresses_followers_of_single_read(key: int, once: bool) -> None:
    service = ControlledService(once=once)
    service.failures.add(key)
    async with service_trace(service) as accessor:
        owner = asyncio.create_task(accessor.get(key))
        await bounded(service.started.get())
        entered = asyncio.Event()
        follower = asyncio.create_task(entered_get(accessor, key, entered))
        await bounded(entered.wait())
        service.release.set()
        with pytest.raises(ServiceFailure):
            await bounded(owner)
        if once:
            assert await bounded(follower) is None
            assert await bounded(accessor.get(key)) is None
        else:
            with pytest.raises(ServiceFailure):
                await bounded(follower)
            with pytest.raises(ServiceFailure):
                await bounded(accessor.get(key))
        assert service.calls == [(key,)]


@given(
    ttl_seconds=st.sampled_from((None, -1, 0, 1, 3)),
    history=st.lists(
        st.tuples(st.integers(min_value=0, max_value=4), KEYS, st.booleans()), min_size=1, max_size=20
    ),
)
@example(ttl_seconds=1, history=[(0, 0, False), (1, 0, True), (1, 0, False)])
@example(ttl_seconds=0, history=[(0, 0, False), (0, 0, True), (1, 0, False)])
async def test_ttl_histories_use_creation_time_and_strict_expiration(
    ttl_seconds: int | None, history: list[tuple[int, int, bool]]
) -> None:
    class Clock:
        current = datetime(2026, 1, 1)

        @classmethod
        def now(cls) -> datetime:
            return cls.current

    service = ControlledService(ttl=None if ttl_seconds is None else timedelta(seconds=ttl_seconds))
    service.release.set()
    model: dict[int, tuple[datetime, str]] = {}
    reads: Counter[int] = Counter()
    with patch('osprey.async_worker.lib.external_service.datetime', Clock):
        async with service_trace(service) as accessor:
            for advance, key, batch in history:
                Clock.current += timedelta(seconds=advance)
                previous = model.get(key)
                if previous is None or (
                    ttl_seconds is not None
                    and (Clock.current - previous[0]).total_seconds() > ttl_seconds
                ):
                    reads[key] += 1
                    model[key] = (Clock.current, f'{key}:read-{reads[key]}')
                expected = model[key][1]
                if batch:
                    assert await bounded(accessor.batch_get([key, key])) == [Ok(expected), Ok(expected)]
                else:
                    assert await bounded(accessor.get(key)) == expected
                assert len(service.calls) == sum(reads.values())
