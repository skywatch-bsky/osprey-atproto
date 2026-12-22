"""Tests for ``LocalDbLabelsService`` and ``AsyncLocalDbLabelsService``.

Run against an in-memory SQLite database patched into the sync module's
``scoped_session`` seam — never live Postgres (the pre-#45 autouse fixture
needed a real ``osprey_db`` and was the red baseline documented in the issue
plan's Phase 0.3). The PostgreSQL upsert construct
(``on_conflict_do_update``) compiles and executes on SQLite, and the activity
filter compares against a Python-side datetime, so the production queries run
unchanged. The async service is covered against SQLite through its injected
engine; the three ``read_modify_write_labels_atomically`` cases exercise the
retained sync service over the same database.
"""

from __future__ import absolute_import

import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Iterator, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
import services.async_local_db_labels_service as async_ldb
import services.local_db_labels_service as ldb
from osprey.engine.language_types.entities import EntityT
from osprey.worker.lib.config import Config
from osprey.worker.lib.osprey_shared.labels import EntityLabels, LabelStatus
from services.async_local_db_labels_service import AsyncLabelsModel, AsyncLocalDbLabelsService
from services.label_cache import LabelCache
from services.local_db_labels_service import LabelsModel, LocalDbLabelsService
from sqlalchemy import create_engine, select
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.orm import Session, sessionmaker

_LABELER_DID = 'did:plc:e4elbtctnfqocyfcml6h2lf7'


@pytest.fixture
def sqlite_engine():
    engine = create_engine('sqlite://')
    # LabelsModel shares the worker-wide Model metadata (which carries SQLite-
    # incompatible columns elsewhere); create only the labels table.
    LabelsModel.__table__.create(engine)
    yield engine
    engine.dispose()


@pytest.fixture
def sqlite_session(sqlite_engine) -> Iterator[Session]:
    """Direct handle for seeding/asserting rows around service calls."""
    factory = sessionmaker(bind=sqlite_engine)
    session = factory()
    yield session
    session.close()


@pytest.fixture(autouse=True)
def patch_scoped_session(sqlite_session: Session, monkeypatch) -> None:
    """Route the service's scoped_session reads/writes to the SQLite session."""

    @ldb.contextmanager
    def _fake_scoped_session(commit: bool = False, database: str = 'osprey_db'):
        yield sqlite_session
        if commit:
            sqlite_session.commit()

    monkeypatch.setattr(ldb, 'scoped_session', _fake_scoped_session)
    # Stub the Ozone client: constructing the real one would require Bluesky
    # credentials and (with them) network I/O at __init__ time. The service
    # only uses it for Ozone side effects inside the atomic RMW, which a
    # MagicMock records fine.
    monkeypatch.setattr(ldb, 'OzoneClient', MagicMock())


@pytest.fixture
def mock_config() -> Config:
    config = MagicMock(spec=Config)
    config.get_str_list.side_effect = TypeError('expected a list, got a string')
    config.get_str = MagicMock(
        side_effect=lambda key, default=None: {
            'LABEL_VALUE_SOURCE_DIDS': f'["{_LABELER_DID}"]',
            'OSPREY_BLUESKY_LABELER_DID': _LABELER_DID,
        }.get(key, default)
    )
    config.get_int.side_effect = lambda key, default=0: default
    return config


@pytest.fixture
def labels_service(mock_config: Config) -> LocalDbLabelsService:
    # initialize() is skipped: it registers a CONFIG callback that binds a
    # live engine; the SQLite session is injected by patch_scoped_session.
    return LocalDbLabelsService(config=mock_config)


class MockEntity:
    """Duck-typed stand-in for ``EntityT``: the services only read ``.id``."""

    def __init__(self, entity_id: str) -> None:
        self.id = entity_id


def _entity(entity_id: str) -> Any:
    """Cast the duck-typed entity to ``EntityT[Any]`` for typed call sites."""

    return cast('EntityT[Any]', MockEntity(entity_id))


def _seed(session: Session, uri: str, val: str, *, src: str = _LABELER_DID, exp: Any = None) -> None:
    session.add(LabelsModel(src=src, uri=uri, val=val, cts=datetime.now(timezone.utc), exp=exp))
    session.commit()


def _query(session: Session, uri: str, val: str) -> LabelsModel | None:
    return session.scalars(select(LabelsModel).where(LabelsModel.uri == uri, LabelsModel.val == val)).first()


