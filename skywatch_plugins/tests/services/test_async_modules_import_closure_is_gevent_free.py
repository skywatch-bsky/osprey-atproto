"""Primary legacy-stack guard for the async plugin modules (AC.3).

The source grep (``grep -rn <name> skywatch_plugins/``) cannot catch the real
hazard: ``osprey.worker.lib.storage.postgres`` patches psycopg with psycogreen
at import time, and none of that shows up as a matching string in plugin
source. This test imports every async-runtime module in a fresh interpreter
and fails if anything in their import closure pulls in the legacy stack, the
the postgres storage module.
"""

import subprocess
import sys
from pathlib import Path

import pytest

_FORBIDDEN_MODULES = ('ge' + 'vent', 'psycogreen', 'osprey.worker.lib.storage.postgres')

_ASYNC_MODULES = (
    'register_async_plugins',
    'services.async_local_db_labels_service',
    'services.ozone_client',
    'services.ozone_session',
    'services.ozone_payloads',
    'services.label_state',
    'output_sinks.async_clickhouse_execution_results_sink',
    'output_sinks.async_ozone_label_sink',
    'shared.async_http',
    'shared.cache',
    'services.label_cache',
    'services.label_sources',
    'udfs.cache',
    'udfs.resolve_urls',
    'udfs.resolve_host_ips',
    'udfs.sentiment',
    'udfs.toxicity',
    'udfs.shield',
    'udfs.spam_title',
    'udfs.hate_score',
    'udfs.lang_detect',
    'udfs.standard.verify',
)

_SCRIPT = f"""
import sys
sys.path.insert(0, {str(Path(__file__).parents[2] / 'src')!r})

import importlib

for name in {_ASYNC_MODULES!r}:
    try:
        importlib.import_module(name)
    except Exception as exc:
        print(f'IMPORT_FAIL:{{name}}:{{type(exc).__name__}}:{{exc}}')
        continue

forbidden = [name for name in {_FORBIDDEN_MODULES!r} if name in sys.modules]
print('FORBIDDEN:' + ','.join(forbidden))
"""


def test_label_services_import_without_udf_closure() -> None:
    script = f"""
import importlib
import sys
sys.path.insert(0, {str(Path(__file__).parents[2] / 'src')!r})
for name in (
    'shared.cache',
    'services.label_cache',
    'services.label_sources',
    'services.async_local_db_labels_service',
):
    importlib.import_module(name)
forbidden = [
    name for name in sys.modules
    if name == 'udfs' or name.startswith('udfs.')
    or any(name == prefix or name.startswith(prefix + '.') for prefix in {_FORBIDDEN_MODULES!r})
]
assert not forbidden, f'service import closure pulled in forbidden modules: {{forbidden}}'
"""
    proc = subprocess.run([sys.executable, '-c', script], capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, f'service-only audit failed:\n{proc.stdout}\n{proc.stderr}'


@pytest.mark.parametrize('module', _ASYNC_MODULES)
def test_module_imports_without_legacy_closure(module: str) -> None:
    proc = subprocess.run([sys.executable, '-c', _SCRIPT], capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, f'audit interpreter failed: {proc.stderr[-2000:]}'

    failures = [line for line in proc.stdout.splitlines() if line.startswith('IMPORT_FAIL:')]
    matching = [line for line in failures if line.split(':')[1] == module]
    assert not matching, f'{module} failed to import: {matching}'

    forbidden_lines = [line for line in proc.stdout.splitlines() if line.startswith('FORBIDDEN:')]
    forbidden = forbidden_lines[-1].removeprefix('FORBIDDEN:').split(',') if forbidden_lines else []
    forbidden = [name for name in forbidden if name]
    assert not forbidden, f'async module closure pulled in forbidden modules: {forbidden}'
