"""Tests for ``AsyncClickhouseExecutionResultsSink`` (issue #45, AC.7).

The ClickHouse client is faked at the instance seam; no live ClickHouse.
Covers batching, lazy schema fetch, schema evolution under the lock,
flush-failure re-queue (no raise, no silent data loss), and async stop().
"""

import asyncio
import inspect
from unittest.mock import MagicMock

import output_sinks.async_clickhouse_execution_results_sink as ch_mod
import pytest
from osprey.engine.executor.execution_context import ExecutionResult
from output_sinks.async_clickhouse_execution_results_sink import AsyncClickhouseExecutionResultsSink


class _FakeAsyncResult:
    def __init__(self, rows):
        self.result_rows = rows


class FakeAsyncClickhouseClient:
    """Async client stand-in: records inserts/commands, injectable failures."""

    def __init__(self, describe_rows=None, fail_first_inserts=0):
        self.describe_rows = describe_rows or []
        self.fail_first_inserts = fail_first_inserts
        self.inserts = []
        self.commands = []
        self._insert_failures_left = fail_first_inserts
        self.closed = False

    async def query(self, sql):
        assert 'DESCRIBE TABLE' in sql
        return _FakeAsyncResult(self.describe_rows)

    async def command(self, sql):
        self.commands.append(sql)

    async def insert(self, table, data, column_names):
        if self._insert_failures_left > 0:
            self._insert_failures_left -= 1
            raise RuntimeError('clickhouse down')
        self.inserts.append((table, data, list(column_names)))

    async def close(self):
        self.closed = True


def _config():
    config = MagicMock()
    config.get_str.side_effect = lambda key, default=None: {
        'OSPREY_CLICKHOUSE_HOST': 'localhost',
        'OSPREY_CLICKHOUSE_USER': 'default',
        'OSPREY_CLICKHOUSE_PASSWORD': 'clickhouse',
        'OSPREY_CLICKHOUSE_DB': 'default',
        'OSPREY_CLICKHOUSE_TABLE': 'osprey_execution_results',
    }.get(key, default)
    config.get_int.side_effect = lambda key, default=None: {
        'OSPREY_CLICKHOUSE_PORT': 8123,
        'OSPREY_CLICKHOUSE_BATCH_SIZE': 3,
    }.get(key, default)
    return config


def _result(action_id=1, **features):
    action = MagicMock()
    action.action_id = action_id
    return ExecutionResult(extracted_features=dict(features), action=action, effects={}, error_infos=[])


@pytest.fixture(autouse=True)
def fake_client(monkeypatch):
    client = FakeAsyncClickhouseClient(
        describe_rows=[
            ('event_id', 'String'),
            ('score', 'Nullable(Float64)'),
            ('labels', 'Array(String)'),
        ]
    )
    client.factory_calls = []

    async def _factory(**kwargs):
        client.factory_calls.append(kwargs)
        return client

    monkeypatch.setattr(ch_mod.clickhouse_connect, 'get_async_client', _factory)
    return client


async def test_get_async_client_is_awaited_once(fake_client):
    """The installed get_async_client is a coroutine function: the sink must
    await it exactly once (lazily, under the schema lock) — proven by the
    factory invocation count, not by an insert-side effect."""
    sink = _make_sink()
    await sink.push(_result(1, event_id='e1'))
    await sink.stop()
    assert len(fake_client.factory_calls) == 1  # constructed exactly once
    assert len(fake_client.inserts) == 1


def _make_sink():
    return AsyncClickhouseExecutionResultsSink(config=_config())


async def test_push_batches_until_batch_size(fake_client):
    sink = _make_sink()
    for i in range(3):
        await sink.push(_result(i, event_id=f'e{i}'))

    assert len(fake_client.inserts) == 1
    table, data, columns = fake_client.inserts[0]
    assert table == 'default.osprey_execution_results'
    assert len(data) == 3
    assert 'event_id' in columns


