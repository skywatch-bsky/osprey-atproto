"""Exercise cache degradation through real service queries and cache decoding."""

import asyncio
import json
from collections.abc import AsyncIterator  # noqa: TC003  # annotation runtime-resolved (get_type_hints)
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio
from osprey.engine.language_types.entities import EntityT  # noqa: TC002  # annotation runtime-resolved (get_type_hints)
from osprey.worker.lib.config import Config
from osprey.worker.lib.osprey_shared.labels import LabelStatus
from services.async_local_db_labels_service import AsyncLabelsModel, AsyncLocalDbLabelsService
from services.label_cache import READ_DEADLINE_SCRIPT, LabelCache
from shared.cache import AsyncCacheClient
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

URI = 'at://did:plc:cachefallback/app.bsky.feed.post/example'
SOURCE = 'did:plc:e4elbtctnfqocyfcml6h2lf7'


@pytest_asyncio.fixture
async def labels_db() -> AsyncIterator[tuple[AsyncEngine, list[str]]]:
    engine = create_async_engine('sqlite+aiosqlite://')
    selects: list[str] = []

    def record_select(
        connection: Any, cursor: Any, statement: str, parameters: Any, context: Any, executemany: bool
    ) -> None:
        if statement.lstrip().upper().startswith('SELECT'):
            selects.append(statement)

    event.listen(engine.sync_engine, 'before_cursor_execute', record_select)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(AsyncLabelsModel.__table__.create)
            await connection.execute(
                AsyncLabelsModel.__table__.insert(),
                {
                    'src': SOURCE,
                    'uri': URI,
                    'val': 'spam',
                    'cid': 'bafyexample',
                    'cts': datetime(2026, 1, 1, tzinfo=UTC),
                    'exp': None,
                },
            )
        yield engine, selects
    finally:
        await engine.dispose()


def make_service(engine: AsyncEngine, cache: LabelCache) -> AsyncLocalDbLabelsService:
    config = MagicMock(spec=Config)
    config.get_str_list.side_effect = TypeError('expected a list, got a string')
    config.get_str.side_effect = lambda key, default=None: {
        'LABEL_VALUE_SOURCE_DIDS': json.dumps([SOURCE]),
        'OSPREY_BLUESKY_LABELER_DID': SOURCE,
    }.get(key, default)
    return AsyncLocalDbLabelsService(config, engine=engine, label_cache=cache)


def read_key() -> tuple[EntityT[Any], None]:
    return cast('EntityT[Any]', SimpleNamespace(id=URI)), None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'payload', [b'not-json', b'{"v":1,"rows":{}}', b'{"v":1,"rows":[{"val":"forged"}]}']
)
async def test_malformed_payload_reads_sql_and_repairs_cache(
    labels_db: tuple[AsyncEngine, list[str]], fake_async_cache: Any, payload: bytes
) -> None:
    engine, selects = labels_db
    cache = LabelCache(fake_async_cache, 60)
    service = make_service(engine, cache)
    rows_key = LabelCache._keys(URI)[1]
    await fake_async_cache.set_raw(rows_key, payload, 60)

    result = await service.get_from_service(read_key())

    assert set(result.labels) == {'spam'}
    assert result.labels['spam'].status == LabelStatus.ADDED
    assert len(selects) == 1
    repaired = await fake_async_cache.get_raw(rows_key)
    assert repaired != payload
    assert json.loads(repaired) == {
        'v': 1,
        'rows': [
            {
                'src': SOURCE,
                'val': 'spam',
                'cid': 'bafyexample',
                'cts': '2026-01-01T00:00:00',
                'exp': None,
            }
        ],
    }
    assert any(op[0] == 'eval' for op in fake_async_cache.ops)

    cached_result = await service.get_from_service(read_key())
    assert cached_result == result
    assert len(selects) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('client_state', ['raising', 'uninitialized'])
