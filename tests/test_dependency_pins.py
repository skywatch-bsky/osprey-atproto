"""Dependency pin alignment contract tests.

These run by explicit path only (root ``tests/`` is deliberately outside
``pyproject.toml``'s ``testpaths`` — same pattern as
``tests/test_compose_secrets.py``):

    uv run pytest tests/test_dependency_pins.py

They verify that the type-stub pin in the root ``pyproject.toml`` common
group stays aligned with the exact version resolved in ``uv.lock``, so
stub/runtime alignment (protobuf codegen typed against ``types-protobuf``)
cannot silently regress to a mismatched stub line.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
EXPECTED_TYPES_PROTOBUF = '6.32.1.20260221'


def test_pyproject_pins_types_protobuf() -> None:
    """The common group pins types-protobuf on the 6.x stub line."""
    with (REPO_ROOT / 'pyproject.toml').open('rb') as fh:
        pyproject = tomllib.load(fh)
    common_group = pyproject['dependency-groups']['common']
    pins = [dep for dep in common_group if dep.startswith('types-protobuf==')]
    assert pins == [f'types-protobuf=={EXPECTED_TYPES_PROTOBUF}'], f'types-protobuf pin drifted: {pins}'


def test_lock_resolves_types_protobuf_to_the_pin() -> None:
    """uv.lock resolves types-protobuf to the exact pinned version."""
    with (REPO_ROOT / 'uv.lock').open('rb') as fh:
        lock = tomllib.load(fh)
    packages = [p for p in lock['package'] if p['name'] == 'types-protobuf']
    assert len(packages) == 1, f'expected one types-protobuf entry in uv.lock, got {packages}'
    assert packages[0]['version'] == EXPECTED_TYPES_PROTOBUF, (
        f'uv.lock types-protobuf version drifted: {packages[0]["version"]}'
    )
