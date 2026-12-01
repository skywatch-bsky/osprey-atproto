from __future__ import absolute_import

from datetime import datetime, timedelta, timezone
from typing import Iterator
from unittest.mock import AsyncMock, MagicMock, patch

import output_sinks.ozone_label_sink as ozone_sink_mod
import pytest
from osprey.worker.lib.config import Config
from output_sinks.ozone_label_sink import OzoneLabelSink
from services.async_local_db_labels_service import AsyncLocalDbLabelsService
from services.local_db_labels_service import LabelsModel
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from udfs.atproto.label import AtprotoLabelEffect

_LABELER_DID = 'did:plc:e4elbtctnfqocyfcml6h2lf7'


@pytest.fixture
def sqlite_session() -> Iterator[Session]:
    """SQLite session backing the sync sink's write-through (no live Postgres:
    the pre-#45 autouse fixture needed a real osprey_db and was the documented
    red baseline)."""
    engine = create_engine('sqlite://')
    LabelsModel.__table__.create(engine)
    factory = sessionmaker(bind=engine)
    session = factory()
    yield session
    session.close()
    engine.dispose()


@pytest.fixture(autouse=True)
def patch_scoped_session(sqlite_session: Session, monkeypatch) -> None:
    from contextlib import contextmanager

    @contextmanager
    def _fake_scoped_session(commit: bool = False, database: str = 'osprey_db'):
        yield sqlite_session
        if commit:
            sqlite_session.commit()

    monkeypatch.setattr(ozone_sink_mod, 'scoped_session', _fake_scoped_session)
    # The async labels service must not hold a stale registered instance
    # across tests.
    monkeypatch.setattr(AsyncLocalDbLabelsService, '_async_instance', None)


@pytest.fixture
def mock_config() -> Config:
    """Mock Config object with labeler DID."""
    config = MagicMock(spec=Config)
    config.get_str = MagicMock(
        side_effect=lambda key, default=None: {
            'OSPREY_BLUESKY_LABELER_DID': 'did:plc:e4elbtctnfqocyfcml6h2lf7',
        }.get(key, default)
    )
    return config


@pytest.fixture
def mock_ozone_client() -> MagicMock:
    """Mock OzoneClient."""
    client = MagicMock()
    client.add_or_remove_label = MagicMock(return_value=None)
    return client


@pytest.fixture
def ozone_sink(mock_config: Config, mock_ozone_client: MagicMock) -> OzoneLabelSink:
    """OzoneLabelSink instance with mocked OzoneClient."""
    with patch('output_sinks.ozone_label_sink.OzoneClient') as MockOzoneClass:
        MockOzoneClass.get_instance = MagicMock(return_value=mock_ozone_client)
        sink = OzoneLabelSink(config=mock_config)
        sink._client = mock_ozone_client
        return sink


def test_ac5_1_labels_immediately_visible_after_write_through(
    sqlite_session: Session, ozone_sink: OzoneLabelSink
) -> None:
    """
    AC5.1: Labels applied by Osprey via OzoneLabelSink are immediately visible to HasLabel.

    Verify that after calling _apply_label() with a successful Ozone write,
    the label appears in the local labels table immediately.
    """
    # Create a test label effect
    test_entity = 'did:plc:test_write_through_ac5_1'
    test_label = 'spam'
    test_cid = 'bafy123test'
    test_comment = 'Test label for AC5.1'

    effect = AtprotoLabelEffect(
        entity=test_entity,
        label=test_label,
        comment=test_comment,
        cid=test_cid,
        expiration_in_hours=None,
    )

    # Call _apply_label
    ozone_sink._apply_label(action_id=1, effect=effect)

    # Verify the Ozone write succeeded
    ozone_sink._client.add_or_remove_label.assert_called_once_with(
        action_id=1,
        entity_id=test_entity,
        label=test_label,
        neg=False,
        comment=test_comment,
        expiration_in_hours=None,
        cid=test_cid,
    )

    # Query the labels table to verify the write-through
    rows = (
        sqlite_session.query(LabelsModel)
        .filter(
            LabelsModel.uri == test_entity,
            LabelsModel.val == test_label,
        )
        .all()
    )

    # Assert the label exists
    assert len(rows) == 1, f'Expected 1 label row, got {len(rows)}'
    row = rows[0]
    assert row.uri == test_entity
    assert row.val == test_label
    assert row.cid == test_cid
    assert row.cts is not None
    assert isinstance(row.cts, datetime)


