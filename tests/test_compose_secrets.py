"""Compose secrets contract tests for the public release.

These run by explicit path only (root ``tests/`` is deliberately outside
``pyproject.toml``'s ``testpaths`` — the in-container suite has no Docker
socket and no ``.git``; same pattern as ``tests/freethreading/``):

    uv run pytest tests/test_compose_secrets.py

They verify the open-core boundary:
- AC.1: no literal credentials in the compose files; ``docker compose config``
  renders with everything interpolated.
- AC.2: every ``${VAR}`` the compose files reference has a key in
  ``.env.example`` — the reference regex accepts ``${VAR}`` and
  ``${VAR:-default}`` shapes.
  The private files (``.env``, ``docker-compose.override.yaml``) are
  gitignored.
- Emitter DID passthrough: the worker's ``${OSPREY_BLUESKY_LABELER_DID}``
  passes an operator-set custom value through to the rendered container
  environment (the shell environment overrides the ``.env.example``
  default), and a defined-but-empty value renders as the empty string
  with no unset-variable warning.
- Kafka poll controls: the worker's ``OSPREY_KAFKA_MAX_POLL_INTERVAL_MS``
  and ``OSPREY_KAFKA_MAX_RECORDS`` passthrough renders the ``.env.example``
  values when the variables are absent and forwards operator overrides.

The tracked compose files are the ``docker-compose.yaml.example`` template and
``docker-compose.test.yaml``; ``docker-compose.yaml`` is the operator-rendered
copy (``cp docker-compose.yaml.example docker-compose.yaml``). Every render
pins the template explicitly with ``-f`` (an operator's live
``docker-compose.override.yaml`` never auto-merges into explicit ``-f``
chains) and ``--env-file .env.example`` (independent of the checkout's
``.env``).

Only the ``docker compose`` subprocess tests may skip (they require a docker
binary); the pure YAML / ``.env.example`` / check-ignore tests never skip
when git is present, and git availability is asserted as a job prerequisite
in CI (the release-contract job fails the run on a missing prerequisite
instead of letting these tests silently skip).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]

COMPOSE_FILES = (
    REPO_ROOT / 'docker-compose.yaml.example',
    REPO_ROOT / 'docker-compose.test.yaml',
)

ENV_EXAMPLE = REPO_ROOT / '.env.example'

LITERAL_CREDENTIAL_PATTERNS = (
    re.compile(r'(?i)OSPREY_CLICKHOUSE_PASSWORD=clickhouse\b'),
    re.compile(r'(?i)CLICKHOUSE_PASSWORD[=:]\s*clickhouse\b'),
    re.compile(r'--password clickhouse\b'),
)

ENV_VAR_REF = re.compile(r'\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-[^}]*)?\}')

WORKER_SERVICE = 'osprey-worker'
EMITTER_DID_VAR = 'OSPREY_BLUESKY_LABELER_DID'
CUSTOM_DID = 'osprey-contract-custom-did'
POLL_SETTINGS_VARS = {
    'OSPREY_KAFKA_MAX_POLL_INTERVAL_MS': '300000',
    'OSPREY_KAFKA_MAX_RECORDS': '1',
}


def _read(path: Path) -> str:
    if not path.exists():
        pytest.fail(f'expected file is missing: {path}')
    return path.read_text(encoding='utf-8')


def _env_example_keys() -> set[str]:
    text = _read(ENV_EXAMPLE)
    keys = set()
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        if '=' in line:
            keys.add(line.split('=', 1)[0].strip())
    return keys


def test_no_literal_credentials() -> None:
    """AC.1: tracked compose files carry no literal private values."""
    offenders: list[str] = []
    for path in COMPOSE_FILES:
        text = _read(path)
        for pattern in LITERAL_CREDENTIAL_PATTERNS:
            for match in pattern.finditer(text):
                line_no = text.count('\n', 0, match.start()) + 1
                offenders.append(f'{path.name}:{line_no}: {pattern.pattern}')
    assert not offenders, 'literal private values found in compose files:\n' + '\n'.join(offenders)


def test_env_example_covers_compose_vars() -> None:
    """AC.2: every ${VAR} in the compose files is a key in .env.example."""
    expected = _env_example_keys()
    referenced: dict[str, list[str]] = {}
    for path in COMPOSE_FILES:
        text = _read(path)
        for line in text.splitlines():
            if line.lstrip().startswith('#'):
                continue
            for match in ENV_VAR_REF.finditer(line):
                var = match.group(1)
                referenced.setdefault(var, []).append(path.name)
    missing = {var: sorted(files) for var, files in referenced.items() if var not in expected}
    assert not missing, (
        'compose files reference ${VAR} keys missing from .env.example: '
        f'{missing} — add them to .env.example so `cp .env.example .env` '
        'yields a bootable stack'
    )


def test_private_files_ignored() -> None:
    """AC.2: .env and docker-compose.override.yaml are gitignored."""
    if shutil.which('git') is None:
        pytest.fail('git is required for the release contract (asserted in CI)')
    for private in ('.env', 'docker-compose.override.yaml', '.public-release-baseline.txt'):
        proc = subprocess.run(
            ['git', 'check-ignore', '-v', '--', private],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 0, (
            f'{private} is not gitignored — `git check-ignore` exit {proc.returncode}; stderr: {proc.stderr.strip()}'
        )
        assert private in proc.stdout, f'check-ignore did not match {private}: {proc.stdout}'


def test_docker_compose_config_renders() -> None:
    """AC.1: `docker compose config` renders fully interpolated, no warnings.

    Skips only when no docker binary exists (the sole permitted skip in this
    file besides the passthrough render). The env file is `.env.example`,
    so the render is independent of the operator checkout's `.env`.
    """
    if shutil.which('docker') is None:
        pytest.skip('docker binary not available on this host')
    proc = subprocess.run(
        [
            'docker',
            'compose',
            '-f',
            'docker-compose.yaml.example',
            '--env-file',
            str(ENV_EXAMPLE),
            'config',
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0, f'docker compose config failed:\n{proc.stderr}'
    for stream_name, stream in (('stdout', proc.stdout), ('stderr', proc.stderr)):
        assert 'variable is not set' not in stream, f'unset-variable warning in {stream_name}: {stream}'
    rendered = proc.stdout
    dsn = re.search(r'postgresql://osprey:([^@]*)@postgresosprey', rendered)
    assert dsn is not None, 'no interpolated Postgres DSN found in rendered config'
    assert dsn.group(1) != '', 'POSTGRES_PASSWORD interpolated to an empty value'


def _render_worker_environment(process_env: dict[str, str], env_file: Path) -> dict[str, str]:
    """Render the tracked compose files and return the worker's environment
    mapping exactly as docker compose resolved it."""
    if shutil.which('docker') is None:
        pytest.skip('docker binary not available on this host')
    proc = subprocess.run(
        [
            'docker',
            'compose',
            '-f',
            'docker-compose.yaml.example',
            '-f',
            'docker-compose.test.yaml',
            '--env-file',
            str(env_file),
            'config',
            '--format',
            'json',
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=120,
        env=process_env,
    )
    assert proc.returncode == 0, f'docker compose config failed:\n{proc.stderr}'
    assert 'variable is not set' not in proc.stderr, f'unset-variable warning: {proc.stderr}'
    config = json.loads(proc.stdout)
    return config['services'][WORKER_SERVICE].get('environment') or {}


def _worker_emitter_did(process_env: dict[str, str], env_file: Path) -> str:
    return _render_worker_environment(process_env, env_file)[EMITTER_DID_VAR]


@pytest.mark.parametrize(
    ('case', 'expected'),
    [
        ('custom', CUSTOM_DID),
        ('empty', ''),
    ],
)
def test_emitter_did_passthrough(case: str, expected: str, tmp_path: Path) -> None:
    """The worker's ${OSPREY_BLUESKY_LABELER_DID} passthrough contract.

    custom: an operator-set value reaches the worker environment exactly —
    the shell environment overrides the .env.example default.
    empty: with the value blanked in the env file (a copy of .env.example
    with the key assigned the empty string) and the variable absent from
    the process environment, compose renders the empty string with no
    unset-variable warning — the key is still defined.
    """
    if case == 'custom':
        process_env = {**os.environ, EMITTER_DID_VAR: CUSTOM_DID}
        env_file = ENV_EXAMPLE
    else:
        process_env = {key: value for key, value in os.environ.items() if key != EMITTER_DID_VAR}
        env_file = tmp_path / 'env-with-blank-emitter-did'
        env_file.write_text(
            '\n'.join(
                f'{EMITTER_DID_VAR}='
                if ('=' in line and line.split('=', 1)[0].strip() == EMITTER_DID_VAR)
                else line
                for line in _read(ENV_EXAMPLE).splitlines()
            )
            + '\n',
            encoding='utf-8',
        )
    assert _worker_emitter_did(process_env, env_file) == expected


@pytest.mark.parametrize(
    ('case', 'overrides'),
    [
        ('default', {}),
        (
            'overridden',
            {'OSPREY_KAFKA_MAX_POLL_INTERVAL_MS': '450000', 'OSPREY_KAFKA_MAX_RECORDS': '3'},
        ),
    ],
)
def test_kafka_poll_settings_compose_environment(case: str, overrides: dict[str, str]) -> None:
    """The worker's Kafka poll-control passthrough contract.

    default: with both variables absent from the process environment, compose
    renders the .env.example values.
    overridden: operator-set values reach the worker environment exactly —
    the shell environment overrides the .env.example default.
    """
    if case == 'default':
        process_env = {key: value for key, value in os.environ.items() if key not in POLL_SETTINGS_VARS}
        expected = dict(POLL_SETTINGS_VARS)
    else:
        process_env = {**os.environ, **overrides}
        expected = overrides
    worker_env = _render_worker_environment(process_env, ENV_EXAMPLE)
    assert {var: worker_env[var] for var in POLL_SETTINGS_VARS} == expected