def _empty_trust_config() -> Config:
    """Config that resolves no trust source: no array, no emitter, and an
    invalid FALLBACK_LABELER_DID — the services must then trust nothing."""
    config = MagicMock(spec=Config)
    config.get_str_list.side_effect = TypeError('expected a list, got a string')
    config.get_str = MagicMock(
        side_effect=lambda key, default=None: {'FALLBACK_LABELER_DID': 'not-a-did'}.get(key, default)
    )
    config.get_int.side_effect = lambda key, default=0: default
    return config


def test_ac4_1_active_labels_are_found(sqlite_session: Session, labels_service: LocalDbLabelsService) -> None:
    """AC4.1: labels present in the local table read back with ADDED status."""
    uri = 'did:plc:testuser1'
    _seed(sqlite_session, uri, 'spam')
    _seed(sqlite_session, uri, 'nsfw')

    result = labels_service.read_labels(_entity(uri))

    assert isinstance(result, EntityLabels)
    assert set(result.labels) == {'spam', 'nsfw'}
    assert result.labels['spam'].status == LabelStatus.ADDED
    assert result.labels['nsfw'].status == LabelStatus.ADDED


def test_ac4_2_expired_labels_are_excluded(sqlite_session: Session, labels_service: LocalDbLabelsService) -> None:
    """AC4.2: labels with exp in the past are excluded."""
    uri = 'did:plc:testuser2'
    _seed(sqlite_session, uri, 'expired-label', exp=datetime.now(timezone.utc) - timedelta(hours=1))

    result = labels_service.read_labels(_entity(uri))

    assert isinstance(result, EntityLabels)
    assert len(result.labels) == 0


def test_ac4_3_deleted_labels_not_found(sqlite_session: Session, labels_service: LocalDbLabelsService) -> None:
    """AC4.3: negated (deleted) labels stop being returned."""
    uri = 'did:plc:testuser3'
    _seed(sqlite_session, uri, 'spam')

    assert 'spam' in labels_service.read_labels(_entity(uri)).labels

    sqlite_session.query(LabelsModel).filter(LabelsModel.uri == uri, LabelsModel.val == 'spam').delete()
    sqlite_session.commit()

    assert len(labels_service.read_labels(_entity(uri)).labels) == 0


def test_no_labels_returns_empty_entity_labels(labels_service: LocalDbLabelsService) -> None:
    result = labels_service.read_labels(_entity('did:plc:testuser_empty'))

    assert isinstance(result, EntityLabels)
    assert len(result.labels) == 0


def test_filters_by_labeler_did(sqlite_session: Session, labels_service: LocalDbLabelsService) -> None:
    uri = 'did:plc:testuser_filter'
    _seed(sqlite_session, uri, 'allowed')
    _seed(sqlite_session, uri, 'untrusted', src='did:plc:untrusted')

    result = labels_service.read_labels(_entity(uri))

    assert set(result.labels) == {'allowed'}


def test_sync_trusted_union_survives_ozone_initialization_failure(mock_config, sqlite_session, monkeypatch) -> None:
    mock_config.get_str.side_effect = lambda key, default='': {
        'LABEL_VALUE_SOURCE_DIDS': f'["{_LABELER_DID}","did:plc:second"]',
        'OSPREY_BLUESKY_LABELER_DID': _LABELER_DID,
    }.get(key, default)
    client = MagicMock()
    client.get_instance.side_effect = RuntimeError('ozone unavailable')
    monkeypatch.setattr(ldb, 'OzoneClient', client)
    service = LocalDbLabelsService(mock_config)
    _seed(sqlite_session, 'did:plc:syncunion', 'first')
    _seed(sqlite_session, 'did:plc:syncunion', 'second', src='did:plc:second')
    _seed(sqlite_session, 'did:plc:syncunion', 'untrusted', src='did:plc:other')
    assert set(service.read_labels(_entity('did:plc:syncunion')).labels) == {'first', 'second'}


def test_empty_trust_never_reads_back_populated_rows(sqlite_session: Session) -> None:
    """With no configured trust source the sync reads stay empty even though
    the table holds rows — including rows from the former built-in fallback
    DID: the hardcoded fallback is gone and empty trust is never wildcard."""
    service = LocalDbLabelsService(_empty_trust_config())
    uri = 'did:plc:unconfigured'
    _seed(sqlite_session, uri, 'spam', src=_LABELER_DID)
    _seed(sqlite_session, uri, 'other', src='did:plc:other')

    assert len(service.read_labels(_entity(uri)).labels) == 0

    batch = service.batch_read_labels([_entity(uri)])
    assert batch[0].is_ok()
    assert len(batch[0].unwrap().labels) == 0


