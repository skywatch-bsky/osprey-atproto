# Setup Guide

This guide provides comprehensive instructions for setting up a development environment for Osprey.

## Prerequisites

- **Operating System**: macOS, Linux, or Windows (with WSL recommended)
- **[Python](https://www.python.org/) 3.14 or higher** (check with `python --version`)
- **[Git](https://git-scm.com/)** for version control
- **[uv](https://docs.astral.sh/uv/)** for Python package management

## Project Setup

### 1. Clone the Repository

```bash
git clone git@github.com:roostorg/osprey.git
cd osprey
```

### 2. Install Dependencies

```bash
# Install all dependencies including development tools
uv sync
```

This command will:

- Create a virtual environment automatically
- Install all production dependencies
- Install development dependencies (ruff, ty, pre-commit) automatically
- Use the locked versions from `uv.lock` for reproducible builds

**Note**: `uv sync` includes development dependencies by default. Use `uv sync --no-dev` if you only want production dependencies.

### 3. Set Up Pre-commit Hooks

```bash
uv run pre-commit install
```

This installs git hooks that automatically run code quality checks before each commit.

### 4. Verify Setup

Run these commands to ensure everything is working correctly:

```bash
# Check linting configuration
uv run ruff check

# Check formatting
uv run ruff format --diff

# Run type checking
uv run ty check

# Test pre-commit hooks
uv run pre-commit run --all-files
```

**Expected Results:**

- Ruff should report "All checks passed!" or show specific issues to fix
- MyPy should run without errors
- Pre-commit should run all hooks successfully

### 5. Getting Started

```bash
docker compose up -d
```

or using the wrapper script

```bash
./start.sh
```

This starts up many services, including:
- **Osprey Worker**: The main engine that processes input events given the rules and UDFs
  (runs the async runtime — see [Async Worker Runtime](async-worker-runtime.md))
  - **Test Data Producer**: Optional with `--profile test_data`
- **Kafka** (KRaft mode): Message streaming for user generated events
- **Postgres**: A database that the Worker uses for various reasons, such as the Postgres-backed Labels Service (in the example plugins)

Alternatively, you can start Osprey with `osprey-coordinator`, refer to the [Coordinator README](../example_docker_compose/run_osprey_with_coordinator/README.md) for more information

### 6. Access the Application

- Worker Service: [localhost:5001](http://localhost:5001)

## Plugins

In Osprey, UDFs and output sinks are designed to be easily portable. This is done through a plugin system based on pluggy. Our plugin package lives in `skywatch_plugins/`, see `skywatch_plugins/src/register_plugins.py`:

```python
@hookimpl_osprey
def register_udfs() -> Sequence[Type[UDFBase[Any, Any]]]:
    # Register custom user-defined functions

@hookimpl_osprey
def register_output_sinks(config: Config) -> Sequence[BaseOutputSink]:
    # Define output destinations
    # By default it prints the execution results to the console

@hookimpl_osprey
def register_ast_validators() -> None:
    # Register AST validators
```

## Rules

Rules are written in SML, the SkyWatch ruleset lives in the `skywatch_rules/` submodule (`skywatch-bsky/osprey-ruleset`) with YAML config, the rules are mounted to the worker processes when the containers start via environment variables. ex:

```bash
OSPREY_RULES=./skywatch_rules uv run python3.14 osprey_worker/src/osprey/worker/cli/sinks.py run-rules-sink
```

[More about rules →](rules.md)

## Release Process

Osprey uses [Semantic Versioning](https://semver.org/) (SemVer) with a 1.x.y series. This is a lightweight, bootstrap release process so downstream users can depend on version tags instead of commit hashes. The process may evolve as project usage grows.

### Patch releases (1.x.y)

Patch releases are backward-compatible fixes or small improvements already merged to `main`.

Cut a patch release when:

- Downstream users need a stable version tag, or
- Meaningful fixes have accumulated and CI is green

There is no fixed cadence; releases are event-driven.

### Patch release checklist

Before cutting a release:

- [ ] Code quality CI passing on `main` (see [Code Quality Checks](https://github.com/roostorg/osprey/actions))
- [ ] No breaking changes
- [ ] [CHANGELOG.md](../CHANGELOG.md) updated (if applicable)

### How to cut a release

1. Ensure the checklist above is satisfied.
2. In GitHub: **Releases** → **Draft a new release**.
3. Choose or create a tag `X.Y.Z` (e.g. `1.0.1`) from `main`.
4. Publish the release.

Publishing the release triggers existing automation:

- **osprey-rpc**: build and attach sdist (and zip) to the release ([release-osprey-rpc](https://github.com/roostorg/osprey/blob/main/.github/workflows/release-osprey-rpc.yml)).
- **Osprey Coordinator**: build and push Docker image to GHCR with version tags ([publish-coordinator-image](https://github.com/roostorg/osprey/blob/main/.github/workflows/publish-coordinator-image.yml)).

Downstreams can depend on version tags (e.g. `1.0.1`) instead of commit SHAs.

## Test Data

Generate sample JSON actions:
```bash
docker compose --profile test_data up osprey-kafka-test-data-producer -d
```

Produces user login events with timestamps, user IDs, and IP addresses to `osprey.actions_input` topic.

## Development Workflow

### Branch Management

- **Branch naming convention**: Use `github_username/description` format (e.g., `caidanw/feature-auth`, `caidanw/fix-database-timeout`)
- **Base branch**: Always branch from `main`
- **Create new branch**: `git checkout -b username/feature-name`

### Code Quality Standards

#### Automated Checks

Every commit automatically runs:

1. **Trailing whitespace removal**
2. **End-of-file fixing**
3. **YAML/JSON/TOML validation**
4. **Ruff linting and formatting**

#### Manual Checks

Before pushing, run:

```bash
# Comprehensive linting check
uv run ruff check

# Format all code
uv run ruff format

# Check all four workspace source trees against the committed baseline
uv run ty check

# Run all pre-commit hooks
uv run pre-commit run --all-files
```

### Commit Standards

Follow [Conventional Commits](https://www.conventionalcommits.org/) format:

```
feat: add user authentication system
fix: resolve database connection timeout
docs: update API documentation
refactor: simplify rule evaluation logic
```

**Examples:**

- `feat:` - New features
- `fix:` - Bug fixes
- `docs:` - Documentation changes
- `refactor:` - Code refactoring
- `test:` - Adding or updating tests
- `chore:` - Maintenance tasks

### Making Changes

1. **Create a new branch:**

   ```bash
   git checkout -b username/feature-name
   ```

2. **Make your changes**

3. **Run quality checks:**

   ```bash
   uv run ruff check --fix
   uv run ruff format
   ```

4. **Test your changes** (if tests exist)

5. **Commit your changes:**

   ```bash
   git add .
   git commit -m "feat: descriptive commit message"
   ```

   Pre-commit hooks will run automatically and may fix formatting issues.

6. **Push your branch:**

   ```bash
   git push origin username/feature-name
   ```

## Development Tools Overview

### Ruff - Linting and Formatting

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

### ty - Type Checking

Configure ty in the root `pyproject.toml` under `[tool.ty]`, with an explicit Python 3.14 target.
It checks all four workspace source directories, excluding tests and generated protobuf files.
`ty-baseline.json` records existing diagnostics. New diagnostics fail the check without disabling whole rules.

```bash
uv run ty check
```

After fixing existing diagnostics, update and review the baseline:

```bash
uv run ty check --update-baseline
uv run ty check
```

Do not update the baseline to hide new errors. Its format is a preview feature, so review regeneration after ty upgrades.
The locked ty version needs no `--preview` flag. See [tool details](development/tools.md#ty---type-checking) for scope and baseline policy.

### Pre-commit - Git Hooks

**Purpose**: Automated quality checks before commits

**Configuration**: Located in `.pre-commit-config.yaml`

**Commands**:

```bash
# Run all hooks on staged files
uv run pre-commit run

# Run all hooks on all files
uv run pre-commit run --all-files

# Run specific hook
uv run pre-commit run ruff

# Update hook versions
uv run pre-commit autoupgrade

# Bypass hooks (emergency only)
git commit --no-verify
```

### UV - Package Management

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

## Troubleshooting

### Common Issues

#### "uv: command not found"

**Solution**: Install uv using the installation script or pip:

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
# Then restart your terminal
```

#### Pre-commit hooks failing

**Solution**: Run hooks manually to see detailed errors:

```bash
uv run pre-commit run --all-files
```

#### MyPy errors on protobuf files

**Solution**: Protobuf generated files are excluded in configuration. If you see errors, check that files match the exclusion patterns in `pyproject.toml`.

#### Import errors during type checking

**Solution**: Ensure all dependencies are installed:

```bash
uv sync
```

### Getting Help

1. **Check this documentation** for common setup issues
2. **Review error messages** carefully - they often contain solutions
3. **Run commands with verbose flags** for more detailed output
4. **Check configuration files** (`pyproject.toml`, `.pre-commit-config.yaml`)

## Next Steps

- Check the [contributing guidelines](https://github.com/roostorg/.github/blob/main/CONTRIBUTING.md) for project-specific rules
- Explore the codebase structure in `osprey_worker/`, `osprey_common/`, and `osprey_rpc/`

## IDE Setup Recommendations

### VS Code

Install these extensions for the best development experience:

- **Python** (Microsoft)
- **Ruff** (Astral Software)
- **MyPy Type Checker** (Microsoft)

**Settings** (add to `.vscode/settings.json`):

```json
{
  "python.defaultInterpreterPath": ".venv/bin/python",
  "ruff.enable": true,
  "ruff.organizeImports": true,
  "python.analysis.typeCheckingMode": "basic"
}
```

This completes the development setup! You're now ready to contribute to Osprey.