async def test_unavailable_redis_reads_sql_without_cache_fill(
    labels_db: tuple[AsyncEngine, list[str]], client_state: str
) -> None:
    engine, selects = labels_db
    client = AsyncMock(spec=AsyncCacheClient)
    client.initialized = client_state == 'raising'
    client.get_raw.side_effect = ConnectionError('redis unavailable')
    client.set_raw.side_effect = ConnectionError('redis unavailable')
    client.eval.side_effect = ConnectionError('redis unavailable')
    service = make_service(engine, LabelCache(client, 60))

    for expected_selects in (1, 2):
        result = await service.get_from_service(read_key())
        assert set(result.labels) == {'spam'}
        assert result.labels['spam'].status == LabelStatus.ADDED
        assert len(selects) == expected_selects

    assert client.get_raw.await_count == (4 if client_state == 'raising' else 0)
    client.set_raw.assert_not_awaited()
    assert client.eval.await_count == (2 if client_state == 'raising' else 0)
    assert all(call.args[0] == READ_DEADLINE_SCRIPT for call in client.eval.await_args_list)


@pytest.mark.asyncio
@pytest.mark.parametrize('fill_time', [25.0, 60.0, 75.0])
async def test_delayed_select_cannot_extend_external_ingestion_staleness(
    labels_db, fake_async_cache, monkeypatch, fill_time
) -> None:
    engine, selects = labels_db
    now = [0.0]
    fake_async_cache._now = lambda: now[0]
    cache = LabelCache(fake_async_cache, 60)
    service = make_service(engine, cache)
    selected = asyncio.Event()
    release = asyncio.Event()
    original_select = service._select_rows

    async def delayed_select(uri):
        rows = await original_select(uri)
        selected.set()
        await release.wait()
        return rows

    monkeypatch.setattr(service, '_select_rows', delayed_select)
    pending = asyncio.create_task(service.get_from_service(read_key()))
    try:
        await asyncio.wait_for(selected.wait(), 2)
        async with engine.begin() as connection:
            await connection.execute(AsyncLabelsModel.__table__.delete())
        now[0] = fill_time
    finally:
        release.set()
        result = await pending
    assert set(result.labels) == {'spam'}
    assert len(selects) == 1
    if fill_time < 60:
        assert await cache.get_rows(URI) is not None
    else:
        assert await cache.get_rows(URI) is None
    now[0] = max(60.0, fill_time)
    assert not (await service.get_from_service(read_key())).labels
    assert len(selects) == 2


@pytest.mark.asyncio
async def test_generation_acquisition_consumes_freshness_budget(
    labels_db, fake_async_cache, monkeypatch
) -> None:
    engine, _ = labels_db
    now = [0.0]
    fake_async_cache._now = lambda: now[0]
    cache = LabelCache(fake_async_cache, 60)
    service = make_service(engine, cache)
    original_acquire = cache.acquire_generation

    async def delayed_acquire(uri: str) -> bytes | None:
        token = await original_acquire(uri)
        now[0] = 60.0
        return token

    monkeypatch.setattr(cache, 'acquire_generation', delayed_acquire)
    assert set((await service.get_from_service(read_key())).labels) == {'spam'}
    assert await cache.get_rows(URI) is None


@pytest.mark.asyncio
async def test_out_of_order_fill_does_not_extend_older_snapshot_deadline(
    labels_db, fake_async_cache, monkeypatch
) -> None:
    engine, _ = labels_db
    now = [0.0]
    fake_async_cache._now = lambda: now[0]
    cache = LabelCache(fake_async_cache, 60)
    service = make_service(engine, cache)
    selected = asyncio.Event()
    release = asyncio.Event()
    original_select = service._select_rows

    async def delayed_first_select(uri):
        rows = await original_select(uri)
        if not selected.is_set():
            selected.set()
            await release.wait()
        return rows

    monkeypatch.setattr(service, '_select_rows', delayed_first_select)
    older = asyncio.create_task(service.get_from_service(read_key()))
    try:
        await asyncio.wait_for(selected.wait(), 2)
        async with engine.begin() as connection:
            await connection.execute(AsyncLabelsModel.__table__.delete())
        now[0] = 10.0
        assert not (await service.get_from_service(read_key())).labels
        now[0] = 20.0
    finally:
        release.set()
        await older
    now[0] = 60.0
    assert not (await service.get_from_service(read_key())).labels
