"""Real-transport smoke for ``AsyncClickhouseExecutionResultsSink`` (issue #73).

Drives the sink against the real compose ClickHouse server through the native
aiohttp client (``clickhouse-connect[async,lz4]==1.13.0``), and separately
exercises the live sync ``get_client`` path — the sync library jumps
0.14.1 → 1.13.0 in this change and is otherwise fake-covered everywhere.

Prerequisites:
    docker compose up -d clickhouse   # publishes 127.0.0.1:8123, wait for health

Run from the repo root with the workspace environment:
    uv run python scripts/smoke_clickhouse_async_sink.py

This script is intentionally NOT PEP 723 standalone: it imports first-party
workspace modules (``osprey.worker.lib.config``, ``output_sinks``) whose
third-party dependency set lives in ``uv.lock``; an isolated PEP 723
environment cannot express that without drifting from the lock.

Safety: all rows go only to the scratch table
``osprey_execution_results_smoke``, wired through the env→Config bridge and
asserted before the first push. The table is dropped best-effort on every
exit path (a cleanup failure is reported, not masked).
"""

import asyncio
import sys
from datetime import datetime
from pathlib import Path

import clickhouse_connect

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / 'osprey_worker' / 'src'))
sys.path.insert(0, str(REPO_ROOT / 'skywatch_plugins' / 'src'))

from osprey.worker.lib.config import Config, config_from_env  # noqa: E402
from output_sinks.async_clickhouse_execution_results_sink import (  # noqa: E402
    AsyncClickhouseExecutionResultsSink,
)

TABLE = 'osprey_execution_results_smoke'
SYNC_CONN_KWARGS = {'host': '127.0.0.1', 'port': 8123, 'username': 'default', 'password': 'clickhouse'}

_step_counter = 0


def _step(message: str) -> None:
    global _step_counter
    _step_counter += 1
    print(f'[step {_step_counter}] {message}', flush=True)


class _FakeResult:
    """The sink reads only ``extracted_features`` from a pushed result."""

    def __init__(self, extracted_features):
        self.extracted_features = extracted_features


class _SlowInsertProxy:
    """Delays the insert wrapper so the caller budget expires while a deferred
    insert task owns the rows; the real native request then runs underneath
    during stop()'s drain. The transport-level mid-flight window itself cannot
    be staged from the client without server-side slowness — the unit tests
    pin the cancellation policy at the task level instead."""

    def __init__(self, inner, delay_seconds: float):
        self._inner = inner
        self._delay_seconds = delay_seconds
        self.inserts_started = 0
        self.inserts_finished = 0

    async def query(self, sql):
        return await self._inner.query(sql)

    async def command(self, sql):
        return await self._inner.command(sql)

    async def insert(self, table, data, column_names):
        self.inserts_started += 1
        await asyncio.sleep(self._delay_seconds)
        await self._inner.insert(table, data, column_names)
        self.inserts_finished += 1

    async def close(self):
        await self._inner.close()


def _sync_client():
    return clickhouse_connect.get_client(**SYNC_CONN_KWARGS)