def test_future_expiration_labels_are_included(sqlite_session: Session, labels_service: LocalDbLabelsService) -> None:
    uri = 'did:plc:testuser_future'
    _seed(sqlite_session, uri, 'future-expiring', exp=datetime.now(timezone.utc) + timedelta(hours=1))

    result = labels_service.read_labels(_entity(uri))

    assert result.labels['future-expiring'].status == LabelStatus.ADDED


def test_null_expiration_labels_are_included(sqlite_session: Session, labels_service: LocalDbLabelsService) -> None:
    uri = 'did:plc:testuser_null_exp'
    _seed(sqlite_session, uri, 'no-expiry', exp=None)

    result = labels_service.read_labels(_entity(uri))

    assert result.labels['no-expiry'].status == LabelStatus.ADDED


def test_read_modify_write_labels_atomically_add_label(
    sqlite_session: Session, labels_service: LocalDbLabelsService
) -> None:
    uri = 'did:plc:testuser_atomic_add'

    with labels_service.read_modify_write_labels_atomically(_entity(uri)) as labels:
        assert len(labels.labels) == 0
        labels.labels['new-label'] = MagicMock()

    persisted = _query(sqlite_session, uri, 'new-label')
    assert persisted is not None
    assert (persisted.src, persisted.uri, persisted.val) == (_LABELER_DID, uri, 'new-label')


def test_read_modify_write_labels_atomically_remove_label(
    sqlite_session: Session, labels_service: LocalDbLabelsService
) -> None:
    uri = 'did:plc:testuser_atomic_remove'
    _seed(sqlite_session, uri, 'to-remove')

    with labels_service.read_modify_write_labels_atomically(_entity(uri)) as labels:
        assert 'to-remove' in labels.labels
        del labels.labels['to-remove']

    assert _query(sqlite_session, uri, 'to-remove') is None


def test_read_modify_write_labels_atomically_mutation_persists(
    sqlite_session: Session, labels_service: LocalDbLabelsService
) -> None:
    uri = 'did:plc:testuser_atomic_complex'
    _seed(sqlite_session, uri, 'keep-this')
    _seed(sqlite_session, uri, 'delete-this')

    with labels_service.read_modify_write_labels_atomically(_entity(uri)) as labels:
        assert set(labels.labels) == {'keep-this', 'delete-this'}
        del labels.labels['delete-this']
        labels.labels['add-this'] = MagicMock()

    assert _query(sqlite_session, uri, 'keep-this') is not None
    assert _query(sqlite_session, uri, 'delete-this') is None
    assert _query(sqlite_session, uri, 'add-this') is not None


# ---------------------------------------------------------------------------
# Async service (SQLite engine injected; mirrors the sync read semantics)
# ---------------------------------------------------------------------------


@pytest.fixture
async def async_engine():
    engine = create_async_engine('sqlite+aiosqlite://')
    async with engine.begin() as conn:
        await conn.run_sync(AsyncLabelsModel.__table__.create)
    yield engine
    await engine.dispose()


@pytest.fixture
async def async_service(mock_config: Config, async_engine) -> AsyncLocalDbLabelsService:
    return AsyncLocalDbLabelsService(config=mock_config, engine=async_engine)


async def _async_seed(engine, uri: str, val: str, *, src: str = _LABELER_DID, exp: Any = None) -> None:
    async with engine.begin() as conn:
        # AsyncLabelsModel shares the labels table schema with the sync model;
        # seed through the async model's table.
        await conn.execute(
            AsyncLabelsModel.__table__.insert().values(
                src=src, uri=uri, val=val, cts=datetime.now(timezone.utc), exp=exp
            )
        )


async def test_async_service_reads_active_labels(async_service: AsyncLocalDbLabelsService, async_engine) -> None:
    await _async_seed(async_engine, 'did:plc:asyncuser', 'spam')

    labels = await async_service.get_from_service((_entity('did:plc:asyncuser'), None))

    assert set(labels.labels) == {'spam'}
    assert labels.labels['spam'].status == LabelStatus.ADDED


async def test_async_service_excludes_expired_and_untrusted(
    async_service: AsyncLocalDbLabelsService, async_engine
) -> None:
    await _async_seed(
        async_engine, 'did:plc:asyncuser2', 'expired', exp=datetime.now(timezone.utc) - timedelta(hours=1)
    )
    await _async_seed(async_engine, 'did:plc:asyncuser2', 'untrusted', src='did:plc:untrusted')
    await _async_seed(async_engine, 'did:plc:asyncuser2', 'live')

    labels = await async_service.get_from_service((_entity('did:plc:asyncuser2'), None))

    assert set(labels.labels) == {'live'}


