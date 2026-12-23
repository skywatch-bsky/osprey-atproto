"""Tag cid threading + Ozone emit-failure surfacing at the sink boundary.

Both sinks forward ``effect.cid`` into ``add_or_remove_tag`` (AC.2), and —
now that both Ozone clients raise on emit failure — the existing catch blocks
increment ``osprey_tags_emitted_total`` / ``osprey_labels_emitted_total`` with
``status="error"``, log the failure with effect context, and skip the success
path (AC.4 sink half).

The Prometheus registry is process-global, so error-metric assertions use
before/after deltas of ``REGISTRY.get_sample_value`` (Counter samples carry
the ``_total`` suffix).

Log assertions patch the module ``logger`` objects instead of pytest's
``caplog``: earlier tests in this suite leave pytest's log capture in a state
where records emitted by these sinks stop reaching ``caplog.records`` (observed
when the clickhouse and apply-if sink tests run first), while the patched
logger object sees every call regardless of capture state.
"""

from unittest.mock import AsyncMock, MagicMock, patch

import prometheus_client
from services.async_local_db_labels_service import AsyncLocalDbLabelsService
from udfs.atproto.label import AtprotoLabelEffect
from udfs.atproto.tag import AtprotoTagEffect

import skywatch_plugins.src.output_sinks.ozone_label_sink as sync_sink_mod

_TAG_ENTITY = 'at://did:plc:author/app.bsky.feed.post/1'
_TAG_CID = 'bafyrecordcid'
_TAG = 'sw:shield-intolerance'


def _tag_effect(**overrides) -> AtprotoTagEffect:
    defaults = dict(
        entity=_TAG_ENTITY,
        cid=_TAG_CID,
        tag=_TAG,
        comment='rule hit',
        neg=False,
        dependent_rule=None,
        suppressed=False,
    )
    defaults.update(overrides)
    return AtprotoTagEffect(**defaults)


def _label_effect() -> AtprotoLabelEffect:
    return AtprotoLabelEffect(
        entity=_TAG_ENTITY,
        cid=_TAG_CID,
        label='sw:label-under-test',
        comment='rule hit',
        expiration_in_hours=None,
        dependent_rule=None,
        suppressed=False,
    )


def _mock_result(effect):
    result = MagicMock()
    result.action.action_id = 123
    result.effects = {type(effect): [effect]}
    return result


def _sample(name: str, labels: dict) -> float:
    value = prometheus_client.REGISTRY.get_sample_value(name, labels)
    return 0.0 if value is None else value


def _single_message(logger_mock, method_name: str) -> str:
    calls = getattr(logger_mock, method_name).call_args_list
    assert len(calls) == 1, f'expected exactly one {method_name} call, got {calls}'
    return calls[0][0][0]


def _sync_sink(monkeypatch):
    mock_client = MagicMock()
    with patch(
        'skywatch_plugins.src.output_sinks.ozone_label_sink.OzoneClient.get_instance',
        return_value=mock_client,
    ):
        sink = sync_sink_mod.OzoneLabelSink(config=MagicMock())
    logger_mock = MagicMock()
    monkeypatch.setattr(sync_sink_mod, 'logger', logger_mock)
    return sink, mock_client, logger_mock


def _async_sink(monkeypatch):
    import output_sinks.async_ozone_label_sink as mod

    client = AsyncMock()  # sink awaits client emit methods; success paths need awaitable returns
    monkeypatch.setattr(
        mod.AsyncOzoneClient, 'get_instance', classmethod(lambda cls, config: client), raising=False
    )
    monkeypatch.setattr(AsyncLocalDbLabelsService, '_async_instance', None)
    config = MagicMock()
    config.get_str.return_value = ''
    sink = mod.AsyncOzoneLabelSink(config=config)
    logger_mock = MagicMock()
    monkeypatch.setattr(mod, 'logger', logger_mock)
    return sink, client, logger_mock


def test_sync_sink_applies_tag_with_cid(monkeypatch):
    """AC.2/AC.4: the sync sink forwards cid and logs success only on the ok path."""
    sink, client, logger_mock = _sync_sink(monkeypatch)

    sink.push(_mock_result(_tag_effect()))

    client.add_or_remove_tag.assert_called_once_with(
        entity_id=_TAG_ENTITY, tag=_TAG, neg=False, comment='rule hit', cid=_TAG_CID
    )
    assert 'Successfully applied tag' in _single_message(logger_mock, 'info')


def test_sink_tag_error_increments_error_metric(monkeypatch):
    """AC.4: a raising client surfaces as an error-metric increment + contextual error log, no success log."""
    sink, client, logger_mock = _sync_sink(monkeypatch)
    client.add_or_remove_tag.side_effect = RuntimeError('400 Bad Request: cid required')

    before = _sample('osprey_tags_emitted_total', {'tag': _TAG, 'status': 'error'})
    sink.push(_mock_result(_tag_effect()))
    after = _sample('osprey_tags_emitted_total', {'tag': _TAG, 'status': 'error'})

    assert after == before + 1
    message = _single_message(logger_mock, 'error')
    assert 'Failed to emit tag event' in message
    assert _TAG_ENTITY in message
    assert _TAG in message
    assert 'cid required' in message
    logger_mock.info.assert_not_called()


async def test_async_sink_applies_tag_with_cid(monkeypatch):
    """AC.2/AC.4: the async sink forwards cid and logs success on the ok path."""
    sink, client, logger_mock = _async_sink(monkeypatch)

    await sink.push(_mock_result(_tag_effect()))

    client.add_or_remove_tag.assert_called_once_with(
        entity_id=_TAG_ENTITY, tag=_TAG, neg=False, comment='rule hit', cid=_TAG_CID
    )
    assert 'Successfully applied tag' in _single_message(logger_mock, 'info')


async def test_async_sink_tag_error_increments_error_metric(monkeypatch):
    """AC.4: the async sink error path increments the error metric with effect context."""
    sink, client, logger_mock = _async_sink(monkeypatch)
    client.add_or_remove_tag.side_effect = RuntimeError('400 Bad Request: cid required')

    before = _sample('osprey_tags_emitted_total', {'tag': _TAG, 'status': 'error'})
    await sink.push(_mock_result(_tag_effect()))
    after = _sample('osprey_tags_emitted_total', {'tag': _TAG, 'status': 'error'})

    assert after == before + 1
    message = _single_message(logger_mock, 'error')
    assert 'Failed to emit tag event' in message
    assert _TAG_ENTITY in message
    assert _TAG in message
    assert 'cid required' in message
    logger_mock.info.assert_not_called()


async def test_async_sink_label_failure_metric_log_and_no_write_through(monkeypatch):
    """AC.4: a failing async label emit increments the labels error metric, logs context, and skips write-through."""
    sink, client, logger_mock = _async_sink(monkeypatch)
    client.add_or_remove_label.side_effect = RuntimeError('ozone down')

    write_through_calls = []

    async def _record_write_through(effect):
        write_through_calls.append(effect)

    monkeypatch.setattr(sink, '_write_through_label', _record_write_through)

    effect = _label_effect()
    label_name = effect.label
    before = _sample('osprey_labels_emitted_total', {'label': label_name, 'status': 'error'})
    await sink.push(_mock_result(effect))
    after = _sample('osprey_labels_emitted_total', {'label': label_name, 'status': 'error'})

    assert after == before + 1
    assert write_through_calls == []
    message = _single_message(logger_mock, 'error')
    assert 'Failed to emit label event' in message
    assert _TAG_ENTITY in message
    assert label_name in message
    assert 'ozone down' in message
    logger_mock.info.assert_not_called()
