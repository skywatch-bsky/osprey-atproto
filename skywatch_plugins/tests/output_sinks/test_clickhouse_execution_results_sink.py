"""Tests for ``AsyncClickhouseExecutionResultsSink`` (issue #45, AC.7).

The ClickHouse client is faked at the instance seam; no live ClickHouse.
Covers batching, lazy schema fetch, schema evolution under the lock,
flush-failure re-queue (no raise, no silent data loss), async stop(), and the
deadline-based interval flush (OSP-21: ``OSPREY_CLICKHOUSE_FLUSH_INTERVAL_
SECONDS`` bounds buffered-row age, drives concurrent flushes, and terminates
cleanly at shutdown). Ticker tests inject a fake clock through the module's
``_now``/``_tick_wait`` seams — no real-time sleeps.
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
        'OSPREY_CLICKHOUSE_FLUSH_INTERVAL_SECONDS': 60,
    }.get(key, default)
    return config


def _result(action_id=1, **features):
    action = MagicMock()
    action.action_id = action_id
    return ExecutionResult(extracted_features=dict(features), action=action, effects={}, error_infos=[])


_created_sinks: list[AsyncClickhouseExecutionResultsSink] = []


def _make_sink():
    sink = AsyncClickhouseExecutionResultsSink(config=_config())
    _created_sinks.append(sink)
    return sink


@pytest.fixture(autouse=True)
async def _reap_leftover_tickers():
    """The deadline ticker starts lazily per sink; tests that never reach
    ``stop()`` (the pure size-flush pins) must not leak a pending task into
    the event-loop teardown."""
    yield
    pending = []
    for sink in _created_sinks:
        task = sink._ticker_task
        sink._ticker_task = None
        sink._ticker_stopped = True
        if task is not None and not task.done():
            task.cancel()
            pending.append(task)
    _created_sinks.clear()
    for task in pending:
        await asyncio.gather(task, return_exceptions=True)


class _FakeClock:
    """Injected monotonic clock: time moves only when a test advances it."""

    def __init__(self):
        self.now = 1000.0
        self._advanced = asyncio.Event()

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds
        self._advanced.set()

    async def wait_for_advance(self):
        await self._advanced.wait()
        self._advanced.clear()


@pytest.fixture()
def fake_clock(monkeypatch):
    """Install the injected clock: the sink's append timestamps and deadline
    math read ``_now``, and the ticker's wait returns when the wake event is
    set or the clock advances — never on a real timeout."""
    clock = _FakeClock()

    async def _tick_wait(wake, timeout):
        advance_waiter = asyncio.ensure_future(clock.wait_for_advance())
        wake_waiter = asyncio.ensure_future(wake.wait())
        try:
            await asyncio.wait(
                {advance_waiter, wake_waiter}, timeout=None, return_when=asyncio.FIRST_COMPLETED
            )
        finally:
            advance_waiter.cancel()
            wake_waiter.cancel()

    monkeypatch.setattr(ch_mod, '_now', clock)
    monkeypatch.setattr(ch_mod, '_tick_wait', _tick_wait)
    return clock


async def _wait_until(predicate, description):
    """Bounded deterministic settle loop: pure ``sleep(0)`` yields — no real
    time — until the predicate holds."""
    for _ in range(500):
        if predicate():
            return
        await asyncio.sleep(0)
    raise AssertionError(f'timed out waiting for {description}')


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
    assert len(fake_client.factory_calls) == 1
    assert len(fake_client.inserts) == 1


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
    assert sink._known_columns is None
    assert fake_client.inserts == []

    await sink.push(_result(1, event_id='e1', score=0.5, labels=['spam']))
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

    await sink.push(_result(1, event_id='a'))
    await sink.push(_result(2, event_id='b'))
    await sink.push(_result(3, event_id='c'))

    assert len(fake_client.inserts) == 0
    assert len(sink._batch) == 3

    await sink.stop()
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
    await sink.push(_result(2, event_id='e2'))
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
            await asyncio.Event().wait()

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

    assert len(sink._batch) == 0
    assert len(sink._inflight) == 1
    assert next(iter(sink._inflight)) not in (None,)
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any('1 deferred insert(s) still running' in w and 'NOT be re-queued' in w for w in warnings)
    assert sink._ch_client is not None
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
    sink._ch_batch_size = 1
    sink.timeout = 0.03
    monkeypatch.setattr('output_sinks.async_clickhouse_execution_results_sink._DRAIN_WAIT_SECONDS', 0.2)

    multi = AsyncMultiOutputSink([sink])
    try:
        for i in range(3):
            await multi.push(_result(i, event_id=f'e{i}'))
        assert len(submitted) == 0

        await multi.stop()
        assert len(sink._inflight) == 3
        assert len(sink._batch) == 0
        assert sink._ch_client is not None

        release.set()
        for _ in range(200):
            if len(submitted) == 3:
                break
            await asyncio.sleep(0.01)
        assert len(submitted) == 3
        total_ids = [eid for batch_rows in submitted for eid in batch_rows]
        assert sorted(total_ids) == ['e0', 'e1', 'e2']
        assert len(sink._batch) == 0

        working = FakeAsyncClickhouseClient(describe_rows=fake_client.describe_rows)
        sink._ch_client = working
        sink._ch_batch_size = 1
        await sink.push(_result(9, event_id='e9'))
        await sink.stop()
        assert [r[0] for _, data, _ in working.inserts for r in data] == ['e9']
        assert sorted(total_ids) == ['e0', 'e1', 'e2']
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
            await asyncio.Event().wait()

    suspended = _SuspendedClient(describe_rows=fake_client.describe_rows)
    sink._ch_client = suspended
    sink._ch_batch_size = 1
    sink.timeout = 0.03
    monkeypatch.setattr('output_sinks.async_clickhouse_execution_results_sink._DRAIN_WAIT_SECONDS', 0.1)

    try:
        for i in range(2):
            await sink.push(_result(i, event_id=f'e{i}'))
        await sink.stop()

        assert _CountingTask.cancel_calls == 0
        assert len(sink._inflight) == 2
        assert len(sink._batch) == 0
        assert sink._ch_client is not None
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
            raise asyncio.CancelledError()

    client = _DeliverThenCancel()
    client.describe_rows = fake_client.describe_rows
    sink = _make_sink()
    sink._ch_client = client
    sink._ch_batch_size = 1

    with pytest.raises(asyncio.CancelledError):
        await sink.push(_result(1, event_id='b'))

    assert delivered == [['b']]
    assert len(sink._batch) == 0
    assert len(sink._inflight) == 0

    await sink.stop()
    assert delivered == [['b']]


async def test_flush_interval_config_default():
    """With the interval key absent from config, the sink uses the 60-second
    code default."""
    config = _config()
    config.get_int.side_effect = lambda key, default=None: {
        'OSPREY_CLICKHOUSE_PORT': 8123,
        'OSPREY_CLICKHOUSE_BATCH_SIZE': 3,
    }.get(key, default)
    sink = AsyncClickhouseExecutionResultsSink(config=config)
    _created_sinks.append(sink)
    assert sink._flush_interval_seconds == 60.0


def test_non_positive_flush_interval_rejected():
    """A non-positive interval would make the ticker busy-spin (an always-due
    deadline with an immediate re-wait); reject it at construction."""
    config = _config()
    original = config.get_int.side_effect
    config.get_int.side_effect = lambda key, default=None: (
        0 if key == 'OSPREY_CLICKHOUSE_FLUSH_INTERVAL_SECONDS' else original(key, default)
    )
    with pytest.raises(ValueError, match='OSPREY_CLICKHOUSE_FLUSH_INTERVAL_SECONDS'):
        AsyncClickhouseExecutionResultsSink(config=config)


async def test_interval_flush_fires_at_deadline_at_low_volume(fake_client, fake_clock):
    """AC.2 (OSP-21): with fewer rows than the batch size, no further pushes,
    and no ``stop()``, rows reach an insert start within one interval of their
    APPEND time — the deadline alone flushes them."""
    sink = _make_sink()
    sink._flush_interval_seconds = 5.0

    append_time = fake_clock.now
    await sink.push(_result(1, event_id='late1'))
    await sink.push(_result(2, event_id='late2'))
    await _wait_until(
        lambda: sink._ticker_task is not None and not sink._ticker_task.done(), 'ticker start'
    )
    assert fake_client.inserts == []

    fake_clock.advance(5.0)
    await _wait_until(lambda: len(fake_client.inserts) == 1, 'deadline flush')

    table, data, columns = fake_client.inserts[0]
    assert table == 'default.osprey_execution_results'
    assert [row[0] for row in data] == ['late1', 'late2']
    assert 'event_id' in columns
    assert fake_clock.now - append_time <= 5.0


async def test_rows_pushed_during_deferred_flush_flush_at_own_deadline(fake_client, fake_clock):
    """AC.2 (OSP-21): rows pushed while a prior deferred flush is still in
    flight are flushed at their OWN append-time deadline — the earlier
    flush's deferral never re-anchors the deadline to its completion plus
    another interval, and the two flushes run concurrently."""
    sink = _make_sink()
    sink._ch_batch_size = 100  # no size flush; the deadline must do the work
    sink._flush_interval_seconds = 2.0
    sink.timeout = 0.05

    release = asyncio.Event()
    insert_starts: list[tuple[list[str], float]] = []

    class _BlockingClient(FakeAsyncClickhouseClient):
        async def insert(self, table, data, column_names):
            insert_starts.append(([row[0] for row in data], fake_clock.now))
            await release.wait()

    backend = _BlockingClient()
    backend.describe_rows = fake_client.describe_rows
    sink._ch_client = backend

    await sink.push(_result(1, event_id='a'))
    await sink.push(_result(2, event_id='b'))
    await _wait_until(
        lambda: sink._ticker_task is not None and not sink._ticker_task.done(), 'ticker start'
    )
    assert insert_starts == []

    fake_clock.advance(2.0)
    await _wait_until(lambda: len(insert_starts) == 1, 'first deadline flush start')
    assert len(sink._inflight) == 1

    later_append_time = fake_clock.now
    await sink.push(_result(3, event_id='c'))
    await sink.push(_result(4, event_id='d'))

    fake_clock.advance(2.0)
    await _wait_until(lambda: len(insert_starts) == 2, 'second deadline flush start')

    assert not release.is_set()
    assert [ids for ids, _ in insert_starts] == [['a', 'b'], ['c', 'd']]
    assert insert_starts[1][1] <= later_append_time + 2.0

    release.set()
    await asyncio.gather(*set(sink._inflight) | set(sink._ticker_flush_tasks), return_exceptions=True)
    assert sink._batch == []


class _ContendedBatchLock:
    """``_batch_lock`` proxy for deterministic ownership races: the designated
    holder task acquires the REAL lock and parks on ``hold`` while owning it,
    so the other contender — a due ticker or a pusher — genuinely suspends
    inside the real lock's ``acquire()`` waiter queue until the holder
    releases. ``contender_entered`` fires at the acquisition attempt;
    ``contender_acquired`` only once the lock is handed over."""

    def __init__(self, inner, holder_task):
        self._inner = inner
        self._holder_task = holder_task
        self.holder_acquired = asyncio.Event()
        self.hold = asyncio.Event()
        self.contender_entered = asyncio.Event()
        self.contender_acquired = asyncio.Event()

    async def __aenter__(self):
        if asyncio.current_task() is self._holder_task:
            await self._inner.acquire()
            self.holder_acquired.set()
            await self.hold.wait()
        else:
            self.contender_entered.set()
            await self._inner.acquire()
            self.contender_acquired.set()
        return self

    async def __aexit__(self, exc_type, exc, tb):
        self._inner.release()


def _gate_flush_due(sink):
    """Park the ticker's next ``_flush_due_batch`` call before its lock
    acquisition; the returned gate releases it and the counter proves the
    ticker is parked there."""
    entries = 0
    gate = asyncio.Event()
    original = sink._flush_due_batch

    async def gated():
        nonlocal entries
        entries += 1
        await gate.wait()
        await original()

    sink._flush_due_batch = gated
    return gate, lambda: entries


async def test_concurrent_push_during_tick_delivers_each_row_exactly_once(fake_client, fake_clock):
    """AC.3 (OSP-21): a pusher and a due ticker contending on ``_batch_lock``
    deliver every row exactly once, in BOTH lock orderings. Each ordering
    parks both tasks at their ``_batch_lock`` acquisition points at the same
    injected-clock instant — the holder parked while OWNING the real lock, the
    contender suspended in the lock's own waiter queue — then releases them in
    a chosen order: the push's append before the ticker's snapshot merges both
    rows into one insert; the ticker's snapshot before the push leaves the
    pushed row to the NEXT deadline flush at its own append-time anchor. No
    ``stop()`` and no further pushes deliver any row."""
    sink = _make_sink()
    sink._ch_batch_size = 5
    sink._flush_interval_seconds = 2.0
    client = FakeAsyncClickhouseClient(describe_rows=fake_client.describe_rows)
    sink._ch_client = client

    ticker_gate, flush_due_entries = _gate_flush_due(sink)
    pusher_start = asyncio.Event()

    async def push_racer():
        await pusher_start.wait()
        await sink.push(_result(2, event_id='racer'))

    pusher = asyncio.ensure_future(push_racer())
    lock_probe = _ContendedBatchLock(sink._batch_lock, pusher)
    sink._batch_lock = lock_probe

    await sink.push(_result(1, event_id='seed'))
    await _wait_until(lambda: flush_due_entries() == 1, 'ticker parked at the flush gate')
    assert [row['event_id'] for row in sink._batch] == ['seed']

    pusher_start.set()
    await _wait_until(lock_probe.holder_acquired.is_set, 'pusher owns the batch lock')
    lock_probe.contender_entered.clear()
    lock_probe.contender_acquired.clear()

    fake_clock.advance(2.0)
    ticker_gate.set()
    await _wait_until(lock_probe.contender_entered.is_set, 'due ticker attempts the batch lock')
    assert not lock_probe.contender_acquired.is_set()

    lock_probe.hold.set()
    await _wait_until(lambda: len(client.inserts) == 1, 'contended snapshot insert')
    await asyncio.gather(pusher)
    await _wait_until(lambda: not sink._ticker_flush_tasks and not sink._inflight, 'flush drained')

    delivered = [row[0] for _, data, _ in client.inserts for row in data]
    assert delivered == ['seed', 'racer']
    assert [[row[0] for row in data] for _, data, _ in client.inserts] == [['seed', 'racer']]
    assert len(delivered) == len(set(delivered))
    assert sink._batch == []
    assert sink._oldest_row_ts is None

    sink2 = _make_sink()
    sink2._ch_batch_size = 5
    sink2._flush_interval_seconds = 2.0
    client2 = FakeAsyncClickhouseClient(describe_rows=fake_client.describe_rows)
    sink2._ch_client = client2

    ticker_gate2, flush_due_entries2 = _gate_flush_due(sink2)
    await sink2.push(_result(1, event_id='seed2'))
    await _wait_until(lambda: flush_due_entries2() == 1, 'ticker parked at the flush gate')
    assert sink2._ticker_task is not None

    lock_probe2 = _ContendedBatchLock(sink2._batch_lock, sink2._ticker_task)
    sink2._batch_lock = lock_probe2

    pusher_start2 = asyncio.Event()

    async def push_racer2():
        await pusher_start2.wait()
        await sink2.push(_result(2, event_id='racer2'))

    pusher2 = asyncio.ensure_future(push_racer2())

    fake_clock.advance(2.0)
    ticker_gate2.set()
    await _wait_until(lock_probe2.holder_acquired.is_set, 'due ticker owns the batch lock')
    assert [row['event_id'] for row in sink2._batch] == ['seed2']

    pusher_start2.set()
    await _wait_until(lock_probe2.contender_entered.is_set, 'pusher attempts the batch lock')
    assert not lock_probe2.contender_acquired.is_set()

    lock_probe2.hold.set()
    await _wait_until(lambda: len(client2.inserts) == 1, 'ticker snapshot delivered first')
    await asyncio.gather(pusher2)

    fake_clock.advance(2.0)
    await _wait_until(lambda: len(client2.inserts) == 2, 'pushed row at its own deadline')
    await _wait_until(lambda: not sink2._ticker_flush_tasks and not sink2._inflight, 'flush drained')

    delivered2 = [row[0] for _, data, _ in client2.inserts for row in data]
    assert delivered2 == ['seed2', 'racer2']
    assert [[row[0] for row in data] for _, data, _ in client2.inserts] == [['seed2'], ['racer2']]
    assert len(delivered2) == len(set(delivered2))
    assert sink2._batch == []
    assert sink2._oldest_row_ts is None


@pytest.mark.parametrize(
    ('failure_mode', 'row_features'),
    [
        ('insert', {}),
        ('client_creation', {}),
        ('schema_evolution', {'brand_new_field': 'x'}),
    ],
    ids=['insert-failure', 'client-creation-failure', 'schema-evolution-failure'],
)
async def test_flush_failure_requeues_reanchored_and_delivered_by_next_deadline(
    fake_client, fake_clock, monkeypatch, failure_mode, row_features
):
    """AC.3 (OSP-21), strengthened: every flush-failure re-queue path — a
    failed insert, a failed CLIENT CREATION, and a failed SCHEMA EVOLUTION
    ALTER (the last two land in the generic before-insert except) — re-queues
    without raising and RE-ANCHORS the deadline (a None anchor here strands
    the rows: the ticker only flushes anchored batches), then a later
    deadline flush delivers the rows exactly once with NO further pushes and
    no ``stop()``."""
    sink = _make_sink()
    sink._ch_batch_size = 10
    sink._flush_interval_seconds = 2.0

    if failure_mode == 'insert':
        fake_client._insert_failures_left = 1
    elif failure_mode == 'client_creation':

        async def _failing_factory(**kwargs):
            raise RuntimeError('clickhouse unreachable')

        async def _working_factory(**kwargs):
            fake_client.factory_calls.append(kwargs)
            return fake_client

        monkeypatch.setattr(ch_mod.clickhouse_connect, 'get_async_client', _failing_factory)
    elif failure_mode == 'schema_evolution':
        command_calls = 0
        original_command = fake_client.command

        async def _failing_once_command(sql):
            nonlocal command_calls
            command_calls += 1
            if command_calls == 1:
                raise RuntimeError('ALTER failed')
            await original_command(sql)

        fake_client.command = _failing_once_command

    await sink.push(_result(1, event_id='x', **row_features))
    await _wait_until(lambda: sink._ticker_task is not None, 'ticker start')
    original_anchor = sink._oldest_row_ts

    fake_clock.advance(2.0)
    await _wait_until(
        lambda: (
            len(sink._batch) == 1
            and sink._oldest_row_ts is not None
            and sink._oldest_row_ts != original_anchor
        ),
        're-queue with fresh anchor after flush failure',
    )
    assert fake_client.inserts == []

    if failure_mode == 'client_creation':
        monkeypatch.setattr(ch_mod.clickhouse_connect, 'get_async_client', _working_factory)

    fake_clock.advance(2.0)
    await _wait_until(lambda: len(fake_client.inserts) == 1, 'timed flush after re-anchor')
    delivered = [
        row[columns.index('event_id')] for _, data, columns in fake_client.inserts for row in data
    ]
    assert delivered == ['x']
    assert sink._batch == []


async def test_failed_deferred_insert_requeues_into_nonempty_buffer_without_resetting_anchor(
    fake_client, fake_clock, monkeypatch
):
    """Recheck pin (OSP-21): when a DEFERRED insert (budget expired, rows
    owned by the in-flight task) later fails and its rows are re-queued into
    a buffer that already holds rows, the earlier buffered row's anchor is
    KEPT — not reset to the requeue time — so the whole buffer flushes at the
    kept-anchor deadline and every row is delivered exactly once. Deterministic
    phase gates: injected-clock advances, a release event holding the failing
    insert open across the requeue, and a wait_for patch that expires the
    budget the moment the insert enters (no real-time waits)."""
    sink = _make_sink()
    sink._ch_batch_size = 100  # no size flush; the deadline must do the work
    sink._flush_interval_seconds = 2.0

    insert_starts: list[tuple[list[str], float]] = []
    release = asyncio.Event()
    entered = asyncio.Event()

    class _DeferredFailingClient(FakeAsyncClickhouseClient):
        def __init__(self):
            super().__init__()
            self.failures_left = 1

        async def insert(self, table, data, column_names):
            insert_starts.append(([row[0] for row in data], fake_clock.now))
            entered.set()
            await release.wait()
            if self.failures_left > 0:
                self.failures_left -= 1
                raise RuntimeError('scripted deferred failure')
            self.inserts.append((table, data, list(column_names)))

    backend = _DeferredFailingClient()
    backend.describe_rows = fake_client.describe_rows
    sink._ch_client = backend

    async def expire_budget(awaitable, timeout):
        await entered.wait()
        awaitable.cancel()
        raise TimeoutError

    monkeypatch.setattr(asyncio, 'wait_for', expire_budget)

    await sink.push(_result(1, event_id='a'))
    await _wait_until(lambda: sink._ticker_task is not None, 'ticker start')
    anchor_a = sink._oldest_row_ts

    fake_clock.advance(2.0)
    await _wait_until(lambda: len(insert_starts) == 1, 'first deadline flush start')
    await _wait_until(lambda: len(sink._inflight) == 1, 'deferred insert in flight')
    assert sink._batch == []
    assert sink._oldest_row_ts is None

    await sink.push(_result(2, event_id='b'))
    anchor_b = sink._oldest_row_ts
    assert anchor_b is not None and anchor_b > anchor_a

    fake_clock.advance(1.0)
    requeue_time = fake_clock.now
    release.set()
    await _wait_until(
        lambda: [row['event_id'] for row in sink._batch] == ['b', 'a'],
        'failed deferred insert requeued into nonempty buffer',
    )
    assert sink._oldest_row_ts == anchor_b, (
        'requeue into a nonempty buffer must keep the earlier buffered row anchor '
        f'({anchor_b}), not reset it to the requeue time ({requeue_time})'
    )

    fake_clock.advance(1.0)
    await _wait_until(lambda: len(insert_starts) == 2, 'flush at kept-anchor deadline')
    assert insert_starts[1][1] <= anchor_b + 2.0
    await _wait_until(lambda: sink._batch == [] and not sink._inflight, 'buffer drained')
    delivered = [row[0] for _, data, _ in backend.inserts for row in data]
    assert sorted(delivered) == ['a', 'b']
    assert len(delivered) == len(set(delivered))

    await sink.stop()
    assert sorted(delivered) == ['a', 'b']


async def test_stop_terminates_ticker_without_waiting_interval(fake_client, fake_clock):
    """AC.4 (OSP-21): ``stop()`` terminates the ticker without waiting a
    deadline (no clock advance here), leaves no orphaned ticker or flush
    task, and drains the remainder."""
    sink = _make_sink()
    sink._flush_interval_seconds = 60.0

    await sink.push(_result(1, event_id='pending1'))
    await _wait_until(
        lambda: sink._ticker_task is not None and not sink._ticker_task.done(), 'ticker start'
    )
    ticker = sink._ticker_task

    await sink.stop()

    assert ticker.done()
    assert sink._ticker_task is None
    assert sink._ticker_flush_tasks == set()
    assert [row[0] for _, data, _ in fake_client.inserts for row in data] == ['pending1']


async def test_stop_accounts_for_ticker_flush_task_parked_pre_insert(
    fake_client, fake_clock, monkeypatch
):
    """Blocker pin (OSP-21): ``stop()`` racing a deadline flush task that is
    still in the PRE-INSERT phase (schema fetch) must account for that task.
    The rows it owns exist in neither ``_batch`` nor ``_inflight`` — the only
    tracker is ``_ticker_flush_tasks`` — so the drain must wait on them and
    the client may close only AFTER the parked flush delivers, never over a
    task still parked in the schema/client-creation phase. A tracked set that
    excludes ``_ticker_flush_tasks`` breaks the drain immediately, closes the
    client over the parked task, and strands its rows; this test fails under
    exactly that regression. Deterministic: the injected clock brings the
    flush due, a gated DESCRIBE parks the flush task pre-insert, and a
    one-shot ``asyncio.wait`` hook opens the gate exactly when the drain's
    tracked wait starts (the drain passes ``timeout=<budget>``; the ticker's
    fake ``_tick_wait`` passes ``timeout=None``, so the hook cannot fire
    early) — no real-time waits anywhere."""
    sink = _make_sink()
    sink._ch_batch_size = 100  # no size flush; only the deadline may flush
    sink._flush_interval_seconds = 2.0

    gate = asyncio.Event()
    entered = asyncio.Event()
    events: list[str] = []

    class _PreInsertGatedClient(FakeAsyncClickhouseClient):
        async def query(self, sql):
            events.append('schema-query-entered')
            entered.set()
            await gate.wait()
            events.append('schema-query-released')
            return await super().query(sql)

        async def insert(self, table, data, column_names):
            events.append('insert:' + ','.join(row[0] for row in data))
            await super().insert(table, data, column_names)

        async def close(self):
            events.append('client-close')
            await super().close()

    backend = _PreInsertGatedClient()
    backend.describe_rows = fake_client.describe_rows
    sink._ch_client = backend

    await sink.push(_result(1, event_id='a'))
    await sink.push(_result(2, event_id='b'))
    await _wait_until(
        lambda: sink._ticker_task is not None and not sink._ticker_task.done(), 'ticker start'
    )

    fake_clock.advance(2.0)
    await _wait_until(
        lambda: entered.is_set() and len(sink._ticker_flush_tasks) == 1,
        'ticker flush task parked in the pre-insert schema phase',
    )
    assert sink._batch == []
    assert sink._inflight == set()

    original_wait = asyncio.wait
    drain_wait_started = False

    async def _open_gate_on_drain_wait(aws, **kwargs):
        nonlocal drain_wait_started
        if not drain_wait_started and kwargs.get('timeout') is not None:
            drain_wait_started = True
            gate.set()
        return await original_wait(aws, **kwargs)

    monkeypatch.setattr(asyncio, 'wait', _open_gate_on_drain_wait)

    try:
        await sink.stop()
    finally:
        gate.set()
        await asyncio.gather(*sink._ticker_flush_tasks, return_exceptions=True)

    assert sink._ticker_flush_tasks == set()
    assert sink._inflight == set()
    assert sink._batch == []
    assert len(backend.inserts) == 1
    delivered = [row[0] for _, data, _ in backend.inserts for row in data]
    assert delivered == ['a', 'b']
    assert backend.closed is True
    assert events.index('insert:a,b') < events.index('client-close')
