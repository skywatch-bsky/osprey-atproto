# Development setup

This guide sets up a local development environment for `skywatch-bsky/osprey-atproto`. If you only want to install and run the public stack, start with [Install and run](https://github.com/skywatch-bsky/osprey-atproto/blob/main/README.md#install-and-run) in the root README.

The pages under `development/` match this fork's tooling. Verify commands against the repository before relying on them.

## Prerequisites

- macOS, Linux, or Windows with WSL
- [Python](https://www.python.org/) 3.14 or higher (pinned to 3.14 in [`.python-version`](https://github.com/skywatch-bsky/osprey-atproto/blob/main/.python-version))
- [Git](https://git-scm.com/)
- [uv](https://docs.astral.sh/uv/) for Python package management
- Docker with the Compose plugin, for the service stack

## Set up the repository

1. Clone the repository:

   ```bash
   git clone https://github.com/skywatch-bsky/osprey-atproto.git
   cd osprey-atproto
   ```

2. Install dependencies from `uv.lock`:

   ```bash
   uv sync
   ```

   `uv sync` creates a virtual environment and installs development dependencies (`ruff`, `ty`, `pre-commit`, `pytest-asyncio`, and `hypothesis`) by default. Pass `--no-dev` if you only need runtime dependencies.

3. Install the git hooks so pre-commit checks run before each commit:

   ```bash
   uv run pre-commit install
   ```

4. Verify the setup from the repository root:

   ```bash
   uv run ruff check
   uv run ruff format --diff
   uv run ty check
   uv run pre-commit run --all-files
   ```

   All four commands pass on a clean checkout. Run them again before pushing changes.

## Run the stack

`docker compose up` starts the worker and its supporting services. [Install and run](https://github.com/skywatch-bsky/osprey-atproto/blob/main/README.md#install-and-run) in the root README covers copying `docker-compose.yaml.example` and `.env.example`, and what to expect after boot; you do not need the optional statistical services to run the stack.

The worker executes on the asyncio runtime. See [Async Runtime](development/async-runtime.md) for startup, concurrency, acknowledgement, and sink behavior.

Do not run `docker compose up` or `docker compose down` from a second checkout while another deployment runs on the same host, because the Compose files use fixed container names and host ports. For isolated Docker verification, run `./scripts/smoke_public_boot.sh`. For local workspace and container test commands, see [Developer setup](https://github.com/skywatch-bsky/osprey-atproto/blob/main/README.md#developer-setup) in the root README.

## Plugins

UDFs, output sinks, UDF helpers, AST validators, and action proto deserializers register through pluggy hook implementations in the `osprey_async_plugin` entry-point group. This fork uses the async registration surface in [`skywatch_plugins/src/register_async_plugins.py`](https://github.com/skywatch-bsky/osprey-atproto/blob/main/skywatch_plugins/src/register_async_plugins.py); the sync adaptor was removed.

The async hook specification in [`osprey_worker/src/osprey/async_worker/adaptor/hookspecs.py`](https://github.com/skywatch-bsky/osprey-atproto/blob/main/osprey_worker/src/osprey/async_worker/adaptor/hookspecs.py) defines five hooks: `register_udfs`, `register_async_output_sinks`, `register_udf_helpers`, `register_ast_validators`, and `register_action_proto_deserializer`. Implementations carry the `@hookimpl_osprey_async` decorator. Simplified signatures for the three hooks used by `skywatch_plugins`:

```python
@hookimpl_osprey_async
def register_udfs() -> Sequence[Type[UDFBase[Any, Any]]]:
    # Return the UDF classes the worker loads.

@hookimpl_osprey_async
def register_async_output_sinks(config: Config) -> Sequence[AsyncBaseOutputSink]:
    # Return the async sinks that receive execution results.

@hookimpl_osprey_async
def register_udf_helpers(config: Config) -> Sequence[tuple[Type[UDFBase[Any, Any]], Any]]:
    # Bind runtime helpers to UDFs, such as AsyncLocalDbLabelsService for HasLabel.
```

See [Integrations](integration/integrations.md) for the plugin authoring guide, and check domain contracts in [`skywatch_plugins/src/services/AGENTS.md`](https://github.com/skywatch-bsky/osprey-atproto/blob/main/skywatch_plugins/src/services/AGENTS.md), [`skywatch_plugins/src/output_sinks/AGENTS.md`](https://github.com/skywatch-bsky/osprey-atproto/blob/main/skywatch_plugins/src/output_sinks/AGENTS.md), and [`skywatch_plugins/src/udfs/AGENTS.md`](https://github.com/skywatch-bsky/osprey-atproto/blob/main/skywatch_plugins/src/udfs/AGENTS.md).

## Rules

Rules are written in SML with YAML configuration inside a ruleset directory. This repository ships [`example_rules/`](https://github.com/skywatch-bsky/osprey-atproto/blob/main/example_rules/README.md) as the default public ruleset. The worker resolves rules from `OSPREY_RULES_PATH`, which [`entrypoint.sh`](https://github.com/skywatch-bsky/osprey-atproto/blob/main/entrypoint.sh) passes to `osprey-async-cli run` as `--rules-path` (default `./example_rules/`).

To run a custom ruleset, mount its directory and set `OSPREY_RULES_PATH` in your local Compose configuration; see [Configure rules and moderation actions](https://github.com/skywatch-bsky/osprey-atproto/blob/main/README.md#configure-rules-and-moderation-actions) in the root README. Production rulesets live in a separate private repository, not in this fork.

See [Writing Rules](rules/index.md) for SML syntax, examples, and configuration.

## Releases

This fork uses [Semantic Versioning](https://semver.org/) on a `1.x.y` series so downstream users can depend on version tags instead of commit hashes. Releases are event-driven with no fixed schedule.

### Release checklist

- [ ] The Code Quality Checks workflow passes on `main` ([`.github/workflows/code-quality.yml`](https://github.com/skywatch-bsky/osprey-atproto/blob/main/.github/workflows/code-quality.yml))
- [ ] No breaking changes
- [ ] Release notes are drafted, if applicable

### Cut a release

1. Open **Releases** in GitHub and select **Draft a new release**.
2. Choose or create a tag `X.Y.Z` (for example `1.0.1`) from `main`.
3. Publish the release.

Publishing triggers [`.github/workflows/release-osprey-rpc.yml`](https://github.com/skywatch-bsky/osprey-atproto/blob/main/.github/workflows/release-osprey-rpc.yml), which builds the `osprey_rpc` sdist and zip archive and attaches both to the release. [`.github/workflows/release-contract.yml`](https://github.com/skywatch-bsky/osprey-atproto/blob/main/.github/workflows/release-contract.yml) runs the public release contract tests on every pull request and push to `main`.

## Test data

To generate optional synthetic events in a test deployment:

```bash
docker compose --profile test_data up kafka-test-data-producer -d
```

The `kafka-test-data-producer` service sends one legacy-shaped `create_post` event per second from [`example_data/template.json`](https://github.com/skywatch-bsky/osprey-atproto/blob/main/example_data/template.json) to `osprey.actions_input` (this legacy shape does not exercise the example ruleset).

For deterministic AT Protocol-shaped fixtures that exercise the example ruleset, run [`example_data/atproto_fixtures.py`](https://github.com/skywatch-bsky/osprey-atproto/blob/main/example_data/atproto_fixtures.py):

```bash
uv run example_data/atproto_fixtures.py --list  # fixture summary
uv run example_data/atproto_fixtures.py         # JSONL to stdout
```

`atproto_fixtures.py` writes JSONL to stdout and does not publish to Kafka on its own; pipe its output into a Kafka console producer targeting `osprey.actions_input` if you want the worker to evaluate those events. Review the active rules and output sinks before sending sample events.

## Development guides

- [Development Workflow](development/workflow.md) — worktree and branch workflow, quality gates, and testing.
- [Development Tools Overview](development/tools.md) — Ruff, ty, pre-commit, uv, and script conventions.
- [Troubleshooting](development/troubleshooting.md) — common setup and runtime failures and fixes.
- [IDE Setup](development/ide.md) — VS Code configuration aligned with the CLI gates.
- [Async Runtime](development/async-runtime.md) — startup, concurrency, Kafka acknowledgement, and sink execution.
- [Python 3.14 Verification](development/python-314-verification.md) — dated verification record for the Python 3.14 migration.

For engine and integration topics, see [Concepts](concepts.md), [Writing Rules](rules/index.md), and [Integration Guide](integration/index.md).

## Getting help

1. Check [Troubleshooting](development/troubleshooting.md) for common setup issues.
2. Re-run the failing command with verbose flags for more output.
3. Inspect [`pyproject.toml`](https://github.com/skywatch-bsky/osprey-atproto/blob/main/pyproject.toml), [`.pre-commit-config.yaml`](https://github.com/skywatch-bsky/osprey-atproto/blob/main/.pre-commit-config.yaml), and your local `docker-compose.yaml`.

## Next steps

- Explore the workspace: `osprey_worker/` (rules engine and async runtime), `osprey_rpc/` (protobuf definitions), `skywatch_plugins/` (UDFs, services, sinks), and `example_rules/` (default ruleset).
- Configure your editor with [IDE Setup](development/ide.md).