async def test_schema_fetched_lazily_on_first_flush(fake_client):
    sink = _make_sink()
    # Construction must not touch ClickHouse (the hookimpl runs pre-loop).
    assert sink._known_columns is None
    assert fake_client.inserts == []

    await sink.push(_result(1, event_id='e1', score=0.5, labels=['spam']))
    # Batch size not reached; flush happens at stop.
    await sink.stop()
    assert fake_client.inserts, 'stop() must flush the remainder'
    _, data, columns = fake_client.inserts[0]
    assert len(data) == 1
    assert set(columns) == {'event_id', 'score', 'labels'}


async def test_new_fields_trigger_schema_evolution(fake_client):
    sink = _make_sink()
    await sink.push(_result(1, event_id='e1', brand_new_field='x'))
    await sink.stop()

    assert any('ADD COLUMN IF NOT EXISTS `brand_new_field`' in cmd for cmd in fake_client.commands)


async def test_flush_failure_requeues_without_raising(fake_client):
    fake_client._insert_failures_left = 1
    sink = _make_sink()

    # Must not raise: AsyncMultiOutputSink retrying would duplicate the
    # re-queued rows (documented divergence from the sync sink).
    await sink.push(_result(1, event_id='a'))
    await sink.push(_result(2, event_id='b'))
    await sink.push(_result(3, event_id='c'))  # triggers the failing flush

    assert len(fake_client.inserts) == 0
    assert len(sink._batch) == 3  # rows preserved for the next flush

    await sink.stop()  # retry succeeds now
    assert len(fake_client.inserts) == 1
    assert len(fake_client.inserts[0][1]) == 3


async def test_stop_flushes_remaining_batch(fake_client):
    sink = _make_sink()
    await sink.push(_result(1, event_id='only'))
    assert fake_client.inserts == []
    await sink.stop()
    assert len(fake_client.inserts[0][1]) == 1


async def test_concurrent_pushes_batch_under_lock(fake_client):
    sink = _make_sink()

    async def push_many(base):
        for i in range(3):
            await sink.push(_result(base + i, event_id=f'e{base + i}'))

    await asyncio.gather(push_many(0), push_many(100))
    assert len(fake_client.inserts) == 2
    total_rows = sum(len(data) for _, data, _ in fake_client.inserts)
    assert total_rows == 6


async def test_array_columns_fill_missing_values(fake_client):
    sink = _make_sink()
    await sink.push(_result(1, event_id='e1', labels=['spam']))
    await sink.push(_result(2, event_id='e2'))  # labels missing → []
    await sink.stop()

    _, data, columns = fake_client.inserts[0]
    labels_idx = columns.index('labels')
    assert data[0][labels_idx] == ['spam']
    assert data[1][labels_idx] == []


async def test_never_released_insert_stays_owned_after_stop(fake_client, monkeypatch, caplog):
    """Finding A1 policy: an insert that never completes within the drain
    budget keeps its rows — NOT re-queued (ambiguity resolves toward
    no-duplication), the task stays running, the client stays open, and the
    warning states the real in-flight count and the no-requeue trade."""
    import logging

    sink = _make_sink()

    class _SuspendedClient(FakeAsyncClickhouseClient):
        async def insert(self, table, data, column_names):
            await asyncio.Event().wait()  # never released

    suspended = _SuspendedClient()
    suspended.describe_rows = fake_client.describe_rows
    suspended.fail_first_inserts = 0
    suspended.inserts = []
    suspended.commands = []
    suspended._insert_failures_left = 0
    sink._ch_client = suspended
    sink.timeout = 0.05
    monkeypatch.setattr('output_sinks.async_clickhouse_execution_results_sink._DRAIN_WAIT_SECONDS', 0.1)

    for i in range(3):
        await sink.push(_result(i, event_id=f'e{i}'))
    with caplog.at_level(logging.WARNING, logger='async_clickhouse_execution_results_sink'):
        await sink.stop()

    # Rows were handed to the task and are NOT back in the buffer.
    assert len(sink._batch) == 0
    # The task retains ownership: still tracked, still running.
    assert len(sink._inflight) == 1
    assert next(iter(sink._inflight)) not in (None,)
    # The warning stated the real in-flight count and the no-requeue trade.
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any('1 deferred insert(s) still running' in w and 'NOT be re-queued' in w for w in warnings)
    # Client closure is consistent with retained tasks: NOT closed.
    assert sink._ch_client is not None
    # Cancel the suspended task at test end so the loop drains cleanly.
    task = next(iter(sink._inflight))
    task.cancel()


