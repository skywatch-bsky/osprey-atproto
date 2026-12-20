"""Fail when committed protobuf codegen drifts from ``./gen-protos.sh`` output.

Drives the documented generation path itself — ``gen-protos.sh`` with
``OSPREY_PROTO_OUT`` pointed at a temporary directory — then byte-compares
every generated ``*_pb2*.py`` file against the committed tree under
``osprey_rpc/src``. Exits 1 with a drift report (modified / missing /
unexpected) so a stale ``*_pb2*.py`` can never merge unnoticed.

Run from the repo root with the workspace environment:
    uv run python scripts/check_proto_codegen.py

This script is intentionally NOT PEP 723 standalone: it shells out to
``uv run -m grpc_tools.protoc`` through ``gen-protos.sh``, so the generated
bytes come from the workspace's pinned ``grpcio-tools`` in ``uv.lock``. An
isolated PEP 723 environment could resolve a different protoc and
misreport drift.
"""

from __future__ import annotations

import fnmatch
import os
import subprocess
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
GEN_SCRIPT = REPO_ROOT / 'gen-protos.sh'
COMMITTED_SRC = REPO_ROOT / 'osprey_rpc' / 'src'

# Generated bindings always carry the protoc naming convention; hand-maintained
# files (__init__.py, py.typed) are outside the comparison domain.
GENERATED_PATTERN = '*_pb2*.py'


def collect_generated(root: Path) -> dict[str, bytes]:
    """Map every file protoc wrote (relative path -> bytes)."""
    return collect_files(root)


def collect_committed(root: Path) -> dict[str, bytes]:
    """Map the committed generated bindings (relative path -> bytes)."""
    return collect_files(root, lambda rel: fnmatch.fnmatch(Path(rel).name, GENERATED_PATTERN))


def collect_files(root: Path, predicate: Callable[[str], bool] | None = None) -> dict[str, bytes]:
    files: dict[str, bytes] = {}
    for path in sorted(root.rglob('*')):
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        if predicate is None or predicate(rel):
            files[rel] = path.read_bytes()
    return files


def compare_trees(generated: dict[str, bytes], committed: dict[str, bytes]) -> dict[str, list[str]]:
    """Classify drift between a clean generation and the committed tree.

    Returns ``{"modified": [...], "missing": [...], "unexpected": [...]}``;
    every list is sorted and empty when the trees agree byte-for-byte.
    """
    modified = sorted(rel for rel, content in generated.items() if rel in committed and committed[rel] != content)
    missing = sorted(rel for rel in generated if rel not in committed)
    unexpected = sorted(rel for rel in committed if rel not in generated)
    return {'modified': modified, 'missing': missing, 'unexpected': unexpected}


def generate_into(out_dir: Path) -> None:
    """Run gen-protos.sh with OSPREY_PROTO_OUT pointed at out_dir."""
    env = {**os.environ, 'OSPREY_PROTO_OUT': str(out_dir)}
    result = subprocess.run(['bash', str(GEN_SCRIPT)], cwd=REPO_ROOT, env=env)
    if result.returncode != 0:
        print(
            f'gen-protos.sh failed (exit {result.returncode}); '
            'a kept .proto likely imports a pruned file — fix the proto tree first.',
            file=sys.stderr,
        )
        sys.exit(result.returncode)


def main() -> None:
    with tempfile.TemporaryDirectory(prefix='osprey-proto-check-') as raw_dir:
        out_dir = Path(raw_dir)
        generate_into(out_dir)
        generated = collect_generated(out_dir)
        drift = compare_trees(generated, collect_committed(COMMITTED_SRC))

    if not any(drift.values()):
        print(f'proto codegen is fresh: {len(generated)} generated file(s) match osprey_rpc/src byte-for-byte.')
        return

    print('proto codegen drift detected:', file=sys.stderr)
    labels = (
        ('modified', 'differs from a clean regeneration'),
        ('missing', 'generated but absent from osprey_rpc/src'),
        ('unexpected', 'committed *_pb2*.py that regeneration does not produce'),
    )
    for key, label in labels:
        entries = drift[key]
        if entries:
            print(f'  {key} ({len(entries)}) — {label}:', file=sys.stderr)
            for rel in entries:
                print(f'    {rel}', file=sys.stderr)
    print('regenerate with: ./gen-protos.sh (then commit sources and bindings together)', file=sys.stderr)
    sys.exit(1)


if __name__ == '__main__':
    main()
