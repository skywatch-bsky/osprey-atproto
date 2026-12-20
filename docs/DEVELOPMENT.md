# Development setup

This guide sets up a development environment for this fork, `skywatch-bsky/osprey-atproto`. To install and run the public stack, start with [Install and run](https://github.com/skywatch-bsky/osprey-atproto#install-and-run) in the root README.

Some guides in this book inherit workflows from the upstream ROOST project. The pages under `development/` match this fork's tooling. Verify commands against this repository before you rely on them.

## Prerequisites

- macOS, Linux, or Windows with WSL
- [Python](https://www.python.org/) 3.14 or higher. The repository pins 3.14 in `.python-version`.
- [Git](https://git-scm.com/) for version control
- [uv](https://docs.astral.sh/uv/) for Python package management
- Docker with Compose, for the service stack

## Set up the repository

1. Clone the repository:

   ```bash
   git clone https://github.com/skywatch-bsky/osprey-atproto.git
   cd osprey-atproto
   ```

2. Install the dependencies:

   ```bash
   uv sync
   ```

   This creates a virtual environment and installs the locked versions from `uv.lock`. The default dependency groups include the development tools: `ruff`, `ty`, `pre-commit`, `pytest-asyncio`, and `hypothesis`.

   **Note**: `uv sync` includes development dependencies by default. Use `uv sync --no-dev` if you only want production dependencies.

3. Install the git hooks:

   ```bash
   uv run pre-commit install
   ```

   This makes git run the pre-commit checks before each commit.

4. Verify the setup from the repository root:

   ```bash
   uv run ruff check
   uv run ruff format --diff
   uv run ty check
   uv run pre-commit run --all-files
   ```

   All four commands should pass on a clean checkout. Run them again before you push.

## Run the stack

`docker compose up` starts the worker and its supporting services. The root README covers provisioning `.env`, initializing the `sidecars` submodule, and what to expect after boot:

- [Install and run](https://github.com/skywatch-bsky/osprey-atproto#install-and-run)

The worker runs the async runtime. See [Async Worker Runtime](async-worker-runtime.md) for how it executes rules, UDFs, and output sinks.

If another deployment already runs from a different checkout of this repository, do not run `docker compose up` or `docker compose down` from your checkout. The Compose files use fixed container names and host ports. For isolated verification, use `./scripts/smoke_public_boot.sh`; see [Test and check changes](https://github.com/skywatch-bsky/osprey-atproto#test-and-check-changes) in the root README.

## Plugins

UDFs, output sinks, and UDF helpers register through pluggy hook implementations. This fork uses the async registration surface in `skywatch_plugins/src/register_async_plugins.py`; it is the only registration surface, because the sync adaptor was removed. The hooks carry the `@hookimpl_osprey_async` decorator. The simplified signatures:

```python
@hookimpl_osprey_async
def register_udfs() -> Sequence[Type[UDFBase[Any, Any]]]:
    # Return the UDF classes the worker loads.

@hookimpl_osprey_async
def register_async_output_sinks(config: Config) -> Sequence[AsyncBaseOutputSink]:
    # Return the async sinks that receive execution results.

@hookimpl_osprey_async
def register_udf_helpers(config: Config) -> Sequence[tuple[Type[UDFBase[Any, Any]], Any]]:
    # Bind services to UDFs, such as the async labels service used by HasLabel.
```

The real file also wires sinks and helpers to configuration values. Domain notes live in `skywatch_plugins/src/services/AGENTS.md`, `skywatch_plugins/src/output_sinks/AGENTS.md`, and `skywatch_plugins/src/udfs/AGENTS.md`.

## Rules

Rules are written in SML with YAML config inside a ruleset directory. This repository ships `example_rules/`, the default public ruleset used by the compose stack. The worker resolves rules from `OSPREY_RULES_PATH`, which [entrypoint.sh](https://github.com/skywatch-bsky/osprey-atproto/blob/main/entrypoint.sh) passes to `osprey-async-cli run` as `--rules-path` (default `./example_rules/`). To run your own ruleset, mount its directory and set `OSPREY_RULES_PATH` in the compose override; see [Substituting your own ruleset](https://github.com/skywatch-bsky/osprey-atproto#substituting-your-own-ruleset). The private production ruleset lives in its own repository, not in this fork.

[More about rules →](rules.md)

## Releases

This fork keeps the upstream bootstrap release process: [Semantic Versioning](https://semver.org/) with a `1.x.y` series, so downstream users can depend on version tags instead of commit hashes. There is no fixed cadence; releases are event-driven.

### Release checklist

- [ ] The Code Quality Checks workflow passes on `main` ([Actions](https://github.com/skywatch-bsky/osprey-atproto/actions/workflows/code-quality.yml))
- [ ] No breaking changes
- [ ] [CHANGELOG.md](https://github.com/skywatch-bsky/osprey-atproto/blob/main/CHANGELOG.md) is updated, if applicable

### Cut a release

1. In GitHub, open **Releases** and select **Draft a new release**.
2. Choose or create a tag `X.Y.Z` (for example `1.0.1`) from `main`.
3. Publish the release.

Publishing triggers the release automation in this fork:

- [release-osprey-rpc.yml](https://github.com/skywatch-bsky/osprey-atproto/blob/main/.github/workflows/release-osprey-rpc.yml) builds the `osprey_rpc` sdist and a zip, and attaches both to the release.

The [Release Contract workflow](https://github.com/skywatch-bsky/osprey-atproto/blob/main/.github/workflows/release-contract.yml) runs the public contract tests on every pull request and push to `main`.

## Test data

To generate optional legacy sample events in a test deployment:

```bash
docker compose --profile test_data up kafka-test-data-producer -d
```

The producer sends one synthetic event per second to the `osprey.actions_input` topic. Each event is a `create_post` action with post text, a user ID, an IP address, and a timestamp, generated from the templates in [example_data/](https://github.com/skywatch-bsky/osprey-atproto/tree/main/example_data). For AT Protocol-shaped fixtures for the example rules, use `example_data/atproto_fixtures.py`. Review the active rules and output sinks before sending sample events.

## Development workflow

See [Development Workflow](development/workflow.md) for branch management, code quality standards, commit standards, and the change workflow.

## Development tools overview

See [Development Tools Overview](development/tools.md) for Ruff, ty, pre-commit, uv, and single-file script conventions.

## Troubleshooting

See [Troubleshooting](development/troubleshooting.md) for common setup issues and fixes.

### Getting help

1. Check this documentation for common setup issues.
2. Read the error message. It often names the failing command or file.
3. Run the failing command with verbose flags for more output.
4. Check the configuration files: `pyproject.toml`, `.pre-commit-config.yaml`, and `docker-compose.yaml`.

## Next steps

- Explore the code: `osprey_worker/` (rules engine and async runtime), `osprey_rpc/` (protobuf definitions), `skywatch_plugins/` (UDFs, services, sinks), and `example_rules/` (default ruleset).
- Read the [IDE setup](development/ide.md) recommendations.
