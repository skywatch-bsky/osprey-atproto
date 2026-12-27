"""Fail when committed protobuf codegen drifts from ``./gen-protos.sh`` output.

Drives the documented generation path itself — ``gen-protos.sh`` with
``OSPREY_PROTO_OUT`` pointed at a temporary directory — then byte-compares
every generated ``*_pb2*.py`` / ``*_pb2*.pyi`` file against the committed tree
under ``osprey_rpc/src``. Exits 1 with a drift report (modified / missing /
unexpected) so a stale ``*_pb2*.py`` or ``*_pb2*.pyi`` can never merge
unnoticed.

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
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable

REPO_ROOT = Path(__file__).resolve().parents[1]
GEN_SCRIPT = REPO_ROOT / 'tools' / 'gen-protos.sh'
COMMITTED_SRC = REPO_ROOT / 'osprey_rpc' / 'src'

GENERATED_PATTERN = '*_pb2*.py'
GENERATED_PYI_PATTERN = '*_pb2*.pyi'


def _is_generated(rel: str) -> bool:
    name = Path(rel).name
    return fnmatch.fnmatch(name, GENERATED_PATTERN) or fnmatch.fnmatch(name, GENERATED_PYI_PATTERN)


def collect_generated(root: Path) -> dict[str, bytes]:
    return collect_files(root, _is_generated)


def collect_committed(root: Path) -> dict[str, bytes]:
    return collect_files(root, _is_generated)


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
    modified = sorted(
        rel for rel, content in generated.items() if rel in committed and committed[rel] != content
    )
    missing = sorted(rel for rel in generated if rel not in committed)
    unexpected = sorted(rel for rel in committed if rel not in generated)
    return {'modified': modified, 'missing': missing, 'unexpected': unexpected}


def generate_into(out_dir: Path) -> None:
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
        print(
            f'proto codegen is fresh: {len(generated)} generated file(s) match osprey_rpc/src byte-for-byte.'
        )
        return

    print('proto codegen drift detected:', file=sys.stderr)
    labels = (
        ('modified', 'differs from a clean regeneration'),
        ('missing', 'generated but absent from osprey_rpc/src'),
        ('unexpected', 'committed *_pb2*.py(i) file that regeneration does not produce'),
    )
    for key, label in labels:
        entries = drift[key]
        if entries:
            print(f'  {key} ({len(entries)}) — {label}:', file=sys.stderr)
            for rel in entries:
                print(f'    {rel}', file=sys.stderr)
    print(
        'regenerate with: ./gen-protos.sh (then commit sources and bindings together)', file=sys.stderr
    )
    sys.exit(1)


if __name__ == '__main__':
    main()
