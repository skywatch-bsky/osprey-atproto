"""Shared pytest configuration for workspace property suites."""

from pathlib import Path

import pytest

from property_profiles import register_and_load_profiles

register_and_load_profiles()

_PROPERTY_ROOTS = (
    Path(__file__).parent / 'skywatch_plugins' / 'tests' / 'property',
    Path(__file__).parent / 'osprey_worker' / 'tests' / 'property',
)


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Mark tests collected from a property-suite directory."""
    roots = tuple(root.resolve() for root in _PROPERTY_ROOTS)
    for item in items:
        item_path = Path(str(item.path)).resolve()
        if any(item_path.is_relative_to(root) for root in roots):
            item.add_marker(pytest.mark.property)
