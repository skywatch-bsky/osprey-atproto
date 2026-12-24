"""Guards the import direction between the worker and the Flask UI package.

Worker production code must never import the UI package; these tests check
the whole worker source tree and a fresh interpreter so that import-time
coupling cannot regress.
"""

import re
import subprocess
import sys
from collections.abc import Iterator  # noqa: TC003  # annotation runtime-resolved (get_type_hints)
from pathlib import Path

# Assembled from pieces so this file contains no literal that the static scan
# or the operator's manual grep would match.
_UI_API_PACKAGE_PREFIX = 'osprey.worker.ui' + '_api'

_PACKAGE_PREFIX_PATTERN = _UI_API_PACKAGE_PREFIX.replace('.', '\\.')
_IMPORT_LINE_PATTERN = re.compile(r'^\s*(?:from|import)\s+' + _PACKAGE_PREFIX_PATTERN + r'\b')


def _python_files() -> Iterator[Path]:
    tests_dir = Path(__file__).parent
    worker_dir = tests_dir.parent.parent
    package_root = worker_dir.parent
    excluded_root = worker_dir / ('ui' + '_api')
    for path in sorted(package_root.rglob('*.py')):
        if excluded_root not in path.parents:
            yield path


def test_no_worker_imports_from_ui_package() -> None:
    offenders = [
        f'{path}:{line_number}: {line.strip()}'
        for path in _python_files()
        for line_number, line in enumerate(path.read_text(encoding='utf-8').splitlines(), start=1)
        if _IMPORT_LINE_PATTERN.match(line)
    ]
    assert not offenders, f'Worker production code must not import the UI package; found: {offenders}'


def test_clickhouse_translator_import_isolation() -> None:
    code = (
        'import osprey.engine.query_language.ast_clickhouse_translator, sys; '
        f"assert not any(m.startswith('{_UI_API_PACKAGE_PREFIX}') for m in sys.modules)"
    )
    result = subprocess.run(
        [sys.executable, '-c', code],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, f'standard error: {result.stderr}'
