"""Independent projection oracle and event-gated row ownership histories."""

import asyncio
import logging
import re
from collections import Counter, deque
from dataclasses import dataclass, field
from datetime import datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import output_sinks.async_clickhouse_execution_results_sink as ch_mod
import pytest
from hypothesis import event, example, given, settings
from hypothesis import strategies as st
from output_sinks.async_clickhouse_execution_results_sink import AsyncClickhouseExecutionResultsSink

pytestmark = pytest.mark.property


@pytest.fixture(autouse=True)
def isolate_log_sampler(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ch_mod, 'logger', logging.Logger('clickhouse_property_test'))


@dataclass
class Attempt:
    rows: list[dict[str, Any]]
    outcome: str
    task: asyncio.Task[Any]
    release: asyncio.Event = field(default_factory=asyncio.Event)


def accepts_cell(kind: str, value: Any) -> bool:
    """Check supported transport types independently of sink projection."""
    if kind.startswith('Nullable('):
        return value is None or accepts_cell(kind[len('Nullable(') : -1], value)
    if kind == 'String':
        return isinstance(value, str)
    if kind == 'Array(String)':
        return isinstance(value, list) and all(isinstance(item, str) for item in value)
    if kind == 'UInt8':
        return isinstance(value, int) and 0 <= value < 2**8
    if kind == 'Int64':
        return isinstance(value, int) and -(2**63) <= value < 2**63
    if kind == 'Float64':
        return isinstance(value, (int, float))
    if kind == 'DateTime64(3)':
        return isinstance(value, datetime) and datetime(1900, 1, 1) <= value < datetime(2300, 1, 1)
    raise AssertionError(f'unsupported fake transport type: {kind}')


class ScriptedClient:
    def __init__(self, schema: dict[str, str]) -> None:
        self.schema = dict(schema)
        self.outcome = 'ok'
        self.entered = asyncio.Event()
        self.attempts: list[Attempt] = []
        self.delivered: list[dict[str, Any]] = []
        self.closed = False

    async def query(self, sql: str) -> SimpleNamespace:
        assert sql == 'DESCRIBE TABLE default.osprey_execution_results'
        return SimpleNamespace(result_rows=list(self.schema.items()))

    async def command(self, sql: str) -> None:
        columns = re.findall(r'ADD COLUMN IF NOT EXISTS `([^`]+)` ([^,\n]+)', sql)
        assert columns
        for name, kind in columns:
            self.schema.setdefault(name, kind.strip())

    async def insert(self, table: str, data: list[list[Any]], column_names: list[str]) -> None:
        assert not self.closed
        assert table == 'default.osprey_execution_results'
        assert column_names == sorted(self.schema)
        assert all(len(row) == len(column_names) for row in data)
        task = asyncio.current_task()
        assert task is not None
        attempt = Attempt(
            [dict(zip(column_names, row, strict=True)) for row in data], self.outcome, task
        )
        self.attempts.append(attempt)
        self.entered.set()
        if attempt.outcome.startswith('defer') or attempt.outcome == 'cancel':
            await attempt.release.wait()
        for row in attempt.rows:
            for name, cell in row.items():
                if not accepts_cell(self.schema[name], cell):
                    raise TypeError(f'incompatible cell for {name}: expected {self.schema[name]}')
        if attempt.outcome.endswith('fail'):
            raise RuntimeError('scripted definite non-delivery')
        self.delivered.extend(attempt.rows)

    async def close(self) -> None:
        self.closed = True


def make_sink(client: ScriptedClient, batch_size: int) -> AsyncClickhouseExecutionResultsSink:
    config = MagicMock()
    config.get_str.side_effect = lambda key, default=None: default
    config.get_int.side_effect = lambda key, default=None: (
        batch_size if key == 'OSPREY_CLICKHOUSE_BATCH_SIZE' else default
    )
    sink = AsyncClickhouseExecutionResultsSink(config)
    sink._ch_client = client
    return sink


async def callbacks_finished() -> None:
    loop = asyncio.get_running_loop()
    barrier = loop.create_future()
    loop.call_soon(barrier.set_result, None)
    await barrier


