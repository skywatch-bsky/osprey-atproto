"""Worker property-suite state setup."""

import importlib.util
from pathlib import Path

import pytest
from osprey.worker.lib.singletons import CONFIG

_WIRING_PATH = Path(__file__).parents[3] / 'tools' / 'conftest.py'
_WIRING_SPEC = importlib.util.spec_from_file_location('workspace_property_wiring', _WIRING_PATH)
assert _WIRING_SPEC is not None and _WIRING_SPEC.loader is not None
_WIRING = importlib.util.module_from_spec(_WIRING_SPEC)
_WIRING_SPEC.loader.exec_module(_WIRING)

pytest_collection_modifyitems = _WIRING.pytest_collection_modifyitems


@pytest.fixture(autouse=True)
def configured_worker() -> None:
    """Give each test a fresh empty worker configuration."""
    config = CONFIG.instance()
    config.unconfigure_for_tests()
    config.configure({})
    yield
    config.unconfigure_for_tests()