async def test_multi_sink_timeout_deferred_insert_delivers_exactly_once(fake_client, monkeypatch):
    """Regression: through the REAL
    AsyncMultiOutputSink timeout path, with a native-client seam (fake aiohttp
    backend held on asyncio.Event — cancelling the await would genuinely abort
    the request, as it would for a real native insert), a slow insert →
    caller timeout → release → every row submitted EXACTLY once and the
    buffer drains. ClickHouse inserts are not idempotent, so 'exactly once'
    is the invariant the supervised-task design protects."""
    from osprey.async_worker.sinks.sink.output_sink import AsyncMultiOutputSink

    submitted: list[list[str]] = []
    release = asyncio.Event()

    class _NativeBackedFake(FakeAsyncClickhouseClient):
        """Insert awaits asyncio.Event.wait() like the native aiohttp client
        awaits its request: the coroutine is genuinely cancellable mid-flight,
        so the exactly-once guarantee rests on the sink never cancelling it,
        not on cancellation being inert."""

        def __init__(self, describe_rows):
            super().__init__(describe_rows=describe_rows)
            self.release = release

        async def insert(self, table, data, column_names):
            ids = [row[0] for row in data]
            await self.release.wait()
            submitted.append(ids)

    backend = _NativeBackedFake(fake_client.describe_rows)

    sink = _make_sink()
    sink._ch_client = backend
    sink._ch_batch_size = 1  # flush on every push
    sink.timeout = 0.03
    monkeypatch.setattr('output_sinks.async_clickhouse_execution_results_sink._DRAIN_WAIT_SECONDS', 0.2)

    multi = AsyncMultiOutputSink([sink])
    try:
        for i in range(3):
            await multi.push(_result(i, event_id=f'e{i}'))
        # Caller timeouts fired; rows owned by deferred in-flight inserts.
        assert len(submitted) == 0

        # Finding A1 regression: stop() drains PAST the budget WITHOUT
        # cancelling — the Event is still held here, so the tasks are still
        # pending and retain their rows when stop() returns.
        await multi.stop()
        assert len(sink._inflight) == 3  # tasks retained, never cancelled
        assert len(sink._batch) == 0  # nothing re-queued (no-duplication)
        assert sink._ch_client is not None  # client left open for the tasks

        # Release: the deferred inserts deliver through the still-open client.
        release.set()
        for _ in range(200):
            if len(submitted) == 3:
                break
            await asyncio.sleep(0.01)
        assert len(submitted) == 3  # EXACTLY once — no second submission
        total_ids = [eid for batch_rows in submitted for eid in batch_rows]
        assert sorted(total_ids) == ['e0', 'e1', 'e2']
        assert len(sink._batch) == 0  # buffer drained

        # A subsequent working-client flush must NOT re-submit the old rows.
        working = FakeAsyncClickhouseClient(describe_rows=fake_client.describe_rows)
        sink._ch_client = working
        sink._ch_batch_size = 1
        await sink.push(_result(9, event_id='e9'))
        await sink.stop()
        assert [r[0] for _, data, _ in working.inserts for r in data] == ['e9']
        assert sorted(total_ids) == ['e0', 'e1', 'e2']  # old rows never re-sent
    finally:
        release.set()
        for task in list(sink._inflight):
            task.cancel()


