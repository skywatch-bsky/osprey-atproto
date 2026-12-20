"""Registry tests for ``udfs/classifiers/registry.py``.

I/O is mocked at the module seam the same way the list.py-side tests work:
tests point ``registry.RULES_PATH`` at a ``tmp_path`` tree and reset the
per-process cache through the public ``reset()`` seam. No network, no real
ruleset touched.
"""

import logging

import pytest
import yaml

import udfs.classifiers.registry as registry
from udfs.classifiers.config import HttpClassifierSpec, SequenceClassificationSpec

HTTP_ENTRY = {
    'backend': 'http',
    'url': 'http://pii-service:8080/score',
    'api_key_env': 'OSPREY_CLASSIFIER_PII_API_KEY',
    'primary': 'asking',
    'kinds': {'asking': 'asking_pii', 'giving': 'giving_pii', 'off_platform': 'off_platform'},
}

SEQUENCE_ENTRY = {
    'backend': 'local',
    'family': 'sequence_classification',
    'model_dir': '/osprey/models/example-hate',
    'sha256': 'a' * 64,
    'primary_label': 'hate',
}


@pytest.fixture(autouse=True)
def _isolated_registry(monkeypatch):
    """Point the registry at an empty tmp tree and start from a clean cache;
    restore the real module state afterwards."""
    monkeypatch.setattr(registry, 'RULES_PATH', '/nonexistent-rules-path/')
    registry.reset()
    yield
    registry.reset()


def _write_classifiers_yaml(tmp_path, document) -> None:
    config_dir = tmp_path / 'config'
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / 'classifiers.yaml').write_text(yaml.safe_dump(document))


# ---------------------------------------------------------------------------
# Inert-by-default posture
# ---------------------------------------------------------------------------


async def test_absent_file_yields_empty_registry_and_one_log(caplog):
    with caplog.at_level(logging.INFO, logger='udfs.classifiers.registry'):
        assert registry.get_spec('anything') is None
        assert registry.all_specs() == {}
    assert any('classifier registry is empty' in rec.message for rec in caplog.records)


def test_unparseable_yaml_yields_empty_registry_and_error_log(tmp_path, caplog, monkeypatch):
    monkeypatch.setattr(registry, 'RULES_PATH', f'{tmp_path}/')
    config_dir = tmp_path / 'config'
    config_dir.mkdir()
    (config_dir / 'classifiers.yaml').write_text('classifiers: [unclosed')

    with caplog.at_level(logging.ERROR, logger='udfs.classifiers.registry'):
        assert registry.get_spec('anything') is None
    assert any(
        'failed to load classifiers config' in rec.message for rec in caplog.records
    )


def test_empty_yaml_file_yields_empty_registry(tmp_path, monkeypatch):
    monkeypatch.setattr(registry, 'RULES_PATH', f'{tmp_path}/')
    config_dir = tmp_path / 'config'
    config_dir.mkdir()
    (config_dir / 'classifiers.yaml').write_text('')
    assert registry.get_spec('anything') is None


# ---------------------------------------------------------------------------
# Loading and lookup
# ---------------------------------------------------------------------------


def test_rules_path_concatenation_with_trailing_slash(tmp_path, monkeypatch):
    """Mirrors list.py: ``RULES_PATH + 'config/classifiers.yaml'`` — the env
    value carries the trailing slash."""
    monkeypatch.setattr(registry, 'RULES_PATH', f'{tmp_path}/')
    _write_classifiers_yaml(tmp_path, {'classifiers': {'pii': HTTP_ENTRY}})

    spec = registry.get_spec('pii')
    assert isinstance(spec, HttpClassifierSpec)
    assert spec.url == 'http://pii-service:8080/score'


def test_unknown_id_returns_none():
    assert registry.get_spec('never-configured') is None


def test_valid_and_rejected_entries_coexist(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(registry, 'RULES_PATH', f'{tmp_path}/')
    _write_classifiers_yaml(
        tmp_path,
        {
            'classifiers': {
                'hate': SEQUENCE_ENTRY,
                'broken': {'backend': 'carrier-pigeon'},
            }
        },
    )

    with caplog.at_level(logging.ERROR, logger='udfs.classifiers.registry'):
        assert isinstance(registry.get_spec('hate'), SequenceClassificationSpec)
        assert registry.get_spec('broken') is None

    rejection_logs = [rec for rec in caplog.records if 'broken' in rec.message]
    assert len(rejection_logs) == 1
    assert rejection_logs[0].levelno == logging.ERROR
    assert 'carrier-pigeon' in rejection_logs[0].message


# ---------------------------------------------------------------------------
# Parse-once-per-process caching
# ---------------------------------------------------------------------------


def test_parse_happens_once_per_process(tmp_path, monkeypatch):
    """The registry caches specs: rewriting the file after the first lookup
    must not change what callers see (a worker parses once under the lock)."""
    monkeypatch.setattr(registry, 'RULES_PATH', f'{tmp_path}/')
    _write_classifiers_yaml(tmp_path, {'classifiers': {'pii': HTTP_ENTRY}})
    first = registry.get_spec('pii')

    _write_classifiers_yaml(tmp_path, {'classifiers': {'pii': dict(HTTP_ENTRY, url='http://moved/')}})
    assert registry.get_spec('pii') is first
    assert registry.get_spec('pii').url == 'http://pii-service:8080/score'


def test_reset_reloads_from_disk(tmp_path, monkeypatch):
    monkeypatch.setattr(registry, 'RULES_PATH', f'{tmp_path}/')
    _write_classifiers_yaml(tmp_path, {'classifiers': {'pii': HTTP_ENTRY}})
    assert registry.get_spec('pii') is not None

    registry.reset()
    _write_classifiers_yaml(tmp_path, {'classifiers': {'only-new': SEQUENCE_ENTRY}})
    assert registry.get_spec('pii') is None
    assert isinstance(registry.get_spec('only-new'), SequenceClassificationSpec)


def test_all_specs_returns_copy(tmp_path, monkeypatch):
    monkeypatch.setattr(registry, 'RULES_PATH', f'{tmp_path}/')
    _write_classifiers_yaml(tmp_path, {'classifiers': {'pii': HTTP_ENTRY}})

    specs = registry.all_specs()
    specs.pop('pii')
    assert 'pii' in registry.all_specs()
