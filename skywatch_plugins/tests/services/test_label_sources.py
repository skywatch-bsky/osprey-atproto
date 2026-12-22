"""Trusted source configuration falls back safely without changing emission."""

import json
import logging
from unittest.mock import MagicMock

import pytest
from osprey.worker.lib.config import Config, config_from_env
from services.label_sources import resolve_labeler_dids

_DEFAULT = 'did:plc:e4elbtctnfqocyfcml6h2lf7'
_EMITTER = 'did:plc:emitter'


def test_env_sources_preserve_both_dids(caplog: pytest.LogCaptureFixture) -> None:
    env = {
        'LABEL_VALUE_SOURCE_DIDS': json.dumps(['did:web:label.test', 'did:plc:second', 'did:web:label.test']),
        'OSPREY_BLUESKY_LABELER_DID': _EMITTER,
    }
    assert resolve_labeler_dids(Config(config_from_env(env))) == ['did:web:label.test', 'did:plc:second']
    assert not any(record.levelno >= logging.ERROR for record in caplog.records)


def test_explicit_sources_are_deduplicated_in_order() -> None:
    values = {
        'LABEL_VALUE_SOURCE_DIDS': json.dumps(['did:web:label.test', _EMITTER, 'did:web:label.test']),
        'OSPREY_BLUESKY_LABELER_DID': _DEFAULT,
    }
    assert resolve_labeler_dids(Config(values)) == ['did:web:label.test', _EMITTER]


@pytest.mark.parametrize('sources', [{}, {'LABEL_VALUE_SOURCE_DIDS': ''}, {'LABEL_VALUE_SOURCE_DIDS': '  '}])
def test_missing_sources_use_emitter_quietly(sources: dict[str, str], caplog: pytest.LogCaptureFixture) -> None:
    config = Config({'OSPREY_BLUESKY_LABELER_DID': _EMITTER, **sources})
    assert resolve_labeler_dids(config) == [_EMITTER]
    assert 'LABEL_VALUE_SOURCE_DIDS' not in caplog.text


@pytest.mark.parametrize(
    'raw',
    [
        'oops',
        '{}',
        'null',
        '"did:plc:x"',
        '[1]',
        '[""]',
        '["https://label.test"]',
        '[]',
        [],
        '["did:plc:first", 1]',
        ['did:plc:first', 1],
        '["did:plc:first", "bad"]',
        ['did:plc:first', 'bad'],
    ],
)
def test_invalid_sources_fall_back_to_emitter(raw: object, caplog: pytest.LogCaptureFixture) -> None:
    config = Config({'LABEL_VALUE_SOURCE_DIDS': raw, 'OSPREY_BLUESKY_LABELER_DID': _EMITTER})
    assert resolve_labeler_dids(config) == [_EMITTER]
    assert any(
        record.levelno == logging.ERROR and 'LABEL_VALUE_SOURCE_DIDS' in record.getMessage()
        for record in caplog.records
    )


@pytest.mark.parametrize('emitter', ['', 'not-a-did'])
def test_missing_sources_and_invalid_emitter_use_default(emitter: str, caplog: pytest.LogCaptureFixture) -> None:
    assert resolve_labeler_dids(Config({'OSPREY_BLUESKY_LABELER_DID': emitter})) == [_DEFAULT]
    assert 'LABEL_VALUE_SOURCE_DIDS' not in caplog.text


def test_removed_setting_is_ignored() -> None:
    assert resolve_labeler_dids(Config({'OSPREY_LABELER_DIDS': '["did:plc:old"]'})) == [_DEFAULT]


def test_configuration_access_failure_never_raises() -> None:
    config = MagicMock(spec=Config)
    config.get_str_list.side_effect = RuntimeError('configuration unavailable')
    config.get_str.side_effect = RuntimeError('configuration unavailable')
    assert resolve_labeler_dids(config) == [_DEFAULT]