async def test_async_service_empty_read(async_service: AsyncLocalDbLabelsService) -> None:
    labels = await async_service.get_from_service((_entity('did:plc:asyncnever'), None))
    assert isinstance(labels, EntityLabels)
    assert len(labels.labels) == 0


async def test_async_service_batch_read_labels(async_service: AsyncLocalDbLabelsService, async_engine) -> None:
    await _async_seed(async_engine, 'did:plc:batch1', 'spam')
    await _async_seed(async_engine, 'did:plc:batch2', 'nsfw')

    results = await async_service.batch_get_from_service(
        [(_entity('did:plc:batch1'), None), (_entity('did:plc:batch2'), None), (_entity('did:plc:batch3'), None)]
    )

    assert len(results) == 3
    assert all(r.is_ok() for r in results)
    assert set(results[0].unwrap().labels) == {'spam'}
    assert set(results[1].unwrap().labels) == {'nsfw'}
    assert set(results[2].unwrap().labels) == set()


async def test_async_service_handle_read_error_fails_open(async_service, caplog) -> None:
    class _Boom:
        id = 'did:plc:boom'

    labels = async_service.handle_read_error((_Boom(), None), RuntimeError('db down'))
    assert isinstance(labels, EntityLabels)
    assert len(labels.labels) == 0


async def test_async_service_cache_ttl_is_none(async_service: AsyncLocalDbLabelsService) -> None:
    assert async_service.cache_ttl() is None


async def test_async_write_through_label_upserts(async_service: AsyncLocalDbLabelsService, async_engine) -> None:
    now = datetime.now(timezone.utc)
    await async_service.write_through_label(
        src=_LABELER_DID, uri='did:plc:wt', val='spam', cid='bafy', cts=now, exp=None
    )
    later = now + timedelta(minutes=1)
    await async_service.write_through_label(
        src=_LABELER_DID, uri='did:plc:wt', val='spam', cid='bafy2', cts=later, exp=None
    )

    async with async_engine.connect() as conn:
        result = await conn.exec_driver_sql('SELECT src, uri, val, cid FROM labels')
        rows = result.fetchall()

    assert len(rows) == 1
    assert rows[0][3] == 'bafy2'


_SECOND_LABELER = 'did:plc:second'


@pytest.fixture
async def cached_service(mock_config, async_engine, fake_async_cache) -> AsyncLocalDbLabelsService:
    return AsyncLocalDbLabelsService(mock_config, async_engine, LabelCache(fake_async_cache, 60))


async def test_shared_cache_filters_each_services_trust_set(
    cached_service, mock_config, async_engine, fake_async_cache, monkeypatch
) -> None:
    uri = 'did:plc:shared'
    await _async_seed(async_engine, uri, 'first')
    await _async_seed(async_engine, uri, 'second', src=_SECOND_LABELER)
    assert set((await cached_service.get_from_service((_entity(uri), None))).labels) == {'first'}

    mock_config.get_str.side_effect = lambda key, default='': {
        'LABEL_VALUE_SOURCE_DIDS': f'["{_SECOND_LABELER}"]',
    }.get(key, default)
    other = AsyncLocalDbLabelsService(mock_config, async_engine, LabelCache(fake_async_cache, 60))
    select_rows = AsyncMock(side_effect=AssertionError('expected a shared cache hit'))
    monkeypatch.setattr(other, '_select_rows', select_rows)
    assert set((await other.get_from_service((_entity(uri), None))).labels) == {'second'}
    select_rows.assert_not_awaited()


