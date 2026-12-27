# Development Tools

## Ruff - Linting and Formatting

**Purpose**: Ruff lints and formats Python code. It replaces Black, isort, Flake8, and similar tools.

**Configuration**: Located in `pyproject.toml` under `[tool.ruff]`

**Enabled rules**:

The `select` list in `[tool.ruff.lint]` enables these rule families:

- `E`: pycodestyle errors
- `F`: pyflakes
- `I`: isort import sorting
- `UP`: pyupgrade
- `RUF`: ruff-specific rules
- `SIM`: flake8-simplify
- `TCH`: flake8-type-checking
- `PERF`: perflint
- `B006`: the one enabled rule from the flake8-bugbear family; it catches mutable default arguments

Ruff ignores `E501` (line length) because the formatter handles line lengths.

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

Do not regenerate the baseline to hide new errors. The baseline file's format is a ty preview feature; the locked ty version reads and writes it without `--preview`. When you upgrade ty, regenerate and review the baseline.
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

`scripts/` contains the standalone smoke and verification scripts:

- `smoke_clickhouse_async_sink.py` imports first-party workspace modules, so it runs in the workspace environment with `uv run python scripts/smoke_clickhouse_async_sink.py`.
- `check_proto_codegen.py` backs the `proto-codegen-fresh` pre-commit hook by comparing committed protobuf codegen against `tools/gen-protos.sh` output; run it with `uv run python scripts/check_proto_codegen.py`.
- `smoke_lang_detect_gil_heartbeat.py` is a PEP 723 script that depends only on lingua; it exercises the GIL-heartbeat gate for `SkywatchDetectLanguage` and runs with `uv run scripts/smoke_lang_detect_gil_heartbeat.py`.
- `smoke_public_boot.sh`, `verify_public_release.sh`, and `verify-freethreading.sh` are bash scripts.

`example_data/` holds the test data generation scripts:

- `atproto_fixtures.py` is a stdlib-only fixture emitter; run it with `uv run example_data/atproto_fixtures.py`, or let `scripts/smoke_public_boot.sh` invoke it.
- `generate_test_data.sh` is the legacy bash generator, paired with `template.json`.

The convention governs future standalone single-file scripts.

**Out of scope**: Git submodules (`sidecars/`). Each sidecar is a standalone multi-file project with its own `pyproject.toml` in the `skywatch-bsky/osprey-sidecars` repository.
