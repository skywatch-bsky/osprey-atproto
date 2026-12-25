# pattern: Imperative Shell
"""Async ClickHouse execution-results sink for the async runtime (issue #45).

Async port of ``ClickhouseExecutionResultsSink``: the native aiohttp-backed
``clickhouse_connect`` async client (``clickhouse-connect[async,lz4]==1.13.0``),
``asyncio.Lock`` for batching and schema evolution, and a lazy
schema fetch (``__init__`` cannot await, so the DESCRIBE runs on first push).

Documented divergence from the sync sink: a flush failure re-queues the batch
and reports metrics but does not raise. Under ``AsyncMultiOutputSink`` a raise
would retry-push the same ExecutionResult after these rows were already
re-queued internally, duplicating them. Re-queueing preserves the no-silent-
data-loss invariant (rows stay in memory until a later flush succeeds).

Delivery guarantee is scoped to this sink's own logic: the timeout/cancel
paths never re-queue an owned batch, so this sink never submits those rows a
second time. The 1.13.0 transport itself may replay an insert once on a
retryable remote-close or connection timeout (its built-in retry machinery),
so a transport failure that the sink re-queues can still double-apply
upstream of this design — unchanged from the sync sink before it.

Interval flush (bounded result visibility): besides the size flush, a
deadline-based ticker task — lazily started on the first push, since there
is no start hook and ``__init__`` cannot await — flushes the buffer when its
oldest row has been buffered for ``OSPREY_CLICKHOUSE_FLUSH_INTERVAL_SECONDS``
(default 60). The deadline is anchored to the row's monotonic APPEND time,
never to a previous flush's completion, and each due flush runs as its own
concurrent task: a slow or deferred in-flight flush (schema setup, the 30 s
insert budget) does not postpone the next deadline, because every snapshot
takes ownership of distinct rows under the batch lock. A batch re-queued
after a failed insert re-anchors at its re-append only when the buffer was
empty; rows already buffered keep their earlier deadline, and the re-queued
rows then flush no later than it.

Durability scope: rows buffered in memory are lost if the process crashes,
because the Kafka input commits may already have advanced past them; the
configured interval bounds that crash window and when the flush starts, not
query visibility — a row becomes query-visible only once that insert
completes. Insert-completion latency, transport retries, and re-queues during
a ClickHouse outage are separately configured concerns outside this bound. At
firehose rates the size flush still dominates, so the production
``OSPREY_CLICKHOUSE_BATCH_SIZE`` remains valid; the interval bound matters
at low volume.
"""

import asyncio
import time
from datetime import datetime
from typing import TYPE_CHECKING, Any

import clickhouse_connect
from osprey.async_worker.adaptor.interfaces import AsyncBaseOutputSink
from osprey.worker.lib.osprey_shared.logging import get_logger
from shared.metrics import prom_metrics

if TYPE_CHECKING:
    from osprey.engine.executor.execution_context import ExecutionResult
    from osprey.worker.lib.config import Config

logger = get_logger('async_clickhouse_execution_results_sink')

DEFAULT_BATCH_SIZE = 1000
DEFAULT_FLUSH_INTERVAL_SECONDS = 60
_DRAIN_WAIT_SECONDS = 5.0
_DRAIN_MAX_PASSES = 10

_now = time.monotonic


async def _tick_wait(event: asyncio.Event, timeout: float) -> None:
    """Block until ``event`` is set or ``timeout`` seconds elapse.

    Wake seam for the deadline ticker. ``asyncio.timeout`` needs no auxiliary
    waiter task (unlike ``wait_for``); when it expires it cancels only the
    task executing this wait — the ticker itself, which owns no rows — so the
    never-cancel policy over insert tasks is untouched. The wait never owns
    rows; abandoning it (shutdown) is always safe.
    """
    try:
        async with asyncio.timeout(timeout):
            await event.wait()
    except TimeoutError:
        pass