def test_ac5_2_correct_labeler_did_as_src(sqlite_session: Session, ozone_sink: OzoneLabelSink) -> None:
    """
    AC5.2: Write-through uses the correct labeler DID as src.

    Verify that the label row inserted by write-through has the correct
    src value matching OSPREY_BLUESKY_LABELER_DID.
    """
    # Create a test label effect
    test_entity = 'did:plc:test_write_through_ac5_2'
    test_label = 'nsfw'
    test_cid = 'bafy456test'
    test_comment = 'Test label for AC5.2'
    expected_labeler_did = 'did:plc:e4elbtctnfqocyfcml6h2lf7'

    effect = AtprotoLabelEffect(
        entity=test_entity,
        label=test_label,
        comment=test_comment,
        cid=test_cid,
        expiration_in_hours=None,
    )

    # Call _apply_label
    ozone_sink._apply_label(action_id=2, effect=effect)

    # Query the labels table
    rows = (
        sqlite_session.query(LabelsModel)
        .filter(
            LabelsModel.uri == test_entity,
            LabelsModel.val == test_label,
        )
        .all()
    )

    # Assert the label exists with correct src
    assert len(rows) == 1
    row = rows[0]
    assert row.src == expected_labeler_did, f'Expected src={expected_labeler_did}, got src={row.src}'


def test_ac5_3_write_through_failure_does_not_block_ozone_write(ozone_sink: OzoneLabelSink) -> None:
    """
    AC5.3: Write-through failure does not block the Ozone HTTP write (best-effort).

    Verify that when the local database write fails, _apply_label() still
    completes successfully and the Ozone write is recorded.
    """
    # Create a test label effect
    test_entity = 'did:plc:test_write_through_ac5_3'
    test_label = 'spam'
    test_cid = 'bafy789test'
    test_comment = 'Test label for AC5.3'

    effect = AtprotoLabelEffect(
        entity=test_entity,
        label=test_label,
        comment=test_comment,
        cid=test_cid,
        expiration_in_hours=None,
    )

    # Mock scoped_session to raise an exception
    with patch('output_sinks.ozone_label_sink.scoped_session') as mock_session:
        mock_session.side_effect = Exception('Database connection failed')

        # Call _apply_label - should NOT raise
        try:
            ozone_sink._apply_label(action_id=3, effect=effect)
        except Exception as e:
            pytest.fail(f'_apply_label should not raise, but raised {e}')

    # Verify the Ozone write still succeeded
    ozone_sink._client.add_or_remove_label.assert_called_once_with(
        action_id=3,
        entity_id=test_entity,
        label=test_label,
        neg=False,
        comment=test_comment,
        expiration_in_hours=None,
        cid=test_cid,
    )


def test_write_through_with_expiration(sqlite_session: Session, ozone_sink: OzoneLabelSink) -> None:
    """Verify that write-through correctly computes expiration time."""
    test_entity = 'did:plc:test_write_through_exp'
    test_label = 'sensitive'
    test_cid = 'bafyexp123test'
    test_comment = 'Test label with expiration'
    expiration_hours = 24

    effect = AtprotoLabelEffect(
        entity=test_entity,
        label=test_label,
        comment=test_comment,
        cid=test_cid,
        expiration_in_hours=expiration_hours,
    )

    before_call = datetime.now(timezone.utc)
    ozone_sink._apply_label(action_id=4, effect=effect)
    after_call = datetime.now(timezone.utc)

    # Query the labels table
    rows = (
        sqlite_session.query(LabelsModel)
        .filter(
            LabelsModel.uri == test_entity,
            LabelsModel.val == test_label,
        )
        .all()
    )

    assert len(rows) == 1
    row = rows[0]
    assert row.exp is not None
    # SQLite returns naive datetimes; interpret as UTC for the comparison
    # (same normalization the production activity filter uses).
    row_exp = row.exp if row.exp.tzinfo else row.exp.replace(tzinfo=timezone.utc)

    # Verify expiration is approximately 24 hours from now
    expected_min = before_call + timedelta(hours=expiration_hours)
    expected_max = after_call + timedelta(hours=expiration_hours)
    assert expected_min <= row_exp <= expected_max, f'Expiration {row.exp} should be within 24 hours from now'


