# pattern: Imperative Shell
"""Async labels service for the async runtime (issue #45).

``AsyncLocalDbLabelsService`` reads the same flat ``labels`` table the sync
``LocalDbLabelsService`` reads, but through SQLAlchemy 1.4's ``asyncio``
extension on an asyncpg engine. It deliberately lives in its own module and
must NEVER import ``osprey.worker.lib.storage.postgres``: that module owns the
sync psycopg2 session machinery, and importing it on the async path would mix
the blocking driver into the event loop's process. The import-closure audit
(the import-closure audit test) is the gate.

Wiring: the async ``HasLabel`` (upstream's native-async shadow of the engine
stdlib class) receives this service through ``register_udf_helpers`` — there
is no ``register_labels_service_or_provider`` hook in the async group.
``cache_ttl()`` returns ``None`` to retain accessor values for the execution context. A shared Redis
read-through cache bounds freshness across reads and execution contexts;
own writes invalidate it after commit. ``handle_read_error`` fails open with
empty ``EntityLabels``.

``read_modify_write_labels_atomically`` stays sync-only: the async worker has
no labels-provider hook that would exercise it.
"""

from datetime import datetime, timezone
from typing import Any, Sequence
from urllib.parse import unquote

from osprey.async_worker.lib.external_service import AsyncExternalService
from osprey.engine.language_types.entities import EntityT
from osprey.worker.lib.config import Config
from osprey.worker.lib.osprey_shared.labels import EntityLabels
from osprey.worker.lib.osprey_shared.logging import get_logger
from result import Err, Ok, Result
from services.label_cache import CachedLabelRow, LabelCache
from services.label_sources import resolve_labeler_dids
from services.label_state import row_is_active as _row_is_active
from services.label_state import row_to_label_state
from shared.cache import async_cache_client
from sqlalchemy import Column, DateTime, String, delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine
from sqlalchemy.orm import declarative_base, sessionmaker

logger = get_logger(__name__)

_ASYNC_BASE = declarative_base()


class AsyncLabelsModel(_ASYNC_BASE):  # type: ignore[misc, valid-type]  # sqlalchemy 1.4 declarative_base returns an untyped dynamic class
    """Plugin-local model of the label-consumer ``labels`` table.

    Same schema as the sync ``LabelsModel``: composite PK ``(src, uri, val)``
    plus ``cid``/``cts``/``exp``. Declared on its own metadata so the async
    module never touches the sync storage module's model registry.
    """

    __tablename__ = 'labels'

    src = Column(String, primary_key=True)
    uri = Column(String, primary_key=True)
    val = Column(String, primary_key=True)
    cid = Column(String, nullable=True)
    cts = Column(DateTime(timezone=True), nullable=True)
    exp = Column(DateTime(timezone=True), nullable=True)


def osprey_db_async_connstr(config: Config) -> str:
    """Resolve the ``osprey_db`` connection string to an asyncpg URL.

    Parses the same ``POSTGRES_HOSTS`` JSON the worker's storage layer uses;
    raises when the database key is absent so misconfiguration fails loudly at
    initialization instead of surfacing as per-event read errors.
    """
    hosts = config['POSTGRES_HOSTS']
    connstr = hosts.get('osprey_db')
    if not connstr:
        raise Exception('Database osprey_db was not specified in the config!')
    return connstr.replace('postgresql://', 'postgresql+asyncpg://')


_WARNED_UNTRUSTED_LABELERS: set[str] = set()