def inferred_type(values: list[Any]) -> str:
    representative = next((value for value in values if value is not None), None)
    types = {
        bool: 'Nullable(UInt8)',
        int: 'Nullable(Int64)',
        float: 'Nullable(Float64)',
        datetime: 'Nullable(DateTime64(3))',
        list: 'Array(String)',
    }
    return types.get(type(representative), 'Nullable(String)')


def projected_rows(rows: list[dict[str, Any]], schema: dict[str, str]) -> list[dict[str, Any]]:
    def cell(row: dict[str, Any], name: str, kind: str) -> Any:
        value = row.get(name)
        if value is None:
            return [] if 'Array' in kind else None
        return str(value) if kind == 'Nullable(String)' else value

    return [{name: cell(row, name, kind) for name, kind in schema.items()} for row in rows]


value = st.one_of(
    st.none(),
    st.booleans(),
    st.integers(min_value=-(2**63), max_value=2**63 - 1),
    st.floats(allow_nan=False, allow_infinity=False),
    st.text(max_size=12),
    st.lists(st.text(max_size=5), max_size=3),
    st.datetimes(min_value=datetime(2000, 1, 1), max_value=datetime(2030, 1, 1)),
)
compatible_values = (
    st.booleans(),
    st.integers(min_value=-(2**63), max_value=2**63 - 1),
    st.floats(allow_nan=False, allow_infinity=False),
    st.text(max_size=12),
    st.lists(st.text(max_size=5), max_size=3),
    st.datetimes(min_value=datetime(2000, 1, 1), max_value=datetime(2030, 1, 1)),
)


@st.composite
def feature_rows(draw: st.DrawFn) -> list[dict[str, Any]]:
    fresh_a = compatible_values[draw(st.integers(min_value=0, max_value=len(compatible_values) - 1))]
    fresh_b = compatible_values[draw(st.integers(min_value=0, max_value=len(compatible_values) - 1))]
    return draw(
        st.lists(
            st.fixed_dictionaries(
                {},
                optional={
                    'fresh_a': st.none() | fresh_a,
                    'fresh_b': st.none() | fresh_b,
                    'legacy': value,
                    'labels': st.none() | st.lists(st.text(max_size=5), max_size=3),
                },
            ),
            min_size=1,
            max_size=8,
        )
    )


@given(rows=feature_rows())
@example(rows=[{'fresh_a': None}, {'fresh_a': True, 'labels': None, 'legacy': 12}])
async def test_schema_and_projection_match_independent_oracle(rows: list[dict[str, Any]]) -> None:
    initial = {'event_id': 'String', 'legacy': 'Nullable(String)', 'labels': 'Array(String)'}
    client = ScriptedClient(initial)
    sink = make_sink(client, len(rows) + 1)
    expected_schema = dict(initial)
    for name in set().union(*(row.keys() for row in rows)) - initial.keys():
        expected_schema[name] = inferred_type([row.get(name) for row in rows])
    expected_input = [dict(row, event_id=str(index)) for index, row in enumerate(rows)]
    for row in expected_input:
        await sink.push(SimpleNamespace(extracted_features=row))
    await sink.stop()
    assert client.schema == expected_schema
    assert client.delivered == projected_rows(expected_input, expected_schema)
    assert sink._batch == []
    assert not sink._inflight
    assert client.closed


incompatible_cells = st.one_of(
    st.tuples(st.just('String'), st.none() | st.integers()),
    st.tuples(
        st.just('Array(String)'),
        st.integers() | st.text(max_size=8) | st.lists(st.integers(), min_size=1, max_size=3),
    ),
    st.tuples(
        st.just('Nullable(UInt8)'),
        st.integers(max_value=-1) | st.integers(min_value=256) | st.text(max_size=8),
    ),
    st.tuples(
        st.just('Nullable(Int64)'),
        st.integers(max_value=-(2**63) - 1) | st.integers(min_value=2**63) | st.text(max_size=8),
    ),
    st.tuples(st.just('Nullable(Float64)'), st.text(max_size=8) | st.lists(st.integers(), max_size=3)),
    st.tuples(st.just('Nullable(DateTime64(3))'), st.text(max_size=8) | st.lists(st.text(), max_size=3)),
)