def test_write_through_without_labeler_did(mock_config: Config, mock_ozone_client: MagicMock) -> None:
    """Verify that write-through is skipped when labeler DID is not configured."""
    # Create config without labeler DID
    config = MagicMock(spec=Config)
    config.get_str = MagicMock(return_value='')

    with patch('output_sinks.ozone_label_sink.OzoneClient') as MockOzoneClass:
        MockOzoneClass.get_instance = MagicMock(return_value=mock_ozone_client)
        sink = OzoneLabelSink(config=config)
        sink._client = mock_ozone_client

    effect = AtprotoLabelEffect(
        entity='did:plc:test_no_labeler',
        label='spam',
        comment='Test without labeler DID',
        cid='bafy_no_labeler',
        expiration_in_hours=None,
    )

    # Call _apply_label - should complete without attempting write-through
    sink._apply_label(action_id=5, effect=effect)

    # Verify the Ozone write still succeeded
    sink._client.add_or_remove_label.assert_called_once()


def test_write_through_upsert_idempotency(sqlite_session: Session, ozone_sink: OzoneLabelSink) -> None:
    """
    Verify that calling _apply_label multiple times with the same effect
    results in the row being updated, not duplicated (idempotent upsert).
    """
    test_entity = 'did:plc:test_write_through_idempotent'
    test_label = 'duplicate'
    test_cid_v1 = 'bafyv1_123'
    test_cid_v2 = 'bafyv2_456'
    test_comment = 'Test idempotent upsert'

    # First call with v1 CID
    effect_v1 = AtprotoLabelEffect(
        entity=test_entity,
        label=test_label,
        comment=test_comment,
        cid=test_cid_v1,
        expiration_in_hours=None,
    )
    ozone_sink._apply_label(action_id=6, effect=effect_v1)

    rows = (
        sqlite_session.query(LabelsModel)
        .filter(
            LabelsModel.uri == test_entity,
            LabelsModel.val == test_label,
        )
        .all()
    )
    assert len(rows) == 1
    assert rows[0].cid == test_cid_v1

    # Second call with v2 CID
    effect_v2 = AtprotoLabelEffect(
        entity=test_entity,
        label=test_label,
        comment=test_comment,
        cid=test_cid_v2,
        expiration_in_hours=None,
    )
    ozone_sink._apply_label(action_id=7, effect=effect_v2)

    rows = (
        sqlite_session.query(LabelsModel)
        .filter(
            LabelsModel.uri == test_entity,
            LabelsModel.val == test_label,
        )
        .all()
    )

    # Should still be 1 row, with updated CID
    assert len(rows) == 1, f'Expected 1 row (upserted), got {len(rows)}'
    assert rows[0].cid == test_cid_v2


@pytest.mark.parametrize('ozone_fails', [False, True])
def test_negation_deletes_only_own_label_after_success(
    sqlite_session: Session, ozone_sink: OzoneLabelSink, ozone_fails: bool
) -> None:
    entity = 'did:plc:negation'
    other_labeler = 'did:plc:6ebfnuunfngxfw3rth3ewojw'
    for src, uri, val in [
        (_LABELER_DID, entity, 'spam'),
        (other_labeler, entity, 'spam'),
        (_LABELER_DID, entity, 'other'),
        (_LABELER_DID, 'did:plc:other', 'spam'),
    ]:
        sqlite_session.add(LabelsModel(src=src, uri=uri, val=val, cts=datetime.now(timezone.utc)))
    sqlite_session.commit()
    if ozone_fails:
        ozone_sink._client.add_or_remove_label.side_effect = RuntimeError('ozone unavailable')

    effect = AtprotoLabelEffect(entity=entity, cid=None, label='spam', comment='', neg=True)
    ozone_sink._apply_label(action_id=8, effect=effect)
    if not ozone_fails:
        ozone_sink._apply_label(action_id=8, effect=effect)

    remaining = {(row.src, row.uri, row.val) for row in sqlite_session.query(LabelsModel).all()}
    assert ((_LABELER_DID, entity, 'spam') in remaining) is ozone_fails
    assert (other_labeler, entity, 'spam') in remaining
    assert (_LABELER_DID, entity, 'other') in remaining
    assert (_LABELER_DID, 'did:plc:other', 'spam') in remaining


def test_negation_database_failure_is_best_effort(ozone_sink: OzoneLabelSink) -> None:
    effect = AtprotoLabelEffect(entity='did:plc:negation', cid=None, label='spam', comment='', neg=True)
    with patch.object(ozone_sink_mod, 'scoped_session', side_effect=RuntimeError('database unavailable')):
        ozone_sink._apply_label(action_id=9, effect=effect)
    ozone_sink._client.add_or_remove_label.assert_called_once()