class AsyncClickhouseExecutionResultsSink(AsyncBaseOutputSink):
    timeout = 30.0

    def __init__(self, config: Config):
        ch_host = config.get_str('OSPREY_CLICKHOUSE_HOST', 'localhost')
        ch_port = config.get_int('OSPREY_CLICKHOUSE_PORT', 8123)
        ch_user = config.get_str('OSPREY_CLICKHOUSE_USER', 'default')
        ch_pass = config.get_str('OSPREY_CLICKHOUSE_PASSWORD', 'clickhouse')
        ch_db = config.get_str('OSPREY_CLICKHOUSE_DB', 'default')
        ch_table = config.get_str('OSPREY_CLICKHOUSE_TABLE', 'osprey_execution_results')
        ch_batch_size = config.get_int('OSPREY_CLICKHOUSE_BATCH_SIZE', DEFAULT_BATCH_SIZE)
        ch_flush_interval = config.get_int(
            'OSPREY_CLICKHOUSE_FLUSH_INTERVAL_SECONDS', DEFAULT_FLUSH_INTERVAL_SECONDS
        )
        if ch_flush_interval <= 0:
            raise ValueError(
                'invalid configuration: OSPREY_CLICKHOUSE_FLUSH_INTERVAL_SECONDS must be '
                f'positive, got {ch_flush_interval}'
            )

        self._ch_database = ch_db
        self._ch_table = ch_table
        self._ch_batch_size = ch_batch_size
        self._flush_interval_seconds = float(ch_flush_interval)

        self._ch_conn_kwargs: dict[str, Any] = {
            'host': ch_host,
            'port': ch_port,
            'username': ch_user,
            'password': ch_pass,
        }
        self._ch_client = None

        self._batch: list[dict[str, Any]] = []
        self._batch_lock = asyncio.Lock()
        self._schema_lock = asyncio.Lock()
        self._inflight: set = set()

        self._oldest_row_ts: float | None = None
        self._wake_event = asyncio.Event()
        self._ticker_task: asyncio.Task[None] | None = None
        self._ticker_flush_tasks: set[asyncio.Task[None]] = set()
        self._ticker_stopped = False

        self._known_columns: set[str] | None = None
        self._array_columns: set[str] = set()
        self._column_types: dict[str, str] = {}

    async def _client(self):
        """Awaitable client construction, double-checked under the schema lock.

        The aiohttp-backed client is constructed exactly once. clickhouse-connect
        1.13.0 ships type stubs (``py.typed``), so the kwargs call is checked.
        """
        if self._ch_client is None:
            async with self._schema_lock:
                if self._ch_client is None:
                    self._ch_client = await clickhouse_connect.get_async_client(**self._ch_conn_kwargs)
        return self._ch_client

    def will_do_work(self, result: ExecutionResult) -> bool:
        return True

    async def push(self, result: ExecutionResult) -> None:
        """Add result to batch and insert when the batch is full.

        The first row of a fresh buffer also anchors the interval-flush
        deadline at its own append time and starts the (lazily created)
        deadline ticker; a size flush clears the anchor along with the batch.
        """
        row: dict[str, Any] = {}
        row.update(result.extracted_features)

        batch_to_flush = None
        async with self._batch_lock:
            if not self._batch:
                self._oldest_row_ts = _now()
                self._wake_event.set()
            self._batch.append(row)
            if len(self._batch) >= self._ch_batch_size:
                batch_to_flush = self._batch.copy()
                self._batch = []
                self._oldest_row_ts = None

        self._ensure_ticker()
        if batch_to_flush:
            await self._flush_batch(batch_to_flush)

    def _ensure_ticker(self) -> None:
        """Lazily start the deadline ticker on the first push.

        ``__init__`` cannot await and ``AsyncBaseOutputSink`` has no start
        hook, so the ticker is created here; a sink that stopped must not
        restart it on a late push.
        """
        if self._ticker_stopped:
            return
        if self._ticker_task is None or self._ticker_task.done():
            self._ticker_task = asyncio.get_running_loop().create_task(
                self._ticker_loop(), name='osprey-clickhouse-flush-ticker'
            )

    async def _ticker_loop(self) -> None:
        """Deadline-based flush ticker.

        Each iteration recomputes the timeout from the current deadline and
        wakes on the wake event or the timeout, whichever comes first — so a
        batch that appears mid-wait is never held past its own
        append-time deadline. Due flushes are handed to concurrent tasks (see
        ``_flush_due_batch``) and never run inline, keeping deadline
        responsiveness independent of a slow in-flight flush.
        """
        while True:
            timeout = await self._seconds_until_deadline()
            await _tick_wait(self._wake_event, timeout)
            self._wake_event.clear()
            if self._ticker_stopped:
                return
            await self._flush_due_batch()

    async def _seconds_until_deadline(self) -> float:
        """Timeout for the next ticker wait: the current batch's deadline
        (oldest append + interval), or one full interval when the buffer is
        empty. A batch that appears mid-wait is anchored at its own append
        time, so the ticker always wakes no later than its deadline."""
        async with self._batch_lock:
            if self._oldest_row_ts is None:
                return self._flush_interval_seconds
            return max(0.0, self._oldest_row_ts + self._flush_interval_seconds - _now())

    async def _flush_due_batch(self) -> None:
        """Snapshot-and-clear the buffer if its deadline is due, and hand the
        snapshot to a concurrent flush task (exactly the ``push`` size-flush
        pattern, so a size flush racing the ticker hands each row to exactly
        one flush). The task — not an inline await — keeps the ticker's
        deadline responsiveness: the next due flush may start while schema
        setup or a deferred insert from a previous flush is still in flight.
        """
        batch_to_flush = None
        async with self._batch_lock:
            if (
                self._oldest_row_ts is not None
                and _now() - self._oldest_row_ts >= self._flush_interval_seconds
            ):
                batch_to_flush = self._batch.copy()
                self._batch = []
                self._oldest_row_ts = None
        if not batch_to_flush:
            return
        flush_task = asyncio.ensure_future(self._flush_batch(batch_to_flush))
        self._ticker_flush_tasks.add(flush_task)
        flush_task.add_done_callback(self._on_ticker_flush_done)

    def _on_ticker_flush_done(self, task: asyncio.Task[None]) -> None:
        self._ticker_flush_tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            logger.error(f'Deadline flush task failed unexpectedly: {task.exception()!r}')

    def _note_rows_requeued(self) -> None:
        """Re-anchor the flush deadline on a re-append (failure or cancel
        path): an empty buffer anchors at now; an earlier anchor, held by
        rows already buffered, is kept so those rows keep their age bound
        and the re-queued rows flush no later than it. Wakes the ticker to
        recompute either way. Safe without the batch lock: runs on the loop
        thread with no awaits, so it cannot interleave with the push/ticker
        snapshot sections (same rationale as ``_reconcile_insert``)."""
        now = _now()
        if self._oldest_row_ts is None or now < self._oldest_row_ts:
            self._oldest_row_ts = now
        self._wake_event.set()

    async def stop(self) -> None:
        """Flush remaining rows and drain deferred inserts before closing.

        Shutdown ownership policy (issue #45 final round): a deferred insert
        task owns its rows until it actually completes. The drain waits for
        pending tasks without ever cancelling them (``asyncio.wait`` does not
        cancel on timeout); a task that does not finish within the drain
        budget keeps its rows and stays running — ambiguity resolves toward
        no-duplication, at the documented cost of possible loss at process
        exit. Rows re-queued by a task that fails AFTER the drain loop has
        broken out are retained in the buffer and logged, not retried. The
        client is closed only when no insert task remains: closing
        the aiohttp-backed client would abort its pending requests, exactly
        what the drain avoids.

        The deadline ticker is terminated first, cooperatively and without
        waiting any deadline: the stop flag plus wake event break its current
        wait immediately, and between ticks it owns no rows, so no
        cancellation is needed. A flush task it already handed off stays
        tracked in ``_ticker_flush_tasks`` and is awaited by the drain below
        — never cancelled, never orphaned.
        """
        await self._stop_ticker()
        logger.info('Stopping async ClickHouse sink, flushing remaining batch...')
        drain_budget = _DRAIN_WAIT_SECONDS
        for _ in range(_DRAIN_MAX_PASSES):
            async with self._batch_lock:
                batch_to_flush = self._batch.copy()
                self._batch = []
                self._oldest_row_ts = None
            if batch_to_flush:
                await self._flush_batch(batch_to_flush)
            tracked = set(self._inflight) | set(self._ticker_flush_tasks)
            if not tracked:
                break
            _, pending = await asyncio.wait(tracked, timeout=drain_budget)
            if pending:
                logger.warning(
                    f'{len(pending)} deferred insert(s) still running after the '
                    f'{drain_budget}s drain; their rows will NOT be re-queued '
                    '(owned by the tasks — shutdown trade)'
                )
                break
        if self._batch:
            logger.error(f'Shutdown drain left {len(self._batch)} unflushed rows after retries')
        if self._ticker_flush_tasks:
            logger.warning(
                f'{len(self._ticker_flush_tasks)} deadline flush task(s) remain running after '
                'shutdown drain; ClickHouse client left OPEN so they can finish'
            )
        if self._inflight:
            logger.warning(
                f'{len(self._inflight)} deferred insert(s) remain running after '
                'shutdown drain; ClickHouse client left OPEN so they can finish'
            )
        elif not self._ticker_flush_tasks and self._ch_client is not None:
            await self._ch_client.close()
            self._ch_client = None

    async def _stop_ticker(self) -> None:
        """Terminate the deadline ticker cooperatively: set the stop flag and
        wake it, then await its exit. No deadline is waited and no task is
        cancelled; the ticker exits before its next due flush, leaving any
        remaining rows to the drain."""
        self._ticker_stopped = True
        self._wake_event.set()
        ticker, self._ticker_task = self._ticker_task, None
        if ticker is not None and not ticker.done():
            await asyncio.gather(ticker, return_exceptions=True)

    async def _flush_batch(self, batch: list[dict[str, Any]]) -> None:
        """Start the insert as a supervised task and hand row ownership to it.

        On budget expiry the task is NOT cancelled: on the native aiohttp
        client, cancelling an in-flight insert aborts a real HTTP request
        mid-flight, so delivery is ambiguous — the server may still apply
        rows after the abort — and a re-queue here would double-submit. The
        task keeps row ownership; its done-callback reconciles the actual
        outcome — success drops the batch, failure re-queues it.
        Caller cancellation propagates without touching the task.
        """
        if not batch:
            return

        status = 'error'
        start_time = datetime.now()
        insert_task: asyncio.Task[Any] | None = None

        try:
            client = await self._client()
            await self._ensure_schema(batch, client)

            all_fields: set[str] = set()
            for row in batch:
                all_fields.update(row.keys())

            col_names: list[str] = sorted(self._known_columns or set())

            data_rows: list[list[Any]] = []
            for row in batch:
                data_row = []
                for col in col_names:
                    val = row.get(col)
                    if val is None and col in self._array_columns:
                        val = []
                    elif (
                        val is not None
                        and self._column_types.get(col) == 'Nullable(String)'
                        and not isinstance(val, str)
                    ):
                        val = str(val)
                    data_row.append(val)
                data_rows.append(data_row)

            insert_task = asyncio.ensure_future(
                client.insert(
                    table=f'{self._ch_database}.{self._ch_table}', data=data_rows, column_names=col_names
                )
            )
            self._inflight.add(insert_task)
            insert_task.add_done_callback(lambda t, b=batch: self._reconcile_insert(t, b))

            try:
                await asyncio.wait_for(asyncio.shield(insert_task), timeout=self.timeout)
                status = 'ok'
                logger.info(f'Inserted {len(batch)} rows into ClickHouse')
            except TimeoutError:
                status = 'deferred'
                logger.warning(
                    f'Insert deferred after {self.timeout}s budget; {len(batch)} rows owned by the in-flight task'
                )
        except asyncio.CancelledError:
            status = 'cancelled'
            if insert_task is None:
                async with self._batch_lock:
                    self._batch.extend(batch)
                    self._note_rows_requeued()
                logger.warning(f'Flush cancelled before insert started; re-queued {len(batch)} rows')
            else:
                logger.warning(
                    'Flush cancelled while insert task exists; row ownership '
                    'retained by the in-flight task (no re-queue from this sink)'
                )
            raise
        except Exception as e:
            logger.error(f'Error starting flush to Clickhouse: {e}')
            if insert_task is None:
                async with self._batch_lock:
                    self._batch.extend(batch)
                    self._note_rows_requeued()
        finally:
            duration = (datetime.now() - start_time).total_seconds()
            prom_metrics.clickhouse_inserts.labels(status=status).inc(amount=len(batch))
            prom_metrics.clickhouse_insert_duration.labels(status=status).observe(duration)

    def _reconcile_insert(self, task: asyncio.Task[Any], batch: list[dict[str, Any]]) -> None:
        """Reconcile a deferred insert's ACTUAL outcome (runs on the loop
        thread; no awaits, so it cannot interleave with push).

        success → rows delivered, drop. failure → re-queue. Cancelled →
        dropped loudly (ambiguous delivery: the aborted request may still
        have applied; re-queueing would risk double submission). Our design
        never cancels inserts; only interpreter shutdown can."""
        self._inflight.discard(task)
        if task.cancelled():
            logger.error(
                f'Insert task was cancelled; dropping {len(batch)} rows (possible loss accepted over duplication risk)'
            )
            return
        exc = task.exception()
        if exc is not None:
            logger.error(f'Deferred insert failed ({exc!r}); re-queued {len(batch)} rows')
            self._batch.extend(batch)
            self._note_rows_requeued()

    async def _ensure_schema(self, batch: list[dict[str, Any]], client) -> None:
        """Fetch the table schema lazily on first use, then evolve it for any
        unseen fields (double-checked under the schema lock)."""
        all_fields: set[str] = set()
        for row in batch:
            all_fields.update(row.keys())

        if self._known_columns is None:
            async with self._schema_lock:
                if self._known_columns is None:
                    await self._get_schema(client)

        new_fields = all_fields - (self._known_columns or set())
        if not new_fields:
            return

        async with self._schema_lock:
            new_fields = all_fields - (self._known_columns or set())
            if new_fields:
                await self._add_columns(new_fields, batch, client)
                self._known_columns.update(new_fields)  # type: ignore[union-attr]  # set above when None

    async def _get_schema(self, client) -> None:
        """Describe the table; on failure degrade to an empty known-set (the
        first ALTER pass then adds every encountered column)."""
        try:
            result = await client.query(f'DESCRIBE TABLE {self._ch_database}.{self._ch_table}')
            self._array_columns = {row[0] for row in result.result_rows if 'Array' in row[1]}
            self._column_types = {row[0]: row[1] for row in result.result_rows}
            self._known_columns = {row[0] for row in result.result_rows}
            logger.info(f'Initialized ClickHouse schema with {len(self._known_columns)} known columns')
        except Exception as e:
            logger.warning(f'Could not get current schema: {e}')
            self._array_columns = set()
            self._column_types = {}
            self._known_columns = set()

    async def _add_columns(
        self, new_fields: set[str], batch_sample: list[dict[str, Any]], client
    ) -> None:
        """Add new columns to the Clickhouse table."""
        if not new_fields:
            return

        alter_statements: list[str] = []
        for field_name in new_fields:
            column_type = self._infer_column_type(field_name, batch_sample)
            alter_statements.append(f'ADD COLUMN IF NOT EXISTS `{field_name}` {column_type}')

            self._column_types[field_name] = column_type
            if column_type.startswith('Array'):
                self._array_columns.add(field_name)

        alter_query = f"""
            ALTER TABLE {self._ch_database}.{self._ch_table}
            {', '.join(alter_statements)}
        """

        try:
            await client.command(alter_query)
            logger.info(f'Added columns: {", ".join(new_fields)}')
        except Exception as e:
            logger.error(f'Error adding columns {new_fields}: {e}')
            raise

    def _infer_column_type(self, field_name: str, batch_sample: list[dict[str, Any]]) -> str:
        """Infer Clickhouse column type from sample data."""
        sample_value = None
        for row in batch_sample:
            if field_name in row and row[field_name] is not None:
                sample_value = row[field_name]
                break

        if sample_value is None:
            return 'Nullable(String)'

        if isinstance(sample_value, bool):
            return 'Nullable(UInt8)'
        elif isinstance(sample_value, int):
            return 'Nullable(Int64)'
        elif isinstance(sample_value, float):
            return 'Nullable(Float64)'
        elif isinstance(sample_value, datetime):
            return 'Nullable(DateTime64(3))'
        elif isinstance(sample_value, list):
            return 'Array(String)'
        else:
            return 'Nullable(String)'