@given(cell=incompatible_cells, deferred=st.booleans(), batch_size=st.integers(min_value=1, max_value=4))
@example(cell=('Array(String)', [1]), deferred=True, batch_size=2)
@example(cell=('Nullable(Int64)', 2**63), deferred=False, batch_size=1)
async def test_incompatible_cells_requeue_without_raising_or_duplicate_ownership(
    cell: tuple[str, Any], deferred: bool, batch_size: int
) -> None:
    kind, invalid = cell
    client = ScriptedClient({'event_id': 'String', 'known': kind})
    client.outcome = 'defer_ok' if deferred else 'ok'
    sink = make_sink(client, batch_size)
    rows = [{'event_id': str(index), 'known': invalid} for index in range(batch_size)]

    async def expire_wait(awaitable: Any, timeout: float) -> None:
        await client.entered.wait()
        awaitable.cancel()
        raise TimeoutError

    try:
        with pytest.MonkeyPatch.context() as patch:
            if deferred:
                patch.setattr(asyncio, 'wait_for', expire_wait)
            for row in rows:
                await sink.push(SimpleNamespace(extracted_features=row))
        assert len(client.attempts) == 1
        attempt = client.attempts[0]
        assert not accepts_cell(kind, attempt.rows[0]['known'])
        if deferred:
            assert sink._batch == []
            assert sink._inflight == {attempt.task}
            assert not attempt.task.done()
            assert client.delivered == []
            attempt.release.set()
        await asyncio.gather(attempt.task, return_exceptions=True)
        await callbacks_finished()
        assert isinstance(attempt.task.exception(), TypeError)
        assert sink._batch == rows
        assert not sink._inflight
        assert client.delivered == []
        event('schema rejection:' + kind)
        event('schema rejection deferred:' + str(deferred))
    finally:
        for attempt in client.attempts:
            attempt.release.set()
        if sink._ticker_task is not None and not sink._ticker_task.done():
            sink._ticker_task.cancel()
            await asyncio.gather(sink._ticker_task, return_exceptions=True)
        await asyncio.gather(*sink._inflight, return_exceptions=True)
        await callbacks_finished()
        await client.close()


operations = st.lists(
    st.sampled_from(['ok', 'fail', 'defer_ok', 'defer_fail', 'cancel', 'callback', 'stop']),
    min_size=1,
    max_size=35,
)


