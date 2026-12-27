# Development Tools Overview

## Ruff - Linting and Formatting

**Purpose**: Replaces Black, isort, Flake8, and other tools

**Configuration**: Located in `pyproject.toml` under `[tool.ruff]`

**Key Rules Enabled**:

- `E` - pycodestyle errors
- `F` - pyflakes
- `I` - isort (import sorting)
- `B006` - flake8-bugbear (mutable default arguments)

**Commands**:

```bash
# Check for issues
uv run ruff check

# Fix auto-fixable issues
uv run ruff check --fix

# Format code
uv run ruff format

# Check specific files
uv run ruff check path/to/file.py
```

## ty - Type Checking

Configure ty in the root `pyproject.toml` under `[tool.ty]`. The explicit Python target is 3.14.
The check includes the source directories of all three workspace members. Tests and generated protobuf files are excluded.
Adding tests to the type-checking scope is a separate follow-up.

```bash
uv run ty check
```

`ty-baseline.json` records existing diagnostics. The check fails for new diagnostics, rather than disabling rules for the whole project.
The pre-commit hook runs the same complete check without file arguments.

After fixing existing diagnostics, regenerate the baseline and inspect its diff:

```bash
uv run ty check --update-baseline
uv run ty check
```

Do not regenerate the baseline to hide new errors. The baseline file's format is a ty preview feature; the locked ty version reads and writes it without `--preview`. When upgrading ty, regenerate and review the baseline.
The retained `types-*` packages provide PEP 561 stubs. `mypy-extensions` remains only as a transitive dependency of `typing-inspect`.

## Pre-commit - Git Hooks

**Purpose**: Automated quality checks before commits

**Configuration**: Located in `.pre-commit-config.yaml`

**Commands**:

```bash
# Install hooks into this clone (once)
uv run pre-commit install

# Run all hooks on staged files
uv run pre-commit run

# Run all hooks on all files
uv run pre-commit run --all-files

# Run specific hook
uv run pre-commit run ruff

# Update hook versions in .pre-commit-config.yaml
uv run pre-commit autoupdate

# Bypass hooks (emergency only)
git commit --no-verify
```

## UV - Package Management

**Purpose**: Fast Python package manager and environment management

**Key Commands**:

```bash
# Install dependencies
uv sync

# Add new dependency
uv add package-name

# Add development dependency
uv add --group dev package-name

# Remove dependency
uv remove package-name

# Run command in environment
uv run command-name

# Update dependencies
uv lock --upgrade
```

## Single-File Scripts - PEP 723 Inline Metadata

**Purpose**: Convention for Python scripts that are not part of a package

**Rule**: A single-file Python script declares its dependencies in a PEP 723 metadata block at the top. Run the script with `uv run <script>`. uv resolves the declared dependencies and runs the script with no venv activation. Multi-file projects do not use PEP 723. They keep `pyproject.toml`.

Exception: a script that imports first-party workspace modules cannot declare its dependency set in PEP 723 metadata without drifting from `uv.lock`. Such scripts carry no PEP 723 block and run in the workspace environment with `uv run python <script>` (see `scripts/smoke_clickhouse_async_sink.py`). `scripts/check_proto_codegen.py` stays workspace-run for a different reason: it shells out to `tools/gen-protos.sh` so the protobuf codegen it compares against comes from the workspace's pinned `grpcio-tools` in `uv.lock`, not from an isolated script environment.

**Script header format**:

```python
# /// script
# requires-python = ">=3.14"
# dependencies = [
#     "requests>=2.31",
# ]
# ///
```

**Commands**:

```bash
# Run a script with its declared dependencies
uv run path/to/script.py

# Add a dependency to a script
uv add --script path/to/script.py package-name
```

**Current state**: `scripts/` holds `smoke_clickhouse_async_sink.py` (workspace-importing, run with `uv run python scripts/smoke_clickhouse_async_sink.py`), `check_proto_codegen.py` (workspace-run protobuf codegen freshness checker and the `proto-codegen-fresh` pre-commit hook, run with `uv run python scripts/check_proto_codegen.py`), `smoke_lang_detect_gil_heartbeat.py` (PEP 723, lingua-only — the GIL-heartbeat gate for `SkywatchDetectLanguage`, run with `uv run scripts/smoke_lang_detect_gil_heartbeat.py`), and bash scripts (`smoke_public_boot.sh`, `verify_public_release.sh`, `verify-freethreading.sh`). `example_data/` holds `atproto_fixtures.py` (a stdlib-only fixture emitter run with `uv run example_data/atproto_fixtures.py` or invoked by `scripts/smoke_public_boot.sh`), the legacy bash generator (`generate_test_data.sh`), and `template.json`. The convention governs future standalone single-file scripts.

**Out of scope**: Git submodules (`sidecars/`). Each sidecar is a standalone multi-file project with its own `pyproject.toml` in the `skywatch-bsky/osprey-sidecars` repository.
