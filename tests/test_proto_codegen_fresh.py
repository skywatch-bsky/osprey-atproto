"""Protobuf codegen freshness and inventory contract tests.

These run by explicit path only (root ``tests/`` is deliberately outside
``pyproject.toml``'s ``testpaths`` — same pattern as
``tests/test_compose_secrets.py``):

    uv run pytest tests/test_proto_codegen_fresh.py

They verify two contracts:
- Freshness: the committed ``*_pb2*.py`` tree under ``osprey_rpc/src`` is
  byte-identical to a clean ``./gen-protos.sh`` run (the same check the
  ``proto-codegen-fresh`` pre-commit hook enforces on every PR).
- Inventory: ``proto/`` contains exactly the kept protos and
  ``osprey_rpc/src`` exactly their bindings. The freshness comparison
  alone cannot enforce the pruning outcome — an unused-but-present proto
  would regenerate its own binding and still compare equal — so the
  exact inventory is asserted here.

The checker drives ``gen-protos.sh`` with ``OSPREY_PROTO_OUT`` pointed at
a temporary directory; nothing in these tests writes to the repository.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
CHECKER_PATH = REPO_ROOT / 'scripts' / 'check_proto_codegen.py'

# Editable-install build artifacts (setuptools drops osprey_rpc.egg-info/
# into src/) and bytecode caches (__pycache__) — gitignored, not part of
# the source inventory.
ARTIFACT_PARTS = ('__pycache__',)
ARTIFACT_SUFFIXES = ('.egg-info',)

KEPT_PROTOS = (
    'google/protobuf/timestamp.proto',
    'osprey/rpc/common/v1/execution_result.proto',
    'osprey/rpc/common/v1/verdicts.proto',
)

KEPT_GENERATED = (
    'osprey/rpc/common/v1/execution_result_pb2.py',
    'osprey/rpc/common/v1/execution_result_pb2_grpc.py',
    'osprey/rpc/common/v1/verdicts_pb2.py',
    'osprey/rpc/common/v1/verdicts_pb2_grpc.py',
)

KEPT_HAND_MAINTAINED = (
    'osprey/rpc/__init__.py',
    'osprey/rpc/common/__init__.py',
    'osprey/rpc/common/v1/__init__.py',
    'osprey/rpc/py.typed',
)


def _load_checker():
    spec = importlib.util.spec_from_file_location('check_proto_codegen', CHECKER_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_tree_is_fresh() -> None:
    """The committed tree passes the checker end to end, as pre-commit runs it."""
    result = subprocess.run(
        ['uv', 'run', 'python', 'scripts/check_proto_codegen.py'],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, (
        f'committed proto codegen is stale\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}'
    )


def _write_files(root: Path, files: dict[str, bytes]) -> None:
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)


def test_detects_byte_drift(tmp_path: Path) -> None:
    """A committed binding that differs from a clean regeneration is reported."""
    checker = _load_checker()
    generated = {'pkg/a_pb2.py': b'original\n', 'pkg/a_pb2_grpc.py': b'stub\n'}
    committed = {'pkg/a_pb2.py': b'hand-edited\n', 'pkg/a_pb2_grpc.py': b'stub\n'}

    gen_root = tmp_path / 'generated'
    committed_root = tmp_path / 'committed'
    _write_files(gen_root, generated)
    _write_files(committed_root, committed)

    drift = checker.compare_trees(checker.collect_generated(gen_root), checker.collect_committed(committed_root))
    assert drift['modified'] == ['pkg/a_pb2.py']
    assert drift['missing'] == []
    assert drift['unexpected'] == []


def test_detects_missing_and_unexpected_files(tmp_path: Path) -> None:
    """Deleted bindings are 'missing'; stale committed bindings are 'unexpected'.

    Hand-maintained files (``__init__.py``, ``py.typed``) stay outside the
    comparison domain: they are committed but never generated.
    """
    checker = _load_checker()
    generated = {'pkg/a_pb2.py': b'a\n', 'pkg/b_pb2.py': b'b\n'}
    committed = {
        'pkg/a_pb2.py': b'a\n',
        'pkg/stale_pb2.py': b'stale\n',
        'pkg/__init__.py': b'',
        'pkg/py.typed': b'',
    }

    gen_root = tmp_path / 'generated'
    committed_root = tmp_path / 'committed'
    _write_files(gen_root, generated)
    _write_files(committed_root, committed)

    drift = checker.compare_trees(checker.collect_generated(gen_root), checker.collect_committed(committed_root))
    assert drift['modified'] == []
    assert drift['missing'] == ['pkg/b_pb2.py']
    assert drift['unexpected'] == ['pkg/stale_pb2.py']


def test_proto_inventory() -> None:
    """``proto/`` and ``osprey_rpc/src`` hold exactly the kept file sets."""
    proto_root = REPO_ROOT / 'proto'
    actual_protos = sorted(p.relative_to(proto_root).as_posix() for p in proto_root.rglob('*.proto'))
    assert actual_protos == sorted(KEPT_PROTOS), f'pruned proto tree regressed: {actual_protos}'

    src_root = REPO_ROOT / 'osprey_rpc' / 'src'
    actual_src = sorted(
        p.relative_to(src_root).as_posix()
        for p in src_root.rglob('*')
        if p.is_file() and not any(part in ARTIFACT_PARTS or part.endswith(ARTIFACT_SUFFIXES) for part in p.parts)
    )
    assert actual_src == sorted(KEPT_GENERATED + KEPT_HAND_MAINTAINED), (
        f'osprey_rpc/src inventory regressed: {actual_src}'
    )


if __name__ == '__main__':
    sys.exit(subprocess.run([sys.executable, '-m', 'pytest', __file__], cwd=REPO_ROOT).returncode)