async def test_async_empty_trust_ignores_populated_cache_and_db(async_engine, fake_async_cache, monkeypatch) -> None:
    """No configured trust source: rows present in both the cache and the
    database stay unread. The populated cache serves the read without SQL and
    the trust filter drops every row — the former built-in fallback DID is no
    longer implicitly trusted — and an explicit untrusted DID skips reads."""
    uri = 'did:plc:unconfigured-cache'
    await _async_seed(async_engine, uri, 'spam', src=_LABELER_DID)
    await _async_seed(async_engine, uri, 'other', src='did:plc:other')

    cache = LabelCache(fake_async_cache, 60)
    rows_key = cache._keys(uri)[1]
    payload = json.dumps(
        {
            'v': 1,
            'rows': [
                {
                    'src': _LABELER_DID,
                    'val': 'spam',
                    'cid': 'bafyexample',
                    'cts': '2026-01-01T00:00:00',
                    'exp': None,
                }
            ],
        }
    ).encode()
    await fake_async_cache.set_raw(rows_key, payload, 60)

    service = AsyncLocalDbLabelsService(_empty_trust_config(), async_engine, cache)
    select_rows = AsyncMock(side_effect=AssertionError('populated cache must serve the read without SQL'))
    monkeypatch.setattr(service, '_select_rows', select_rows)

    assert not (await service.get_from_service((_entity(uri), None))).labels
    assert await cache.get_rows(uri) is not None
    select_rows.assert_not_awaited()

    assert not (await service.get_from_service((_entity(uri), _LABELER_DID))).labels

    # Cache miss now: the same empty trust reads the populated database and
    # still returns nothing, in single and batch reads.
    await fake_async_cache.delete(rows_key)
    db_service = AsyncLocalDbLabelsService(_empty_trust_config(), async_engine, cache)
    assert not (await db_service.get_from_service((_entity(uri), None))).labels
    results = await db_service.batch_get_from_service([(_entity(uri), None), (_entity(uri), 'did:plc:untrusted')])
    assert results[0].is_ok() and not results[0].unwrap().labels
    assert results[1].is_ok() and not results[1].unwrap().labels


async def test_batch_scopes_sources_and_reads_each_uri_once(async_service, async_engine, monkeypatch) -> None:
    async_service._labeler_dids.append(_SECOND_LABELER)
    uri = 'did:plc:scoped'
    await _async_seed(async_engine, uri, 'first')
    await _async_seed(async_engine, uri, 'second', src=_SECOND_LABELER)
    select_rows = AsyncMock(wraps=async_service._select_rows)
    monkeypatch.setattr(async_service, '_select_rows', select_rows)
    results = await async_service.batch_get_from_service(
        [
            (_entity(uri), None),
            (_entity(uri), _LABELER_DID),
            (_entity(uri), _SECOND_LABELER),
            (_entity(uri), 'did:plc:untrusted'),
        ]
    )
    assert [set(result.unwrap().labels) for result in results] == [
        {'first', 'second'},
        {'first'},
        {'second'},
        set(),
    ]
    select_rows.assert_awaited_once_with(uri)


@pytest.fixture
def service_warning_log(monkeypatch, caplog) -> None:
    logger = logging.Logger('label-service-test', level=logging.WARNING)
    logger.addHandler(caplog.handler)
    monkeypatch.setattr(async_ldb, 'logger', logger)


async def test_untrusted_labeler_skips_all_reads(async_service, monkeypatch, caplog, service_warning_log) -> None:
    monkeypatch.setattr(async_ldb, '_WARNED_UNTRUSTED_LABELERS', set())
    select_rows = AsyncMock(side_effect=AssertionError('untrusted source must not read'))
    monkeypatch.setattr(async_service, '_read_rows', select_rows)
    for _ in range(2):
        assert not (await async_service.get_from_service((_entity('did:plc:x'), 'did:plc:rejected-once'))).labels
    select_rows.assert_not_awaited()
    assert caplog.text.count('Ignoring untrusted labeler DID: did:plc:rejected-once') == 1


async def test_tokenless_generation_reads_without_fill(async_service, async_engine) -> None:
    await _async_seed(async_engine, 'did:plc:tokenless', 'live')
    cache = MagicMock()
    cache.enabled.return_value = True
    cache.get_rows = AsyncMock(return_value=None)
    cache.acquire_generation = AsyncMock(return_value=None)
    cache.read_deadline = AsyncMock(return_value=None)
    cache.fill = AsyncMock()
    async_service._cache = cache
    assert set((await async_service.get_from_service((_entity('did:plc:tokenless'), None))).labels) == {'live'}
    cache.fill.assert_not_awaited()


async def test_cached_empty_read_is_invalidated_by_write_and_delete(cached_service, async_engine) -> None:
    uri = 'did:plc:ownwrite'
    key = (_entity(uri), None)
    assert not (await cached_service.get_from_service(key)).labels
    await cached_service.write_through_label(
        src=_LABELER_DID, uri=uri, val='spam', cid=None, cts=datetime.now(timezone.utc), exp=None
    )
    assert set((await cached_service.get_from_service(key)).labels) == {'spam'}
    await cached_service.delete_label(src=_LABELER_DID, uri=uri, val='spam')
    assert not (await cached_service.get_from_service(key)).labels


