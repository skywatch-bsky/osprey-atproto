"""Configuration and target inventory checks for the property suite."""

from pathlib import Path

import pytest
from hypothesis import settings

pytestmark = pytest.mark.property


def test_property_profiles_are_registered() -> None:
    assert settings.get_profile('routine').max_examples == 50
    assert settings.get_profile('routine').derandomize is True
    assert settings.get_profile('discovery').max_examples == 500
    assert settings.get_profile('discovery').derandomize is False
    assert settings.get_profile('discovery').database is not None


def test_property_target_inventory() -> None:
    property_root = Path(__file__).parent
    target_terms = {
        'at_uri': 'AT-URI',
        'facet': 'facets',
        'censor': 'censor and cleaning',
        'host': 'host normalization and memo',
        'url': 'short URL resolution',
        'label': 'label services',
        'ozone': 'Ozone payloads and sinks',
        'clickhouse': 'ClickHouse sink',
    }
    filenames = tuple(path.name for path in property_root.glob('test_*.py'))
    missing = [
        description
        for term, description in target_terms.items()
        if not any(term in name for name in filenames)
    ]
    assert not missing, f'missing property targets: {missing}'
