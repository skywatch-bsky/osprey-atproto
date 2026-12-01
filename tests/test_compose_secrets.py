"""Compose secrets contract tests for the public release.

These run by explicit path only (root ``tests/`` is deliberately outside
``pyproject.toml``'s ``testpaths`` — the in-container suite has no Docker
socket and no ``.git``; same pattern as ``tests/freethreading/``):

    uv run pytest tests/test_compose_secrets.py

They verify the open-core boundary:
- AC.1: no literal credentials in the compose files; ``docker compose config``
  renders with everything interpolated.
- AC.2: every ``${VAR}`` the compose files reference has a key in
  ``.env.example``; the private files (``.env``,
  ``docker-compose.override.yaml``) are gitignored.

Only the ``docker compose config`` subprocess test may skip (it requires a
docker binary); the pure YAML / ``.env.example`` / check-ignore tests never
skip when git is present, and git availability is asserted as a job
prerequisite in CI (the release-contract job fails the run on a missing
prerequisite instead of letting these tests silently skip).
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]

BASE_COMPOSE_FILES = (
    REPO_ROOT / "docker-compose.yaml",
    REPO_ROOT / "docker-compose.test.yaml",
)

# Files whose ${VAR} references must be covered by .env.example. The base
# compose files plus the tracked override example (its TAILNET_IP reference
# is likewise provisioned from .env).
COMPOSE_FILES = BASE_COMPOSE_FILES + (REPO_ROOT / "docker-compose.override.yaml.example",)

# Literal credential-assignment shapes that must never appear in the
# tracked compose files. Only GENERIC shapes live here — operator-specific
# values (the deployment password, PDS host, tailnet hosts/IPs, Shield
# endpoint) are deliberately NOT in this tracked test: they must never
# reach the public repo at all, and are enforced by the operator-supplied
# denylist at the release gate (Phase 4.3) and verify_public_release.sh.
# The bare hostname "clickhouse" is fine (OSPREY_CLICKHOUSE_HOST etc.);
# only password assignments count.
LITERAL_CREDENTIAL_PATTERNS = (
    re.compile(r"(?i)OSPREY_CLICKHOUSE_PASSWORD=clickhouse\b"),
    re.compile(r"(?i)CLICKHOUSE_PASSWORD[=:]\s*clickhouse\b"),
    re.compile(r"--password clickhouse\b"),
)

ENV_VAR_REF = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-[^}]*)?\}")


def _read(path: Path) -> str:
    if not path.exists():
        pytest.fail(f"expected file is missing: {path}")
    return path.read_text(encoding="utf-8")


def _env_example_keys() -> set[str]:
    text = _read(REPO_ROOT / ".env.example")
    keys = set()
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" in line:
            keys.add(line.split("=", 1)[0].strip())
    return keys


def test_no_literal_credentials() -> None:
    """AC.1: tracked compose files carry no literal private values."""
    offenders: list[str] = []
    for path in COMPOSE_FILES:
        text = _read(path)
        for pattern in LITERAL_CREDENTIAL_PATTERNS:
            for match in pattern.finditer(text):
                line_no = text.count("\n", 0, match.start()) + 1
                offenders.append(f"{path.name}:{line_no}: {pattern.pattern}")
    assert not offenders, "literal private values found in compose files:\n" + "\n".join(offenders)


def test_env_example_covers_compose_vars() -> None:
    """AC.2: every ${VAR} in the compose files is a key in .env.example."""
    expected = _env_example_keys()
    referenced: dict[str, list[str]] = {}
    for path in COMPOSE_FILES:
        text = _read(path)
        for line in text.splitlines():
            # Commented-out config (e.g. the paused PII block) is not a live
            # reference — the plan keeps it commented in the public tree.
            if line.lstrip().startswith("#"):
                continue
            for match in ENV_VAR_REF.finditer(line):
                var = match.group(1)
                referenced.setdefault(var, []).append(path.name)
    missing = {
        var: sorted(files) for var, files in referenced.items() if var not in expected
    }
    assert not missing, (
        "compose files reference ${VAR} keys missing from .env.example: "
        f"{missing} — add them to .env.example so `cp .env.example .env` "
        "yields a bootable stack"
    )


def test_private_files_ignored() -> None:
    """AC.2: .env and docker-compose.override.yaml are gitignored."""
    if shutil.which("git") is None:
        pytest.fail("git is required for the release contract (asserted in CI)")
    for private in (".env", "docker-compose.override.yaml", ".public-release-baseline.txt"):
        proc = subprocess.run(
            ["git", "check-ignore", "-v", "--", private],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 0, (
            f"{private} is not gitignored — `git check-ignore` exit {proc.returncode}; "
            f"stderr: {proc.stderr.strip()}"
        )
        assert private in proc.stdout, f"check-ignore did not match {private}: {proc.stdout}"


def test_docker_compose_config_renders() -> None:
    """AC.1: `docker compose config` renders fully interpolated, no warnings.

    Skips only when no docker binary exists (the sole permitted skip in this
    file). The env file is the real `.env` when present (operator checkout)
    and `.env.example` otherwise (public clone — CI copies it to `.env`
    before any compose invocation, which this mirrors).
    """
    if shutil.which("docker") is None:
        pytest.skip("docker binary not available on this host")
    env_file = REPO_ROOT / ".env"
    if not env_file.exists():
        env_file = REPO_ROOT / ".env.example"
    proc = subprocess.run(
        [
            "docker",
            "compose",
            "-f",
            "docker-compose.yaml",
            "--env-file",
            str(env_file),
            "config",
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0, f"docker compose config failed:\n{proc.stderr}"
    for stream_name, stream in (("stdout", proc.stdout), ("stderr", proc.stderr)):
        assert "variable is not set" not in stream, (
            f"unset-variable warning in {stream_name}: {stream}"
        )
    rendered = proc.stdout
    # The interpolated DSN must carry a non-empty password (i.e. the value
    # actually resolved, rather than interpolating to blank).
    dsn = re.search(r"postgresql://osprey:([^@]*)@postgresosprey", rendered)
    assert dsn is not None, "no interpolated Postgres DSN found in rendered config"
    assert dsn.group(1) != "", "POSTGRES_PASSWORD interpolated to an empty value"