@given(batch_size=st.integers(min_value=1, max_value=4), trace=operations)
@example(batch_size=1, trace=['defer_fail', 'ok', 'callback', 'fail', 'stop', 'stop'])
@example(batch_size=2, trace=['ok', 'cancel', 'stop', 'callback', 'stop'])
@example(batch_size=1, trace=['defer_ok', 'stop', 'callback', 'ok', 'stop'])
async def test_row_ownership_history(batch_size: int, trace: list[str]) -> None:
    client = ScriptedClient({'event_id': 'String'})
    sink = make_sink(client, batch_size)
    buffered: list[str] = []
    pending: deque[tuple[Attempt, list[str]]] = deque()
    accepted: list[str] = []
    delivered: list[str] = []
    real_wait_for = asyncio.wait_for

    async def defer_wait(awaitable: Any, timeout: float) -> None:
        await client.entered.wait()
        awaitable.cancel()
        raise TimeoutError

    async def drain_without_progress(tasks: set[asyncio.Task[Any]], timeout: float) -> tuple[set, set]:
        assert all(not task.done() for task in tasks)
        return set(), tasks

    def check() -> None:
        assert [row['event_id'] for row in sink._batch] == buffered
        actual = [row['event_id'] for row in client.delivered]
        assert actual == delivered
        owned = [eid for _, ids in pending for eid in ids]
        assert Counter(accepted) == Counter(buffered + owned + delivered)
        assert all(count == 1 for count in Counter(actual).values())
        assert len(sink._inflight) == len(pending)

    async def resolve_one() -> None:
        attempt, ids = pending.popleft()
        attempt.release.set()
        await asyncio.gather(attempt.task, return_exceptions=True)
        await callbacks_finished()
        if attempt.outcome.endswith('fail'):
            buffered.extend(ids)
        else:
            delivered.extend(ids)
        event('callback:' + attempt.outcome)

    try:
        for operation in trace:
            event('operation:' + operation)
            if operation == 'callback':
                if pending:
                    await resolve_one()
                check()
                continue
            client.closed = False
            sink._ch_client = client
            if operation == 'stop':
                ids, buffered = buffered, []
                client.outcome = 'ok'
                with pytest.MonkeyPatch.context() as patch:
                    patch.setattr(asyncio, 'wait', drain_without_progress)
                    await sink.stop()
                delivered.extend(ids)
                assert client.closed == (not pending)
                check()
                continue
            eid = str(len(accepted))
            accepted.append(eid)
            buffered.append(eid)
            should_flush = len(buffered) >= batch_size
            client.outcome = operation
            client.entered = asyncio.Event()
            task = asyncio.create_task(sink.push(SimpleNamespace(extracted_features={'event_id': eid})))
            if should_flush:
                ids, buffered = buffered, []
                if operation == 'cancel':
                    await real_wait_for(client.entered.wait(), timeout=2)
                    task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await task
                elif operation.startswith('defer'):
                    with pytest.MonkeyPatch.context() as patch:
                        patch.setattr(asyncio, 'wait_for', defer_wait)
                        await task
                else:
                    await task
                await callbacks_finished()
                if operation in ('cancel', 'defer_ok', 'defer_fail'):
                    pending.append((client.attempts[-1], ids))
                elif operation == 'fail':
                    buffered.extend(ids)
                else:
                    delivered.extend(ids)
            else:
                await task
            check()
        while pending:
            await resolve_one()
            check()
        client.closed = False
        sink._ch_client = client
        client.outcome = 'ok'
        await sink.stop()
        delivered.extend(buffered)
        buffered = []
        check()
        assert Counter(delivered) == Counter(accepted)
        assert client.closed
    finally:
        if sink._ticker_task is not None and not sink._ticker_task.done():
            sink._ticker_task.cancel()
            await asyncio.gather(sink._ticker_task, return_exceptions=True)
        for attempt in client.attempts:
            attempt.release.set()
        await asyncio.gather(*sink._inflight, return_exceptions=True)
        await callbacks_finished()


@given(rows=feature_rows())
async def test_cancel_before_insert_preserves_rows(rows: list[dict[str, Any]]) -> None:
    client = ScriptedClient({'legacy': 'Nullable(String)', 'labels': 'Array(String)'})
    sink = make_sink(client, len(rows))
    entered = asyncio.Event()
    release = asyncio.Event()

    async def blocked_query(sql: str) -> SimpleNamespace:
        entered.set()
        await release.wait()
        return SimpleNamespace(result_rows=list(client.schema.items()))

    client.query = blocked_query
    for row in rows[:-1]:
        await sink.push(SimpleNamespace(extracted_features=row))
    caller = asyncio.create_task(sink.push(SimpleNamespace(extracted_features=rows[-1])))
    try:
        await asyncio.wait_for(entered.wait(), timeout=2)
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller
        assert sink._batch == rows
        assert not sink._inflight
        assert client.attempts == []
        release.set()
        await sink.stop()
        assert len(client.delivered) == len(rows)
        assert sink._batch == []
    finally:
        caller.cancel()
        await asyncio.gather(caller, return_exceptions=True)
        if sink._ticker_task is not None and not sink._ticker_task.done():
            sink._ticker_task.cancel()
            await asyncio.gather(sink._ticker_task, return_exceptions=True)


class FakeClock:
    """Injected monotonic clock for the ticker seams: time moves only when a
    step advances it."""

    def __init__(self, start: float = 0.0) -> None:
        self.now = start
        self._advanced = asyncio.Event()

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds
        self._advanced.set()

    async def wait_for_advance(self) -> None:
        await self._advanced.wait()
        self._advanced.clear()