async def main() -> int:
    sync = _sync_client()
    sink: AsyncClickhouseExecutionResultsSink | None = None
    try:
        sync.command(f'DROP TABLE IF EXISTS default.{TABLE}')
        sync.command(f"""
            CREATE TABLE default.{TABLE} (
                __action_id Int64,
                __timestamp DateTime64(3),
                __error_count Nullable(Int32)
            ) ENGINE = MergeTree()
            ORDER BY (__action_id, __timestamp)
        """)
        _step('scratch table created via live sync client (0.14.1 → 1.13.0 sync path, DDL)')
        # Wire the sink through the env→Config bridge, never bare Config():
        # bare Config() silently falls back to constructor defaults and would
        # target the real osprey_execution_results table.
        env = {
            'OSPREY_CLICKHOUSE_HOST': '127.0.0.1',
            'OSPREY_CLICKHOUSE_PORT': '8123',
            'OSPREY_CLICKHOUSE_USER': 'default',
            'OSPREY_CLICKHOUSE_PASSWORD': 'clickhouse',
            'OSPREY_CLICKHOUSE_DB': 'default',
            'OSPREY_CLICKHOUSE_TABLE': TABLE,
            'OSPREY_CLICKHOUSE_BATCH_SIZE': '3',
        }
        sink = AsyncClickhouseExecutionResultsSink(Config(config_from_env(env)))
        assert sink._ch_table == TABLE, f'wiring mistake: sink targets {sink._ch_table!r}'
        _step(f'sink wired through env→Config bridge; table asserted = {sink._ch_table}')

        # Phase 1: batch flush with an unseen field → lazy DESCRIBE +
        # ALTER TABLE ADD COLUMN schema evolution through the native client.
        now = datetime.now()
        for i in range(3):
            await sink.push(
                _FakeResult(
                    {
                        '__action_id': i + 1,
                        '__timestamp': now,
                        '__error_count': i if i % 2 == 0 else None,
                        'event_id': f'e{i}',
                        'smoke_unseen_field': f'unseen-{i}',
                    }
                )
            )
        _step('pushed 3 rows; unseen field forced lazy DESCRIBE + ALTER TABLE ADD COLUMN')

        client = sink._ch_client
        assert client is not None, 'native client must be constructed lazily by the first flush'
        result = await client.query(
            f'SELECT __action_id, event_id, smoke_unseen_field, __error_count '
            f'FROM default.{TABLE} ORDER BY __action_id'
        )
        rows = result.result_rows
        assert len(rows) == 3, f'expected 3 rows, got {len(rows)}'
        assert [row[0] for row in rows] == [1, 2, 3]
        assert rows[0][1] == 'e0' and rows[0][2] == 'unseen-0'
        assert rows[0][3] == 0 and rows[1][3] is None
        _step('read-back via native async client verified (schema-evolved columns included)')

        # Phase 2: budget-deferred slow insert delivered through stop().
        proxy = _SlowInsertProxy(client, delay_seconds=1.5)
        sink._ch_client = proxy
        sink._ch_batch_size = 1
        sink.timeout = 0.3  # caller budget expires while the insert is in flight
        await sink.push(
            _FakeResult({'__action_id': 99, '__timestamp': now, '__error_count': None, 'event_id': 'e-deferred'})
        )
        assert sink._inflight, 'insert must be deferred, not completed'
        assert proxy.inserts_started == 1 and proxy.inserts_finished == 0
        _step('slow insert deferred after the 0.3s budget; rows owned by the in-flight task')

        await sink.stop()  # drain PAST the budget without ever cancelling
        assert proxy.inserts_finished == 1, 'stop() must let the deferred insert DELIVER'
        assert len(sink._batch) == 0, 'delivered rows must not be re-queued'
        assert sink._ch_client is None, 'client closed only after the deferred insert drained'
        _step('stop() drained the deferred insert to delivery through the still-open native client')

        # Live sync-path check on the same server.
        sync2 = _sync_client()
        try:
            assert sync2.query('SELECT 1').result_rows == [(1,)]
            described = {row[0] for row in sync2.query(f'DESCRIBE TABLE default.{TABLE}').result_rows}
            assert {'__action_id', '__timestamp', '__error_count', 'event_id', 'smoke_unseen_field'} <= described
            deferred = sync2.query(f"SELECT count() FROM default.{TABLE} WHERE event_id = 'e-deferred'").result_rows
            assert deferred == [(1,)], f'deferred row missing server-side: {deferred!r}'
        finally:
            sync2.close()
        _step('live sync-path check passed (get_client SELECT 1 + DESCRIBE + deferred row present)')
        return 0
    finally:
        if sink is not None and sink._ch_client is not None:
            try:
                await sink._ch_client.close()
            except Exception as close_error:
                print(f'cleanup: closing sink client failed: {close_error}', flush=True)
        try:
            sync.command(f'DROP TABLE IF EXISTS default.{TABLE}')
            _step('scratch table dropped')
        except Exception as drop_error:
            print(f'cleanup: dropping scratch table failed: {drop_error}', flush=True)
        finally:
            sync.close()


if __name__ == '__main__':
    sys.exit(asyncio.run(main()))
