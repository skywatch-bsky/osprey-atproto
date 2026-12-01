#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
uv python install 3.14t
uv venv --clear --python 3.14t .venv-freethreading
uv pip install --python .venv-freethreading/bin/python pytest==8.3.5 result==0.5.0
export PYTHONPATH="$PWD/osprey_worker/src"
export PYTEST_DISABLE_PLUGIN_AUTOLOAD=1
.venv-freethreading/bin/python -c 'import sys, sysconfig; assert sysconfig.get_config_var("Py_GIL_DISABLED") == 1; assert not sys._is_gil_enabled(); print(sys.version); print("GIL enabled:", sys._is_gil_enabled())'
.venv-freethreading/bin/python -m pytest -q -c /dev/null -p no:cacheprovider tests/freethreading
