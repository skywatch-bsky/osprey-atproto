"""Plugin property-suite profile registration for standalone collection."""

import importlib.util
from pathlib import Path

_MODULE_PATH = Path(__file__).parents[3] / 'property_profiles.py'
_SPEC = importlib.util.spec_from_file_location('workspace_property_profiles', _MODULE_PATH)
assert _SPEC is not None and _SPEC.loader is not None
_MODULE = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_MODULE)
_MODULE.register_and_load_profiles()