@pytest.mark.parametrize('neg', [False, True])
@pytest.mark.parametrize('failure', [None, 'ozone', 'database', 'unbound'])
async def test_async_sink_routes_successful_emission_to_local_mutation(
    monkeypatch, neg: bool, failure: str | None
) -> None:
    import output_sinks.async_ozone_label_sink as mod

    client = MagicMock()
    client.add_or_remove_label = AsyncMock()
    service = MagicMock()
    service.write_through_label = AsyncMock()
    service.delete_label = AsyncMock()
    monkeypatch.setattr(mod.AsyncOzoneClient, 'get_instance', classmethod(lambda cls, config: client))
    monkeypatch.setattr(AsyncLocalDbLabelsService, '_async_instance', service)
    config = MagicMock()
    config.get_str.return_value = _LABELER_DID
    sink = mod.AsyncOzoneLabelSink(config=config)
    if failure == 'unbound':
        sink._labels_service = None
    mutation = service.delete_label if neg else service.write_through_label
    if failure == 'ozone':
        client.add_or_remove_label.side_effect = RuntimeError('ozone unavailable')
    elif failure == 'database':
        mutation.side_effect = RuntimeError('database unavailable')
    else:

        async def check_emission_completed(**kwargs) -> None:
            client.add_or_remove_label.assert_awaited_once()

        mutation.side_effect = check_emission_completed
    effect = AtprotoLabelEffect(entity='did:plc:negation', cid=None, label='spam', comment='', neg=neg)

    await sink._apply_label(action_id=10, effect=effect)

    if failure in {'ozone', 'unbound'}:
        service.delete_label.assert_not_awaited()
        service.write_through_label.assert_not_awaited()
    elif neg:
        service.delete_label.assert_awaited_once_with(src=_LABELER_DID, uri=effect.entity, val=effect.label)
        service.write_through_label.assert_not_awaited()
    else:
        service.write_through_label.assert_awaited_once()
        service.delete_label.assert_not_awaited()


# ---------------------------------------------------------------------------
# Async sink write-through (issue #45): routes through AsyncLocalDbLabelsService
# ---------------------------------------------------------------------------


async def test_async_sink_write_through_upserts_via_async_service(monkeypatch) -> None:
    import output_sinks.async_ozone_label_sink as mod
    from output_sinks.async_ozone_label_sink import AsyncOzoneLabelSink

    written = []

    class _FakeAsyncService:
        async def write_through_label(self, **kwargs):
            written.append(kwargs)

    monkeypatch.setattr(
        mod.AsyncOzoneClient, 'get_instance', classmethod(lambda cls, config: MagicMock()), raising=False
    )
    monkeypatch.setattr(AsyncLocalDbLabelsService, '_async_instance', _FakeAsyncService())
    config = MagicMock()
    config.get_str.return_value = _LABELER_DID
    sink = AsyncOzoneLabelSink(config=config)

    effect = AtprotoLabelEffect(
        entity='did:plc:awt',
        label='spam',
        comment='c',
        cid='bafy',
        expiration_in_hours=None,
    )
    await sink._write_through_label(effect)

    assert len(written) == 1
    assert written[0]['src'] == _LABELER_DID
    assert written[0]['uri'] == 'did:plc:awt'
    assert written[0]['val'] == 'spam'
    assert written[0]['cid'] == 'bafy'


async def test_async_sink_write_through_failure_is_swallowed(monkeypatch) -> None:
    import output_sinks.async_ozone_label_sink as mod
    from output_sinks.async_ozone_label_sink import AsyncOzoneLabelSink

    class _ExplodingService:
        async def write_through_label(self, **kwargs):
            raise RuntimeError('db down')

    monkeypatch.setattr(
        mod.AsyncOzoneClient, 'get_instance', classmethod(lambda cls, config: MagicMock()), raising=False
    )
    monkeypatch.setattr(AsyncLocalDbLabelsService, '_async_instance', _ExplodingService())
    config = MagicMock()
    config.get_str.return_value = _LABELER_DID
    sink = AsyncOzoneLabelSink(config=config)

    effect = AtprotoLabelEffect(entity='did:plc:boom', label='x', comment='', cid=None, expiration_in_hours=None)
    # Best-effort: must not raise (the Ozone write already succeeded).
    await sink._write_through_label(effect)
