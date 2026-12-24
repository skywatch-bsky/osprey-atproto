"""Property checks for label activity and source attribution."""

from collections.abc import Iterator  # noqa: TC003  # annotation runtime-resolved (get_type_hints)
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

from hypothesis import example, given
from hypothesis import strategies as st
from osprey.worker.lib.osprey_shared.labels import LabelStatus
from services.label_state import row_is_active, row_to_label_state

NOW = datetime(2025, 1, 1, tzinfo=UTC)


OPERATIONS = st.lists(
    st.tuples(
        st.booleans(),
        st.integers(0, 1),
        st.integers(0, 1),
        st.sampled_from(('spam', 'tag')),
        st.sampled_from((None, -1, 0, 1)),
    ),
    max_size=10,
)
URIS = ('did:plc:a', 'at://did:plc:a/app.bsky.feed.post/x', 'did:plc:missing')
SOURCES = ('did:plc:trusted', 'did:plc:other')


@given(offset=st.one_of(st.none(), st.integers(-86400, 86400)), naive=st.booleans())
@example(offset=0, naive=True)
@example(offset=0, naive=False)
@example(offset=None, naive=False)
def test_activity_has_strict_expiration_boundary(offset: int | None, naive: bool) -> None:
    exp = None if offset is None else NOW + timedelta(seconds=offset)
    if exp is not None and naive:
        exp = exp.replace(tzinfo=None)
    assert row_is_active(exp, NOW) == (offset is None or offset > 0)


@given(src=st.text(max_size=30), cts=st.one_of(st.none(), st.datetimes(timezones=st.just(UTC))))
def test_row_translation_preserves_source_and_creation_time(src: str, cts: datetime | None) -> None:
    before = datetime.now(UTC)
    state = row_to_label_state(SimpleNamespace(src=src, cts=cts))
    after = datetime.now(UTC)
    assert state.status == LabelStatus.ADDED
    assert set(state.reasons) == {'label-consumer'}
    reason = state.reasons['label-consumer']
    assert reason.description == f'from labeler {src}'
    if cts is None:
        assert before <= reason.created_at <= after
    else:
        assert reason.created_at == cts


@given(
    operations=OPERATIONS,
    trusted=st.lists(st.sampled_from(SOURCES), min_size=1, unique=True),
    keys=st.lists(st.integers(0, 2), max_size=6),
    encoded=st.booleans(),
)
@example(operations=[], trusted=[SOURCES[0]], keys=[], encoded=False)
@example(
    operations=[(True, 0, 0, 'spam', None), (False, 0, 0, 'spam', None), (True, 0, 0, 'spam', 1)],
    trusted=[SOURCES[0]],
    keys=[0, 0, 2],
    encoded=True,
)
def test_read_and_batch_paths_follow_row_history(
    operations: list[tuple[bool, int, int, str, int | None]],
    trusted: list[str],
    keys: list[int],
    encoded: bool,
) -> None:
    import asyncio

    asyncio.run(_check_history(operations, trusted, keys, encoded))


async def _check_history(
    operations: list[tuple[bool, int, int, str, int | None]],
    trusted: list[str],
    keys: list[int],
    encoded: bool,
) -> None:
    import json
    from contextlib import contextmanager
    from tempfile import TemporaryDirectory
    from unittest.mock import MagicMock
    from urllib.parse import quote

    from pytest import MonkeyPatch
    from services import local_db_labels_service as sync_module
    from services.async_local_db_labels_service import AsyncLocalDbLabelsService
    from services.local_db_labels_service import LabelsModel, LocalDbLabelsService
    from sqlalchemy import create_engine, delete
    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlalchemy.orm import Session

    class FrozenClock:
        @staticmethod
        def now(tz: Any = None) -> datetime:
            return NOW

    with TemporaryDirectory() as directory, MonkeyPatch.context() as patch:
        path = f'{directory}/labels.sqlite'
        engine = create_engine(f'sqlite:///{path}')
        async_engine = create_async_engine(f'sqlite+aiosqlite:///{path}')
        try:
            LabelsModel.__table__.create(engine)
            config = MagicMock()
            config.get_str_list.side_effect = TypeError('expected a list, got a string')
            config.get_str.side_effect = lambda key, default=None: {
                'LABEL_VALUE_SOURCE_DIDS': json.dumps(trusted),
                'OSPREY_BLUESKY_LABELER_DID': SOURCES[0],
            }.get(key, default)
            config.get_int.return_value = 0
            patch.setattr(sync_module, 'OzoneClient', MagicMock())
            sync = LocalDbLabelsService(config)
            asynchronous = AsyncLocalDbLabelsService(config, engine=async_engine)

            @contextmanager
            def scoped_session(**kwargs: Any) -> Iterator[Session]:
                with Session(engine) as session:
                    yield session

            patch.setattr(sync_module, 'scoped_session', scoped_session)
            patch.setattr(sync_module, 'datetime', FrozenClock)
            patch.setattr('services.async_local_db_labels_service.datetime', FrozenClock)
            model = {}
            entities = [
                SimpleNamespace(id=quote(URIS[key], safe='') if encoded else URIS[key]) for key in keys
            ]
            for operation in [None, *operations]:
                if operation is not None:
                    put, src, uri, val, expiry = operation
                    row_key = (SOURCES[src], URIS[uri], val)
                    with Session(engine) as session:
                        session.execute(
                            delete(LabelsModel).where(
                                LabelsModel.src == row_key[0],
                                LabelsModel.uri == row_key[1],
                                LabelsModel.val == val,
                            )
                        )
                        if put:
                            session.add(
                                LabelsModel(
                                    src=row_key[0],
                                    uri=row_key[1],
                                    val=val,
                                    cts=NOW,
                                    exp=None if expiry is None else NOW + timedelta(seconds=expiry),
                                )
                            )
                        session.commit()
                    if put:
                        model[row_key] = expiry
                    else:
                        model.pop(row_key, None)
                expected = [
                    {
                        val
                        for (src, uri, val), expiry in model.items()
                        if src in trusted and uri == URIS[key] and (expiry is None or expiry > 0)
                    }
                    for key in keys
                ]
                sync_single = [set(sync.read_labels(entity).labels) for entity in entities]
                async_keys = [(entity, None) for entity in entities]
                async_single = [
                    set((await asynchronous.get_from_service(key)).labels) for key in async_keys
                ]
                sync_batch = [set(result.unwrap().labels) for result in sync.batch_read_labels(entities)]
                async_batch = [
                    set(result.unwrap().labels)
                    for result in await asynchronous.batch_get_from_service(async_keys)
                ]
                assert sync_single == async_single == sync_batch == async_batch == expected
        finally:
            await async_engine.dispose()
            engine.dispose()
