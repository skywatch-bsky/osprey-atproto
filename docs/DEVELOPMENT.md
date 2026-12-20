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
- ty should run without errors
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

Rules are written in SML with YAML config inside a ruleset directory. This repository ships `example_rules/`, the default public ruleset used by the compose stack. The worker resolves rules from `OSPREY_RULES_PATH`, which [entrypoint.sh](../entrypoint.sh) passes to `osprey-async-cli run` as `--rules-path` (default `./example_rules/`). To run your own ruleset, mount its directory and set `OSPREY_RULES_PATH` in the compose override; see [Substituting your own ruleset](../README.md#substituting-your-own-ruleset). The private production ruleset lives in its own repository, not in this fork.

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

Downstreams can depend on version tags (e.g. `1.0.1`) instead of commit SHAs.

## Test Data

Generate sample JSON actions:
```bash
docker compose --profile test_data up osprey-kafka-test-data-producer -d
```

Produces user login events with timestamps, user IDs, and IP addresses to `osprey.actions_input` topic.

## Development Workflow

See [Development Workflow](development/workflow.md) for branch management, code quality standards, commit standards, and the change workflow.

## Development Tools Overview

See [Development Tools Overview](development/tools.md) for Ruff, ty, pre-commit, uv, and single-file script conventions.

## Troubleshooting

See [Troubleshooting](development/troubleshooting.md) for common setup issues and fixes.

### Getting Help

1. **Check this documentation** for common setup issues
2. **Review error messages** carefully - they often contain solutions
3. **Run commands with verbose flags** for more detailed output
4. **Check configuration files** (`pyproject.toml`, `.pre-commit-config.yaml`)

## Next Steps

- Check the [contributing guidelines](https://github.com/roostorg/.github/blob/main/CONTRIBUTING.md) for project-specific rules
- Explore the codebase structure in `osprey_worker/`, `osprey_rpc/`, and `skywatch_plugins/`

## IDE Setup Recommendations

See [IDE Setup Recommendations](development/ide.md) for editor setup.

This completes the development setup! You're now ready to contribute to Osprey.