class TimedScriptedClient(ScriptedClient):
    """ScriptedClient that records the injected-clock time each insert
    attempt STARTED — the deadline oracle reads insert-start times."""

    def __init__(self, schema: dict[str, str], clock: FakeClock) -> None:
        super().__init__(schema)
        self.clock = clock
        self.start_times: list[float] = []

    async def insert(self, table: str, data: list[list[Any]], column_names: list[str]) -> None:
        self.start_times.append(self.clock.now)
        await super().insert(table, data, column_names)


def make_timed_sink(
    client: TimedScriptedClient, batch_size: int, interval: int
) -> AsyncClickhouseExecutionResultsSink:
    config = MagicMock()
    config.get_str.side_effect = lambda key, default=None: default
    config.get_int.side_effect = lambda key, default=None: {
        'OSPREY_CLICKHOUSE_BATCH_SIZE': batch_size,
        'OSPREY_CLICKHOUSE_FLUSH_INTERVAL_SECONDS': interval,
    }.get(key, default)
    sink = AsyncClickhouseExecutionResultsSink(config)
    sink._ch_client = client
    return sink


ticker_ops = st.lists(
    st.sampled_from(
        [
            'push',
            'tick',
            'outcome:ok',
            'outcome:fail',
            'outcome:defer_ok',
            'outcome:defer_fail',
            'release',
        ]
    ),
    min_size=1,
    max_size=24,
)


async def settle_ticker(client: TimedScriptedClient, expected_attempts: int, floor: int) -> None:
    """Deterministic quiescence: pure ``sleep(0)`` yields — no real time —
    until the expected insert attempts have entered, or the bounded budget is
    spent (then fail loudly: a healthy ticker always reaches its deadline)."""
    for _ in range(250):
        if len(client.attempts) >= expected_attempts:
            return
        await asyncio.sleep(0)
    if len(client.attempts) < max(floor, expected_attempts):
        raise AssertionError(
            f'ticker did not produce attempt {expected_attempts}; saw {len(client.attempts)}'
        )