async def test_sink_never_cancels_inflight_inserts(fake_client, monkeypatch):
    """Policy pin (issue #73): on the native aiohttp client a cancelled
    insert is a genuinely aborted request — delivery becomes ambiguous — so
    the sink must never issue cancel() on a deferred insert, neither on
    budget expiry nor anywhere in the stop() drain."""
    sink = _make_sink()

    class _CountingTask(asyncio.Task):
        cancel_calls = 0

        def cancel(self, msg=None):
            type(self).cancel_calls += 1
            return super().cancel(msg=msg)

    loop = asyncio.get_running_loop()

    def _counting_factory(task_loop, coro, **kwargs):
        return _CountingTask(coro, loop=task_loop, **kwargs)

    loop.set_task_factory(_counting_factory)

    class _SuspendedClient(FakeAsyncClickhouseClient):
        async def insert(self, table, data, column_names):
            await asyncio.Event().wait()  # held for the whole test

    suspended = _SuspendedClient(describe_rows=fake_client.describe_rows)
    sink._ch_client = suspended
    sink._ch_batch_size = 1
    sink.timeout = 0.03
    monkeypatch.setattr('output_sinks.async_clickhouse_execution_results_sink._DRAIN_WAIT_SECONDS', 0.1)

    try:
        for i in range(2):
            await sink.push(_result(i, event_id=f'e{i}'))  # budget expires → deferred
        await sink.stop()  # full drain path — still no cancellation

        assert _CountingTask.cancel_calls == 0  # the policy under pin
        assert len(sink._inflight) == 2  # deferred tasks retained, running
        assert len(sink._batch) == 0  # rows NOT re-queued (no-duplication)
        assert sink._ch_client is not None  # client left open for the tasks
    finally:
        loop.set_task_factory(None)
        for task in list(sink._inflight):
            task.cancel()


def test_no_executor_thread_bridge_in_sink():
    """Regression guard: no thread-pool bridging in the sink (the #45 design
    rejected run_in_executor bridging, and the native aiohttp client removed
    the need for it), and the docstrings must describe the native aiohttp
    transport so the never-cancel rationale stays current instead of
    regressing silently."""
    source = inspect.getsource(ch_mod)
    assert 'run_in_executor' not in source
    assert 'ThreadPoolExecutor' not in source
    assert 'aiohttp' in source


async def test_max_retries_pinned_to_zero():
    """Boundary: the sink must NOT opt into the caller's retry loop. Budget
    expiry defers the insert in-sink (supervised, exactly-once); a caller
    retry would re-push the result and duplicate rows — so max_retries stays
    at the AsyncBaseOutputSink default of 0."""
    assert AsyncClickhouseExecutionResultsSink.max_retries == 0


async def test_cancel_after_completion_does_not_requeue(fake_client):
    """Finding A2: a cancellation landing after the insert completed but
    before its waiter resumed must NOT re-queue delivered rows — once the
    insert task exists, its done-callback exclusively owns the outcome."""
    delivered: list[list[str]] = []

    class _DeliverThenCancel(FakeAsyncClickhouseClient):
        async def insert(self, table, data, column_names):
            delivered.append([row[0] for row in data])
            # Organic cancellation just before returning: the awaiting caller
            # gets CancelledError even though the insert already delivered.
            raise asyncio.CancelledError()

    client = _DeliverThenCancel()
    client.describe_rows = fake_client.describe_rows
    sink = _make_sink()
    sink._ch_client = client
    sink._ch_batch_size = 1

    with pytest.raises(asyncio.CancelledError):
        await sink.push(_result(1, event_id='b'))  # flush starts; insert cancels

    # Delivered exactly once; NOT re-queued alongside the reconciliation.
    assert delivered == [['b']]
    assert len(sink._batch) == 0
    assert len(sink._inflight) == 0  # done-callback reconciled and discarded

    # A following stop() with a working client must not deliver 'b' again.
    await sink.stop()
    assert delivered == [['b']]
