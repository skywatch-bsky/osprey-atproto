"""Label effects preserve neg and the other Ozone client arguments in both sinks."""

from unittest.mock import AsyncMock, MagicMock

import output_sinks.async_ozone_label_sink as async_sink_mod
import pytest
from udfs.atproto.label import AtprotoLabelEffect

import skywatch_plugins.src.output_sinks.ozone_label_sink as sync_sink_mod

_ENTITY = 'at://did:plc:author/app.bsky.feed.post/1'
_CID = 'bafyrecordcid'
_LABEL = 'sw:label-under-test'
_COMMENT = 'rule hit'
_EXPIRATION_IN_HOURS = 24
_ACTION_ID = 123


def _label_effect(neg: bool | None) -> AtprotoLabelEffect:
    return AtprotoLabelEffect(
        entity=_ENTITY,
        cid=_CID,
        label=_LABEL,
        comment=_COMMENT,
        expiration_in_hours=_EXPIRATION_IN_HOURS,
        **({} if neg is None else {'neg': neg}),
    )


def _result(effect: AtprotoLabelEffect) -> MagicMock:
    result = MagicMock()
    result.action.action_id = _ACTION_ID
    result.effects = {AtprotoLabelEffect: [effect]}
    return result


@pytest.mark.parametrize('neg', [True, False, None], ids=['remove', 'apply', 'default-apply'])
def test_sync_sink_forwards_label_arguments(neg: bool | None, monkeypatch: pytest.MonkeyPatch) -> None:
    client = MagicMock()
    monkeypatch.setattr(sync_sink_mod.OzoneClient, 'get_instance', lambda **kwargs: client)
    config = MagicMock()
    config.get_str.return_value = ''
    sink = sync_sink_mod.OzoneLabelSink(config=config)

    sink.push(_result(_label_effect(neg)))

    client.add_or_remove_label.assert_called_once_with(
        action_id=_ACTION_ID,
        entity_id=_ENTITY,
        label=_LABEL,
        neg=False if neg is None else neg,
        comment=_COMMENT,
        expiration_in_hours=_EXPIRATION_IN_HOURS,
        cid=_CID,
    )


@pytest.mark.parametrize('neg', [True, False, None], ids=['remove', 'apply', 'default-apply'])
async def test_async_sink_forwards_label_arguments(
    neg: bool | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = AsyncMock()
    monkeypatch.setattr(async_sink_mod.AsyncOzoneClient, 'get_instance', lambda **kwargs: client)
    monkeypatch.setattr(async_sink_mod.AsyncLocalDbLabelsService, 'get_async_instance', lambda: None)
    config = MagicMock()
    config.get_str.return_value = ''
    sink = async_sink_mod.AsyncOzoneLabelSink(config=config)

    await sink.push(_result(_label_effect(neg)))

    client.add_or_remove_label.assert_awaited_once_with(
        action_id=_ACTION_ID,
        entity_id=_ENTITY,
        label=_LABEL,
        neg=False if neg is None else neg,
        comment=_COMMENT,
        expiration_in_hours=_EXPIRATION_IN_HOURS,
        cid=_CID,
    )
