"""Plugin property-suite wiring: Hypothesis profiles and the property marker."""

import importlib.util
from pathlib import Path

_WIRING_PATH = Path(__file__).parents[3] / 'tools' / 'conftest.py'
_WIRING_SPEC = importlib.util.spec_from_file_location('workspace_property_wiring', _WIRING_PATH)
assert _WIRING_SPEC is not None and _WIRING_SPEC.loader is not None
_WIRING = importlib.util.module_from_spec(_WIRING_SPEC)
_WIRING_SPEC.loader.exec_module(_WIRING)

pytest_collection_modifyitems = _WIRING.pytest_collection_modifyitems
