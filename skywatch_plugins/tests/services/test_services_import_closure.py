"""Keep every production service module independent of plugin UDF imports."""

import subprocess
import sys
from pathlib import Path

import pytest

_SOURCE = Path(__file__).parents[2] / 'src'
_SERVICE_MODULES = tuple(
    'services.' + path.stem
    for path in sorted((_SOURCE / 'services').glob('*.py'))
    if path.stem != '__init__'
)


@pytest.mark.parametrize('module', _SERVICE_MODULES)
def test_service_import_closure_excludes_udfs(module: str) -> None:
    script = f"""
import importlib
import sys
sys.path.insert(0, {str(_SOURCE)!r})
importlib.import_module({module!r})
forbidden = sorted(
    name for name in sys.modules
    if name == 'udfs' or name.startswith('udfs.')
)
assert not forbidden, f'service imported plugin UDF modules: {{forbidden}}'
"""
    proc = subprocess.run([sys.executable, '-c', script], capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, f'{module} import closure failed:\n{proc.stdout}\n{proc.stderr}'
