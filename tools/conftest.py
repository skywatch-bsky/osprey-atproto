"""Shared pytest wiring for the workspace property suites.

Pytest never collects tools/, so the property-suite conftests load this
module by path (the importlib idiom) to get Hypothesis profile registration
and the property marker.
"""

import importlib.util
from pathlib import Path

import pytest

_PROFILES_PATH = Path(__file__).with_name('property_profiles.py')
_PROFILES_SPEC = importlib.util.spec_from_file_location('workspace_property_profiles', _PROFILES_PATH)
assert _PROFILES_SPEC is not None and _PROFILES_SPEC.loader is not None
_PROFILES = importlib.util.module_from_spec(_PROFILES_SPEC)
_PROFILES_SPEC.loader.exec_module(_PROFILES)
_PROFILES.register_and_load_profiles()

_PROPERTY_ROOTS = tuple(
    (Path(__file__).resolve().parents[1] / suffix).resolve()
    for suffix in ('skywatch_plugins/tests/property', 'osprey_worker/tests/property')
)


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Mark tests collected from a property-suite directory."""
    for item in items:
        item_path = Path(str(item.path)).resolve()
        if (
            any(item_path.is_relative_to(root) for root in _PROPERTY_ROOTS)
            and item.get_closest_marker('property') is None
        ):
            item.add_marker(pytest.mark.property)