async def test_cache_invalidation_failure_does_not_rollback_write(
    async_service, async_engine, caplog, service_warning_log
) -> None:
    cache = MagicMock()
    cache.invalidate = AsyncMock(side_effect=RuntimeError('redis unavailable'))
    async_service._cache = cache
    await async_service.write_through_label(
        src=_LABELER_DID,
        uri='did:plc:redisdown',
        val='spam',
        cid=None,
        cts=datetime.now(timezone.utc),
        exp=None,
    )
    assert [row.val for row in await async_service._select_rows('did:plc:redisdown')] == ['spam']
    assert 'TTL backstop' in caplog.text


async def test_delete_only_removes_emitting_source(cached_service, async_engine) -> None:
    uri = 'did:plc:collision'
    cached_service._labeler_dids.append(_SECOND_LABELER)
    await _async_seed(async_engine, uri, 'spam')
    await _async_seed(async_engine, uri, 'spam', src=_SECOND_LABELER)
    await cached_service.get_from_service((_entity(uri), None))
    await cached_service.delete_label(src=_LABELER_DID, uri=uri, val='spam')
    assert set((await cached_service.get_from_service((_entity(uri), None))).labels) == {'spam'}
    assert not (await cached_service.get_from_service((_entity(uri), _LABELER_DID))).labels


async def test_batch_sql_errors_are_per_uri(async_service, monkeypatch) -> None:
    select_rows = AsyncMock(side_effect=RuntimeError('sql unavailable'))
    monkeypatch.setattr(async_service, '_select_rows', select_rows)
    results = await async_service.batch_get_from_service(
        [
            (_entity('did:plc:sqlerror'), None),
            (_entity('did:plc:sqlerror'), _LABELER_DID),
            (_entity('did:plc:sqlerror'), 'did:plc:untrusted'),
        ]
    )
    assert results[0].is_err() and results[1].is_err()
    assert not results[2].unwrap().labels
    select_rows.assert_awaited_once()


async def test_cached_expiry_is_rechecked_on_each_read(cached_service, async_engine, monkeypatch) -> None:
    now = datetime.now(timezone.utc)
    uri = 'did:plc:expiresincache'
    await _async_seed(async_engine, uri, 'temporary', exp=now + timedelta(minutes=1))
    assert set((await cached_service.get_from_service((_entity(uri), None))).labels) == {'temporary'}

    class LaterDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now + timedelta(minutes=2)

    monkeypatch.setattr(async_ldb, 'datetime', LaterDatetime)
    select_rows = AsyncMock(side_effect=AssertionError('expected cached rows'))
    monkeypatch.setattr(cached_service, '_select_rows', select_rows)
    assert not (await cached_service.get_from_service((_entity(uri), None))).labels
    select_rows.assert_not_awaited()


async def test_disabled_cache_reads_database_every_time(
    mock_config, async_engine, fake_async_cache, monkeypatch
) -> None:
    service = AsyncLocalDbLabelsService(mock_config, async_engine, LabelCache(fake_async_cache, 0))
    select_rows = AsyncMock(wraps=service._select_rows)
    monkeypatch.setattr(service, '_select_rows', select_rows)
    for _ in range(2):
        assert not (await service.get_from_service((_entity('did:plc:disabled'), None))).labels
    assert select_rows.await_count == 2


async def test_stale_select_cannot_refill_after_completed_write(
    cached_service, mock_config, async_engine, fake_async_cache, monkeypatch
) -> None:
    uri = 'did:plc:interleaved'
    selected = asyncio.Event()
    resume = asyncio.Event()
    original_select = cached_service._select_rows

    async def paused_select(uri: str):
        rows = await original_select(uri)
        selected.set()
        await resume.wait()
        return rows

    monkeypatch.setattr(cached_service, '_select_rows', paused_select)
    reader = asyncio.create_task(cached_service.get_from_service((_entity(uri), None)))
    try:
        await asyncio.wait_for(selected.wait(), timeout=2)
        writer = AsyncLocalDbLabelsService(mock_config, async_engine, LabelCache(fake_async_cache, 60))
        await writer.write_through_label(
            src=_LABELER_DID, uri=uri, val='new', cid=None, cts=datetime.now(timezone.utc), exp=None
        )
        resume.set()
        assert not (await asyncio.wait_for(reader, timeout=2)).labels
        assert set((await writer.get_from_service((_entity(uri), None))).labels) == {'new'}
    finally:
        resume.set()
        if not reader.done():
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)
