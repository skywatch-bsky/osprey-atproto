"""osprey-rpc standalone packaging contract tests.

These run by explicit path only (root ``tests/`` is deliberately outside
``pyproject.toml``'s ``testpaths`` — same pattern as
``tests/test_compose_secrets.py``):

    uv run pytest tests/test_osprey_rpc_package.py

They verify the release path (``release-osprey-rpc.yml`` builds the sdist
on release publishes):
- The package builds a wheel and an sdist.
- The wheel, installed alone into a clean venv with its declared
  dependencies, imports all four kept generated modules from a neutral
  working directory with no inherited ``PYTHONPATH``. Importing the
  ``*_grpc`` modules exercises the ``grpcio`` dependency; ``*_pb2`` alone
  would need only ``protobuf``.
- The wheel METADATA declares the pinned dependency ranges and the
  package ships ``py.typed``.
"""

from __future__ import annotations

import os
import subprocess
import zipfile
from pathlib import Path

from packaging.requirements import Requirement

REPO_ROOT = Path(__file__).resolve().parents[1]
PACKAGE_DIR = REPO_ROOT / 'osprey_rpc'

GENERATED_MODULES = (
    'osprey.rpc.common.v1.verdicts_pb2',
    'osprey.rpc.common.v1.verdicts_pb2_grpc',
    'osprey.rpc.common.v1.execution_result_pb2',
    'osprey.rpc.common.v1.execution_result_pb2_grpc',
)

EXPECTED_REQUIRES = (
    'protobuf>=6.31.1,<7',
    'grpcio>=1.75.1,<2',
)


def _build(output_dir: Path, *flags: str) -> Path:
    """Build the package member like the release workflow does, return the artifact."""
    result = subprocess.run(
        ['uv', 'build', *flags, '--out-dir', str(output_dir)],
        cwd=PACKAGE_DIR,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, f'uv build failed\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}'
    artifacts = [p for p in output_dir.iterdir() if p.name.endswith(('.whl', '.tar.gz'))]
    assert len(artifacts) == 1, f'expected one build artifact, found {artifacts}'
    return artifacts[0]


def test_sdist_builds(tmp_path: Path) -> None:
    """Release-workflow parity: `uv build --sdist` produces an sdist."""
    artifact = _build(tmp_path, '--sdist')
    assert artifact.name.endswith('.tar.gz'), f'expected an sdist, got {artifact.name}'


def test_wheel_installs_and_imports(tmp_path: Path) -> None:
    """The wheel installed alone into a clean venv imports every kept module."""
    wheel = _build(tmp_path, '--wheel')

    with zipfile.ZipFile(wheel) as zf:
        names = zf.namelist()
        metadata_name = next(n for n in names if n.endswith('.dist-info/METADATA'))
        metadata = zf.read(metadata_name).decode()
        # setuptools normalizes Requires-Dist specifier order (e.g.
        # 'protobuf>=6.31.1,<7' is stored as 'protobuf<7,>=6.31.1'), so
        # compare parsed requirements, not raw strings.
        requires = {
            Requirement(line.split(':', 1)[1].strip())
            for line in metadata.splitlines()
            if line.startswith('Requires-Dist:')
        }
        expected = {Requirement(req) for req in EXPECTED_REQUIRES}
        assert requires == expected, f'wheel METADATA requirements drifted: {requires}'
        assert 'osprey/rpc/py.typed' in names, 'wheel does not ship py.typed'

    venv_dir = tmp_path / 'venv'
    subprocess.run(['uv', 'venv', str(venv_dir)], check=True, capture_output=True)
    venv_python = venv_dir / 'bin' / 'python'
    subprocess.run(
        ['uv', 'pip', 'install', '--python', str(venv_python), str(wheel)],
        check=True,
        capture_output=True,
    )

    import_snippet = '; '.join(f'import {module}' for module in GENERATED_MODULES)
    neutral_cwd = tmp_path / 'neutral-cwd'
    neutral_cwd.mkdir()
    env = {key: value for key, value in os.environ.items() if key != 'PYTHONPATH'}
    result = subprocess.run(
        [str(venv_python), '-c', import_snippet],
        cwd=neutral_cwd,
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, f'isolated wheel import failed\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}'
