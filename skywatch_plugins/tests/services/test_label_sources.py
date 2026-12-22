"""Trusted source configuration falls back safely without changing emission."""

import json
import logging
from unittest.mock import MagicMock

import pytest
from osprey.worker.lib.config import Config, config_from_env
from services.label_sources import resolve_labeler_dids

_EMITTER = 'did:plc:emitter'
_CONFIGURED_FALLBACK = 'did:web:config-fallback.test'
_TRUST_NOTHING_WARNING = 'No trusted label read source'


def _warned_no_trusted_source(caplog: pytest.LogCaptureFixture) -> bool:
    return any(
        record.levelno == logging.WARNING and _TRUST_NOTHING_WARNING in record.getMessage() for record in caplog.records
    )


@pytest.fixture
def unsampled_resolver_logger(monkeypatch: pytest.MonkeyPatch) -> None:
    """get_logger attaches one shared DynamicLogSampler to every service
    logger; in a long suite its per-minute warning quota is exhausted before
    these tests run, dropping the resolver's warning before caplog sees it.
    Strip the filter so the warning assertion is order-independent."""
    monkeypatch.setattr(logging.getLogger('services.label_sources'), 'filters', [])


def test_env_sources_preserve_both_dids(caplog: pytest.LogCaptureFixture) -> None:
    env = {
        'LABEL_VALUE_SOURCE_DIDS': json.dumps(['did:web:label.test', 'did:plc:second', 'did:web:label.test']),
        'OSPREY_BLUESKY_LABELER_DID': _EMITTER,
    }
    assert resolve_labeler_dids(Config(config_from_env(env))) == ['did:web:label.test', 'did:plc:second']
    assert not any(record.levelno >= logging.WARNING for record in caplog.records)


def test_explicit_sources_are_deduplicated_in_order() -> None:
    values = {
        'LABEL_VALUE_SOURCE_DIDS': json.dumps(['did:web:label.test', _EMITTER, 'did:web:label.test']),
        'OSPREY_BLUESKY_LABELER_DID': _EMITTER,
    }
    assert resolve_labeler_dids(Config(values)) == ['did:web:label.test', _EMITTER]


@pytest.mark.parametrize('sources', [{}, {'LABEL_VALUE_SOURCE_DIDS': ''}, {'LABEL_VALUE_SOURCE_DIDS': '  '}])
def test_missing_sources_use_emitter_quietly(sources: dict[str, str], caplog: pytest.LogCaptureFixture) -> None:
    config = Config({'OSPREY_BLUESKY_LABELER_DID': _EMITTER, **sources})
    assert resolve_labeler_dids(config) == [_EMITTER]
    assert 'LABEL_VALUE_SOURCE_DIDS' not in caplog.text
    assert not _warned_no_trusted_source(caplog)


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


def test_configured_fallback_precedence(caplog: pytest.LogCaptureFixture) -> None:
    """FALLBACK_LABELER_DID is honored only after the source array and the
    emitter both fail; valid higher-precedence settings never consult it, and
    the removed OSPREY_LABELER_DIDS setting cannot raise the precedence."""
    sources = {'LABEL_VALUE_SOURCE_DIDS': json.dumps(['did:web:label.test'])}
    assert resolve_labeler_dids(Config({**sources, 'FALLBACK_LABELER_DID': _CONFIGURED_FALLBACK})) == [
        'did:web:label.test'
    ]

    emitter = {'OSPREY_BLUESKY_LABELER_DID': _EMITTER, 'FALLBACK_LABELER_DID': _CONFIGURED_FALLBACK}
    assert resolve_labeler_dids(Config(emitter)) == [_EMITTER]

    invalid_sources = {
        'LABEL_VALUE_SOURCE_DIDS': 'oops',
        'OSPREY_BLUESKY_LABELER_DID': _EMITTER,
        'FALLBACK_LABELER_DID': _CONFIGURED_FALLBACK,
    }
    assert resolve_labeler_dids(Config(invalid_sources)) == [_EMITTER]

    assert resolve_labeler_dids(Config({'FALLBACK_LABELER_DID': _CONFIGURED_FALLBACK})) == [_CONFIGURED_FALLBACK]

    legacy = {'OSPREY_LABELER_DIDS': '["did:plc:old"]', 'FALLBACK_LABELER_DID': _CONFIGURED_FALLBACK}
    assert resolve_labeler_dids(Config(legacy)) == [_CONFIGURED_FALLBACK]
    assert not _warned_no_trusted_source(caplog)


@pytest.mark.parametrize(
    'values',
    [
        {},
        {'FALLBACK_LABELER_DID': ''},
        {'FALLBACK_LABELER_DID': 'not-a-did'},
        {'OSPREY_BLUESKY_LABELER_DID': '', 'FALLBACK_LABELER_DID': 'not-a-did'},
        {'LABEL_VALUE_SOURCE_DIDS': '[]', 'OSPREY_BLUESKY_LABELER_DID': 'not-a-did', 'FALLBACK_LABELER_DID': ''},
        {'OSPREY_LABELER_DIDS': '["did:plc:old"]'},
    ],
)
def test_no_valid_source_trusts_nothing(
    values: dict[str, object], caplog: pytest.LogCaptureFixture, unsampled_resolver_logger: None
) -> None:
    """Absent or malformed settings yield an empty trust set: services read no
    labels at all, they never fall back to trusting every source."""
    assert resolve_labeler_dids(Config(values)) == []
    assert _warned_no_trusted_source(caplog)


def test_configuration_access_failure_never_raises(
    caplog: pytest.LogCaptureFixture, unsampled_resolver_logger: None
) -> None:
    config = MagicMock(spec=Config)
    config.get_str_list.side_effect = RuntimeError('configuration unavailable')
    config.get_str.side_effect = RuntimeError('configuration unavailable')
    assert resolve_labeler_dids(config) == []
    assert _warned_no_trusted_source(caplog)
