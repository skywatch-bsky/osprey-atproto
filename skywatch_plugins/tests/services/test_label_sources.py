"""Trusted source configuration falls back safely without changing emission."""

import json
from unittest.mock import MagicMock

import pytest
from osprey.worker.lib.config import Config
from services.label_sources import resolve_labeler_dids

_DEFAULT = 'did:plc:e4elbtctnfqocyfcml6h2lf7'
_EMITTER = 'did:plc:emitter'


def _config(values: dict[str, str]) -> Config:
    config = MagicMock(spec=Config)
    config.get_str.side_effect = lambda key, default='': values.get(key, default)
    return config


def test_explicit_sources_are_deduplicated_in_order() -> None:
    assert resolve_labeler_dids(
        _config(
            {
                'LABEL_VALUE_SOURCE_DIDS': json.dumps(['did:web:label.test', _EMITTER, 'did:web:label.test']),
                'OSPREY_BLUESKY_LABELER_DID': _DEFAULT,
            }
        )
    ) == ['did:web:label.test', _EMITTER]


@pytest.mark.parametrize('raw', ['oops', '{}', '[]', 'null', '"did:plc:x"', '[1]', '[""]', '["https://label.test"]'])
def test_invalid_sources_fall_back_to_emitter(raw: str, caplog) -> None:
    assert resolve_labeler_dids(
        _config(
            {
                'LABEL_VALUE_SOURCE_DIDS': raw,
                'OSPREY_BLUESKY_LABELER_DID': _EMITTER,
            }
        )
    ) == [_EMITTER]
    assert 'LABEL_VALUE_SOURCE_DIDS' in caplog.text


@pytest.mark.parametrize('emitter', ['', 'not-a-did'])
def test_missing_sources_and_invalid_emitter_use_default(emitter: str) -> None:
    assert resolve_labeler_dids(_config({'OSPREY_BLUESKY_LABELER_DID': emitter})) == [_DEFAULT]


def test_removed_setting_is_ignored() -> None:
    assert resolve_labeler_dids(_config({'OSPREY_LABELER_DIDS': '["did:plc:old"]'})) == [_DEFAULT]


def test_configuration_access_failure_never_raises() -> None:
    config = MagicMock(spec=Config)
    config.get_str.side_effect = RuntimeError('configuration unavailable')
    assert resolve_labeler_dids(config) == [_DEFAULT]