@settings(deadline=None)
@given(
    batch_size=st.integers(min_value=1, max_value=3),
    interval=st.integers(min_value=2, max_value=5),
    trace=ticker_ops,
)
@example(batch_size=1, interval=2, trace=['push', 'tick', 'tick'])
@example(batch_size=2, interval=3, trace=['outcome:defer_ok', 'push', 'tick', 'push', 'tick', 'release'])
@example(batch_size=1, interval=2, trace=['outcome:fail', 'push', 'tick', 'tick'])
async def test_interval_flush_exactly_once_within_append_deadline(
    batch_size: int, interval: int, trace: list[str]
) -> None:
    """Every row is delivered exactly once across deadline-flush / size-flush
    / re-queue interleavings, and every row reaches an insert start within one
    interval of its APPEND time — including rows buffered while a deferred
    flush is still in flight (deadline anchored to append, never to flush
    completion)."""
    clock = FakeClock()
    client = TimedScriptedClient({'event_id': 'String'}, clock)
    sink = make_timed_sink(client, batch_size, interval)
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(ch_mod, '_now', clock)

    async def fake_tick_wait(wake: asyncio.Event, timeout: float) -> None:
        advance_waiter = asyncio.ensure_future(clock.wait_for_advance())
        wake_waiter = asyncio.ensure_future(wake.wait())
        try:
            await asyncio.wait(
                {advance_waiter, wake_waiter}, timeout=None, return_when=asyncio.FIRST_COMPLETED
            )
        finally:
            advance_waiter.cancel()
            wake_waiter.cancel()

    monkeypatch.setattr(ch_mod, '_tick_wait', fake_tick_wait)

    async def defer_wait(awaitable: Any, timeout: float) -> None:
        await client.entered.wait()
        awaitable.cancel()
        raise TimeoutError

    accepted: dict[str, float] = {}
    first_attempt_start: dict[str, float] = {}
    delivered: list[str] = []
    buffered: list[str] = []
    buffered_since: dict[str, float] = {}
    pending: deque[tuple[Attempt, list[str]]] = deque()

    def check() -> None:
        assert [row['event_id'] for row in sink._batch] == buffered
        actual = [row['event_id'] for row in client.delivered]
        assert actual == delivered
        owned = [eid for _, ids in pending for eid in ids]
        assert Counter(accepted.keys()) == Counter(buffered + owned + delivered)
        for eid, start in first_attempt_start.items():
            assert start <= accepted[eid] + interval, (
                f'{eid} reached its first insert start at {start}, later than its append '
                f'{accepted[eid]} + interval {interval}'
            )
        for eid in buffered:
            assert clock.now - buffered_since[eid] <= interval, (
                f'{eid} has been buffered longer than the interval'
            )

    async def absorb_attempt(attempt: Attempt, ids: list[str]) -> None:
        if attempt.outcome.startswith('defer'):
            pending.append((attempt, ids))
        elif attempt.outcome.endswith('fail'):
            await callbacks_finished()
            buffered.extend(ids)
            for eid in ids:
                buffered_since[eid] = clock.now
        else:
            delivered.extend(ids)
        for eid in ids:
            first_attempt_start.setdefault(eid, client.start_times[-1])

    async def release_pending() -> None:
        while pending:
            attempt, ids = pending.popleft()
            attempt.release.set()
            await asyncio.gather(attempt.task, return_exceptions=True)
            await callbacks_finished()
            if attempt.outcome.endswith('fail'):
                buffered.extend(ids)
                for eid in ids:
                    buffered_since[eid] = clock.now
            else:
                delivered.extend(ids)
            event('released:' + attempt.outcome)

    try:
        for operation in trace:
            event('operation:' + operation)
            if operation.startswith('outcome:'):
                client.outcome = operation.split(':', 1)[1]
                check()
                continue
            if operation == 'release':
                await release_pending()
                check()
                continue
            if operation == 'tick':
                ids = list(buffered)
                attempts_before = len(client.attempts)
                client.entered = asyncio.Event()
                clock.advance(interval)
                if ids and client.outcome.startswith('defer'):
                    with pytest.MonkeyPatch.context() as patch:
                        patch.setattr(asyncio, 'wait_for', defer_wait)
                        await settle_ticker(client, attempts_before + 1, attempts_before)
                else:
                    await settle_ticker(client, attempts_before + (1 if ids else 0), attempts_before)
                    if ids:
                        await callbacks_finished()
                buffered = []
                if ids:
                    await absorb_attempt(client.attempts[-1], ids)
                check()
                continue
            eid = str(len(accepted))
            accepted[eid] = clock.now
            buffered.append(eid)
            buffered_since[eid] = clock.now
            should_flush = len(buffered) >= batch_size
            client.entered = asyncio.Event()
            attempts_before = len(client.attempts)
            ids = list(buffered)
            task = asyncio.create_task(sink.push(SimpleNamespace(extracted_features={'event_id': eid})))
            if should_flush and client.outcome.startswith('defer'):
                with pytest.MonkeyPatch.context() as patch:
                    patch.setattr(asyncio, 'wait_for', defer_wait)
                    await settle_ticker(client, attempts_before + 1, attempts_before)
            else:
                await task
                if should_flush:
                    await callbacks_finished()
            if should_flush:
                buffered = []
                await absorb_attempt(client.attempts[-1], ids)
            check()
        await release_pending()
        check()
        client.closed = False
        client.outcome = 'ok'
        await sink.stop()
        delivered.extend(buffered)
        buffered = []
        check()
        assert Counter(delivered) == Counter(accepted.keys())
        assert sink._ticker_task is None
        assert client.closed
    finally:
        monkeypatch.undo()
        if sink._ticker_task is not None and not sink._ticker_task.done():
            sink._ticker_task.cancel()
            await asyncio.gather(sink._ticker_task, return_exceptions=True)
        for attempt in client.attempts:
            attempt.release.set()
        await asyncio.gather(*sink._inflight, return_exceptions=True)
        await callbacks_finished()
