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
"""

import asyncio
from datetime import datetime
from typing import Any, Dict, List, Set

import clickhouse_connect
from osprey.async_worker.adaptor.interfaces import AsyncBaseOutputSink
from osprey.engine.executor.execution_context import ExecutionResult
from osprey.worker.lib.config import Config
from osprey.worker.lib.osprey_shared.logging import get_logger
from shared.metrics import prom_metrics

logger = get_logger('async_clickhouse_execution_results_sink')

DEFAULT_BATCH_SIZE = 1000
# Shutdown drain: per-pass wait for deferred insert tasks, bounded passes.
# A task that misses every pass keeps its rows (no-duplication trade).
_DRAIN_WAIT_SECONDS = 5.0
_DRAIN_MAX_PASSES = 10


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

        self._ch_database = ch_db
        self._ch_table = ch_table
        self._ch_batch_size = ch_batch_size

        # Retained so the client can be constructed lazily on first use:
        # get_async_client stays a coroutine function in clickhouse-connect
        # 1.x (it builds the aiohttp-backed client), and __init__ runs in the
        # sync hookimpl before any loop exists.
        self._ch_conn_kwargs: Dict[str, Any] = {
            'host': ch_host,
            'port': ch_port,
            'username': ch_user,
            'password': ch_pass,
        }
        self._ch_client = None

        self._batch: List[Dict[str, Any]] = []
        self._batch_lock = asyncio.Lock()
        self._schema_lock = asyncio.Lock()
        # Deferred inserts whose rows are owned by the still-running task.
        self._inflight: set = set()

        self._known_columns: Set[str] | None = None
        self._array_columns: Set[str] = set()
        self._column_types: Dict[str, str] = {}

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
        """Add result to batch and insert when the batch is full."""
        row: Dict[str, Any] = {}
        row.update(result.extracted_features)

        batch_to_flush = None
        async with self._batch_lock:
            self._batch.append(row)
            if len(self._batch) >= self._ch_batch_size:
                batch_to_flush = self._batch.copy()
                self._batch = []

        if batch_to_flush:
            await self._flush_batch(batch_to_flush)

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
        """
        logger.info('Stopping async ClickHouse sink, flushing remaining batch...')
        drain_budget = _DRAIN_WAIT_SECONDS
        for _ in range(_DRAIN_MAX_PASSES):
            async with self._batch_lock:
                batch_to_flush = self._batch.copy()
                self._batch = []
            if batch_to_flush:
                await self._flush_batch(batch_to_flush)
            if not self._inflight:
                break
            # asyncio.wait never cancels: pending tasks keep running and keep
            # row ownership across the budget.
            _, pending = await asyncio.wait(set(self._inflight), timeout=drain_budget)
            if pending:
                logger.warning(
                    f'{len(pending)} deferred insert(s) still running after the '
                    f'{drain_budget}s drain; their rows will NOT be re-queued '
                    '(owned by the tasks — shutdown trade)'
                )
                break  # shutdown performs a single bounded wait; remaining tasks keep their rows and stay running
        if self._batch:
            logger.error(f'Shutdown drain left {len(self._batch)} unflushed rows after retries')
        if self._inflight:
            logger.warning(
                f'{len(self._inflight)} deferred insert(s) remain running after '
                'shutdown drain; ClickHouse client left OPEN so they can finish'
            )
        elif self._ch_client is not None:
            await self._ch_client.close()
            self._ch_client = None

    async def _flush_batch(self, batch: List[Dict[str, Any]]) -> None:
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
        insert_task: 'asyncio.Task[Any] | None' = None

        try:
            client = await self._client()
            await self._ensure_schema(batch, client)

            all_fields: Set[str] = set()
            for row in batch:
                all_fields.update(row.keys())

            col_names: List[str] = sorted(self._known_columns or set())

            data_rows: List[List[Any]] = []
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
                client.insert(table=f'{self._ch_database}.{self._ch_table}', data=data_rows, column_names=col_names)
            )
            self._inflight.add(insert_task)
            insert_task.add_done_callback(lambda t, b=batch: self._reconcile_insert(t, b))

            try:
                # Budget only bounds the WAIT; the shielded-by-design task
                # keeps running and owns the rows.
                await asyncio.wait_for(asyncio.shield(insert_task), timeout=self.timeout)
                status = 'ok'
                logger.info(f'Inserted {len(batch)} rows into ClickHouse')
            except asyncio.TimeoutError:
                status = 'deferred'
                logger.warning(
                    f'Insert deferred after {self.timeout}s budget; {len(batch)} rows owned by the in-flight task'
                )
        except asyncio.CancelledError:
            status = 'cancelled'
            if insert_task is None:
                # Cancelled before any task existed — re-queue unconditionally.
                async with self._batch_lock:
                    self._batch.extend(batch)
                logger.warning(f'Flush cancelled before insert started; re-queued {len(batch)} rows')
            else:
                # The task exists: it owns the rows and its done-callback
                # alone reconciles the outcome (pending or done — done()
                # is not proof the caller's cancellation preceded delivery).
                logger.warning(
                    'Flush cancelled while insert task exists; row ownership '
                    'retained by the in-flight task (no re-queue from this sink)'
                )
            raise
        except Exception as e:
            logger.error(f'Error starting flush to Clickhouse: {e}')
            if insert_task is None:
                # Failed before the task took ownership — re-queue here.
                async with self._batch_lock:
                    self._batch.extend(batch)
        finally:
            duration = (datetime.now() - start_time).total_seconds()
            prom_metrics.clickhouse_inserts.labels(status=status).inc(amount=len(batch))
            prom_metrics.clickhouse_insert_duration.labels(status=status).observe(duration)

    def _reconcile_insert(self, task: 'asyncio.Task[Any]', batch: List[Dict[str, Any]]) -> None:
        """Reconcile a deferred insert's ACTUAL outcome (runs on the loop
        thread; no awaits, so it cannot interleave with push).

        success → rows delivered, drop. failure → re-queue. Cancelled →
        dropped loudly (ambiguous delivery: the aborted request may still
        have applied; re-queueing would risk double submission). Our design
        never cancels inserts; only interpreter shutdown can."""
        self._inflight.discard(task)
        if task.cancelled():
            # Ambiguous outcome resolves toward no-duplication: the insert may
            # have delivered, so re-queueing risks double submission. Logged
            # loudly as a possible loss (documented shutdown trade).
            logger.error(
                f'Insert task was cancelled; dropping {len(batch)} rows (possible loss accepted over duplication risk)'
            )
            return
        exc = task.exception()
        if exc is not None:
            logger.error(f'Deferred insert failed ({exc!r}); re-queued {len(batch)} rows')
            self._batch.extend(batch)

    async def _ensure_schema(self, batch: List[Dict[str, Any]], client) -> None:
        """Fetch the table schema lazily on first use, then evolve it for any
        unseen fields (double-checked under the schema lock)."""
        all_fields: Set[str] = set()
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

    async def _add_columns(self, new_fields: Set[str], batch_sample: List[Dict[str, Any]], client) -> None:
        """Add new columns to the Clickhouse table."""
        if not new_fields:
            return

        alter_statements: List[str] = []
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

    def _infer_column_type(self, field_name: str, batch_sample: List[Dict[str, Any]]) -> str:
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