class AsyncLocalDbLabelsService(AsyncExternalService[tuple[EntityT[Any], str | None], EntityLabels]):
    """Labels reads for the async ``HasLabel``, backed by the local table."""

    # One instance per process, registered by ``register_udf_helpers`` so the
    # async Ozone sink's write-through shares the engine with HasLabel reads.
    _async_instance: 'AsyncLocalDbLabelsService | None' = None

    @classmethod
    def set_async_instance(cls, service: 'AsyncLocalDbLabelsService') -> None:
        cls._async_instance = service

    @classmethod
    def get_async_instance(cls) -> 'AsyncLocalDbLabelsService | None':
        return cls._async_instance

    def __init__(
        self, config: Config, engine: AsyncEngine | None = None, label_cache: LabelCache | None = None
    ) -> None:
        self._database_name = 'osprey_db'
        # Engine injection is the test seam: production passes None and
        # ``initialize_from_config`` builds the asyncpg engine from POSTGRES_HOSTS.
        self._engine = engine
        self._session_factory: Any = self._build_factory(engine) if engine is not None else None

        self._labeler_dids = resolve_labeler_dids(config)
        self._labeler_did = config.get_str('OSPREY_BLUESKY_LABELER_DID', '')
        self._cache = (
            label_cache
            if label_cache is not None
            else LabelCache(async_cache_client, config.get_int('OSPREY_LABELS_CACHE_TTL_SECONDS', 60))
        )

    @staticmethod
    def _build_factory(engine: AsyncEngine) -> Any:
        # class_ overload with a bound engine: sqlalchemy-stubs (1.4) mistypes
        # the sessionmaker generic for AsyncSession; the runtime signature
        # accepts it (verified: suite runs green against this factory).
        return sessionmaker(  # type: ignore[no-matching-overload]
            bind=engine, class_=AsyncSession, expire_on_commit=False
        )

    def initialize_from_config(self, config: Config) -> None:
        """Build the asyncpg engine and session factory from ``POSTGRES_HOSTS``.

        ``create_async_engine`` connects lazily, so this is safe to call from
        the sync hookimpl before the event loop exists.
        """
        self._engine = create_async_engine(osprey_db_async_connstr(config))
        self._session_factory = self._build_factory(self._engine)
        logger.info('Initialized AsyncLocalDbLabelsService')

    def cache_ttl(self) -> None:
        # None retains each (entity, labeler) value for the execution context's lifetime.
        return None

    def handle_read_error(self, key: tuple[EntityT[Any], str | None], error: Exception) -> EntityLabels:
        # Fail-open: an unreadable labels table must not fail rule evaluation.
        logger.error(f'Failed to read labels for {key}: {error}')
        return EntityLabels()

    def labeler_is_trusted(self, labeler: str | None) -> bool:
        if labeler is None or labeler in self._labeler_dids:
            return True
        if labeler not in _WARNED_UNTRUSTED_LABELERS:
            _WARNED_UNTRUSTED_LABELERS.add(labeler)
            logger.warning(f'Ignoring untrusted labeler DID: {labeler}')
        return False

    async def _select_rows(self, uri: str) -> list[CachedLabelRow]:
        async with self._session_factory() as session:
            stmt = select(AsyncLabelsModel).where(AsyncLabelsModel.uri == uri)
            rows = (await session.scalars(stmt)).all()
            return [CachedLabelRow(src=row.src, val=row.val, cid=row.cid, cts=row.cts, exp=row.exp) for row in rows]

    async def _read_rows(self, uri: str) -> list[CachedLabelRow]:
        if not self._cache.enabled():
            return await self._select_rows(uri)
        rows = await self._cache.get_rows(uri)
        if rows is not None:
            return rows
        deadline = await self._cache.read_deadline(uri)
        generation = await self._cache.acquire_generation(uri)
        rows = await self._select_rows(uri)
        if generation is not None:
            await self._cache.fill(uri, rows, generation, deadline=deadline)
        return rows

    def _build_labels(self, rows: Sequence[CachedLabelRow], labeler: str | None) -> EntityLabels:
        allowed = set(self._labeler_dids) if labeler is None else {labeler}
        now = datetime.now(timezone.utc)
        return EntityLabels(
            labels={
                row.val: row_to_label_state(row)
                for row in sorted(rows, key=lambda row: row.src)
                if row.src in allowed and _row_is_active(row.exp, now)
            }
        )

    async def get_from_service(self, key: tuple[EntityT[Any], str | None]) -> EntityLabels:
        entity, labeler = key
        if not self.labeler_is_trusted(labeler):
            return EntityLabels()
        rows = await self._read_rows(unquote(str(entity.id)))
        return self._build_labels(rows, labeler)

    async def batch_get_from_service(
        self, keys: Sequence[tuple[EntityT[Any], str | None]]
    ) -> Sequence[Result[EntityLabels, Exception]]:
        rows_by_uri: dict[str, Result[list[CachedLabelRow], Exception]] = {}
        results: list[Result[EntityLabels, Exception]] = []
        for entity, labeler in keys:
            if not self.labeler_is_trusted(labeler):
                results.append(Ok(EntityLabels()))
                continue
            uri = unquote(str(entity.id))
            if uri not in rows_by_uri:
                try:
                    rows_by_uri[uri] = Ok(await self._read_rows(uri))
                except Exception as error:
                    rows_by_uri[uri] = Err(error)
            rows = rows_by_uri[uri]
            if rows.is_err():
                results.append(Err(rows.unwrap_err()))
            else:
                results.append(Ok(self._build_labels(rows.unwrap(), labeler)))
        return results

    async def _invalidate_cache(self, uri: str) -> None:
        try:
            await self._cache.invalidate(uri)
        except Exception as error:
            logger.warning(f'Failed to invalidate label cache; TTL backstop bounds stale reads: {error}')

    async def write_through_label(
        self,
        *,
        src: str,
        uri: str,
        val: str,
        cid: str | None,
        cts: datetime,
        exp: datetime | None,
    ) -> None:
        """Best-effort upsert used by the async Ozone sink's write-through.

        Upserts on the ``(src, uri, val)`` PK so a re-applied label refreshes
        ``cid``/``cts``/``exp`` instead of conflicting.
        """
        if self._engine is None:
            raise RuntimeError('AsyncLocalDbLabelsService is not initialized')

        stmt = insert(AsyncLabelsModel).values(src=src, uri=uri, val=val, cid=cid, cts=cts, exp=exp)
        stmt = stmt.on_conflict_do_update(
            index_elements=['src', 'uri', 'val'],
            set_={
                'cid': stmt.excluded.cid,
                'cts': stmt.excluded.cts,
                'exp': stmt.excluded.exp,
            },
        )
        async with self._engine.begin() as conn:
            await conn.execute(stmt)
        await self._invalidate_cache(uri)

    async def delete_label(self, *, src: str, uri: str, val: str) -> None:
        if self._engine is None:
            raise RuntimeError('AsyncLocalDbLabelsService is not initialized')
        async with self._engine.begin() as conn:
            stmt = delete(AsyncLabelsModel).where(
                AsyncLabelsModel.src == src,
                AsyncLabelsModel.uri == uri,
                AsyncLabelsModel.val == val,
            )
            await conn.execute(stmt)
        await self._invalidate_cache(uri)
