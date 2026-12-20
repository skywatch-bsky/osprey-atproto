# Osprey for AT Protocol

Osprey for AT Protocol is a fork of [ROOST's Osprey](https://github.com/roostorg/osprey) for platform operators and moderation teams. It evaluates AT Protocol events with SML rules and user-defined functions. Output sinks record results or apply moderation actions.

## Install and run

This repository runs services in Docker containers. It does not include a desktop application or a web UI.

You need Git, Docker with the Compose plugin, and an internet connection. You do not need local Python tools or a moderation account for this setup.

**Use a machine without another Osprey deployment.** The default Compose file uses fixed container names and host ports. For a shared machine, use the [isolated check](#test-and-check-changes) instead.

1. Open a terminal in the directory where you want the source checkout.
2. Clone the public repository:

   ```sh
   git clone https://github.com/skywatch-bsky/osprey-atproto
   ```

3. Enter the repository root:

   ```sh
   cd osprey-atproto
   ```

4. Initialize the public statistical-services submodule:

   ```sh
   git submodule update --init sidecars
   ```

   This submodule supplies six statistical services. Custom rulesets live outside this repository; see [Substituting your own ruleset](#substituting-your-own-ruleset).

5. Copy the environment template:

   ```sh
   cp .env.example .env
   ```

   The [.env.example](.env.example) defaults support local evaluation without edits. Compose reads `.env` automatically. Git ignores `.env` to keep local credentials outside version control.

   The template contains local development database passwords and placeholder labeler credentials. Leave those placeholders unchanged for this setup. Label effects stay `PLANNED` in execution results and never send to Ozone.

6. Start the stack:

   ```sh
   docker compose up
   ```

7. Check the worker log for the selected rules path:

   ```text
   Rules path: ./example_rules/
   ```

   This message confirms the worker selected the public ruleset. It does not confirm that every service is healthy. The terminal shows service logs, not a web UI.

8. To stop the foreground stack, press Ctrl+C.

The default stack reads live public events. The example rules use fictional patterns and lists, but their language-detection and velocity rules evaluate real events. See the [example rules guide](example_rules/README.md) for details.

## Developer setup

Use Python **3.14 or higher** with the GIL enabled and [uv](https://docs.astral.sh/uv/). The [.python-version](.python-version) file selects Python **3.14**. You also need Git and Docker with Compose.

The [development guide](docs/DEVELOPMENT.md) covers macOS, Linux, and Windows. It recommends WSL for Windows. Some commands describe upstream workflows. Use the source URL and runtime commands in this README for this fork.

1. Complete steps 1–5 of [Install and run](#install-and-run) to prepare the source and `.env`.
2. From the `osprey-atproto` repository root, install the Python dependencies:

   ```sh
   uv sync
   ```

3. Start the development stack:

   ```sh
   docker compose up
   ```

   The worker log shows `Rules path: ./example_rules/`. Press Ctrl+C to stop the foreground stack.

The root [pyproject.toml](pyproject.toml) defines three uv workspace members: `osprey_worker`, `osprey_rpc`, and `skywatch_plugins`. Its default dependency groups include development tools.

Compose starts the worker and these supporting services:

- Kafka, PostgreSQL (`postgresosprey`), ClickHouse, and Redis.
- `clickhouse-init`, which applies the execution-result schema from [clickhouse-init/](clickhouse-init/).
- `snowflake-id-worker`, `at-kafka` for the public firehose, and `label-consumer`.
- Six statistical services from `sidecars/` (their schema applies from `sidecars/clickhouse-init/` in the submodule; opt-in install).

Compose supplies these services for development. You do not need separate local installations. The stack does not include MinIO or another S3-compatible storage service.

### Optional credentials and models

The example classifiers have no local checkpoints or remote URLs by default. The worker does not load classifier models or send text to scoring services. `OSPREY_BLUESKY_PDS_URL` defaults to `https://bsky.social`.

**Before enabling label emission, review the active rules and output sinks. They can apply moderation actions to external services.**

For label emission, supply these values in `.env`:

| Setting | Required value |
| --- | --- |
| `OSPREY_BLUESKY_LABELER_DID` | Your labeler account's decentralized identifier (DID). The account needs Ozone moderation permissions. |
| `OSPREY_BLUESKY_IDENTIFIER` | Your labeler account's handle. |
| `OSPREY_BLUESKY_PASSWORD` | An app password for that account. |
| `OSPREY_BLUESKY_PDS_URL` | The personal data server (PDS) URL that authenticates that account. |

`LABEL_VALUE_SOURCE_DIDS` controls trusted label sources for reads, not the identity that emits labels. Its public defaults match [labelers.yaml](labelers.yaml). Keep both files aligned when changing trusted sources.

Configure `ClassifierScore` in your ruleset’s `config/classifiers.yaml`. The [example registry](example_rules/config/classifiers.yaml) shows each backend. For HTTP, set `url`. For an LLM or System One service, set `base_url`. If the service requires a key, pass it to the worker through the environment variable named by `api_key_env`. Do not put the key in the ruleset.

For local classifiers, [stage the checkpoints](models/README.md) in the configured directories. The example local classifiers need no configuration change.

Before exposing database ports beyond localhost, replace the development database passwords in `.env`. The template sets `TAILNET_IP=127.0.0.1` for the optional override's ClickHouse bindings.

Compose mounts `models/` read-only into worker containers. Git ignores local checkpoints. The source checkout does not contain them.

### Test and check changes

1. Run the workspace test suites from the repository root:

   ```sh
   uv run pytest
   ```

2. Run the public-release contract tests:

   ```sh
   uv run pytest tests/test_compose_secrets.py tests/test_example_rules.py
   ```

   These tests need explicit paths because the default pytest configuration excludes root `tests/`.

3. Run the lint check:

   ```sh
   uv run ruff check
   ```

4. Check formatting:

   ```sh
   uv run ruff format --diff
   ```

5. Run the type check:

   ```sh
   uv run ty check
   ```

See the [Python verification notes](docs/development/python-314-verification.md) for test scope and limitations.

For an isolated end-to-end check, run:

```sh
./scripts/smoke_public_boot.sh
```

The script tests a `git archive` snapshot of HEAD, not uncommitted changes. It starts only the smoke-test services in an isolated Docker stack. It checks fixture rule outcomes in ClickHouse, then removes its containers and volumes. It checks that existing Docker resources remain unchanged. It requires Bash, Git, Docker with Compose, and Python 3. Python needs PyYAML, or uv must be available to supply it.

Use this script when another deployment already runs on the machine. The unmodified Compose configuration uses fixed container names and host ports.

For optional legacy sample events in a test deployment, run:

```sh
docker compose --profile test_data up kafka-test-data-producer -d
```

The producer uses [example_data/](example_data/). The separate [atproto_fixtures.py](example_data/atproto_fixtures.py) provides deterministic AT Protocol fixtures for the example rules. Review the active rules and sinks before sending sample events.

## Runtime and repository layout

[entrypoint.sh](entrypoint.sh) starts `osprey-async-cli` with Kafka input and the SkyWatch plugins. The worker reads `OSPREY_RULES_PATH`, which defaults to `./example_rules/`. See [Async worker runtime](docs/async-worker-runtime.md) for the runtime contract.

| Path | Role |
| --- | --- |
| [osprey_worker/](osprey_worker/) | Async worker runtime, rules engine, compiler, and shared worker libraries. |
| [skywatch_plugins/](skywatch_plugins/) | AT Protocol functions, services, and output sinks. |
| [example_rules/](example_rules/) | Default public ruleset with fictional patterns and capability examples. |
| `sidecars/` | Six statistical services in a public submodule, outside the uv workspace; their ClickHouse schema lives in `sidecars/clickhouse-init/`. |
| [clickhouse-init/](clickhouse-init/) | Execution-result schema for the worker. |
| [example_data/](example_data/) | Sample events, data producers, and deterministic AT Protocol fixtures. |
| [scripts/](scripts/) | Calibration and verification scripts. |
| [models/README.md](models/README.md) | Local checkpoint provenance and preparation. |
| [proto/](proto/) and [osprey_rpc/](osprey_rpc/) | Protobuf definitions and generated Python RPC modules. |

## Substituting your own ruleset

1. Copy the override template:

   ```sh
   cp docker-compose.override.yaml.example docker-compose.override.yaml
   ```

2. Keep only the override settings your deployment needs.
3. Set the worker volume mount to your ruleset directory.
4. Set `OSPREY_RULES_PATH` to the matching path inside the container.
5. Declare every emitted label in your ruleset's `config/labels.yaml`.

Use [example_rules/](example_rules/) as the directory-layout reference, including its `main.sml` entry point and models. The override template also includes optional worker replicas, local checkpoints, and network bindings.

The [.env.example](.env.example) file sets `OSPREY_RULES_PATH=./example_rules/`. The base Compose file also sets this value directly in the worker environment. Changing `.env` alone does not replace that setting. Use the override to change both the worker setting and its volume mount.

Git ignores `docker-compose.override.yaml`. Plain `docker compose up` merges this file automatically. Commands with explicit `-f` options must list the override explicitly.

## Operator deployment

The operator configuration uses a private ruleset, 12 worker replicas, tailnet ClickHouse bindings, and local scorer checkpoints. It requires access to the private rules repository.

Before deployment, prepare `.env` and `docker-compose.override.yaml` for the operator environment. Use [.env.example](.env.example) and [docker-compose.override.yaml.example](docker-compose.override.yaml.example) as references.

To update that deployment from its repository root, run:

```sh
git pull && git submodule update --init sidecars && docker compose up -d --build
```

For configuration checks without starting services, run:

```sh
./scripts/smoke_public_boot.sh --operator-mode
```

This checks the private ruleset mount, worker replicas, tailnet bindings, and interpolated credentials.

## Documentation and generated files

The documentation source is [docs/](docs/). [book.toml](book.toml) configures the mdBook site, and [docs/SUMMARY.md](docs/SUMMARY.md) defines its contents. Some inherited documentation describes upstream workflows. Check its commands against this fork's configuration before use.

After changing protobuf definitions in `proto/`, run this command from the repository root:

```sh
./gen-protos.sh
```

The script uses `grpc_tools.protoc` through uv and writes generated Python modules to `osprey_rpc/src/`.

## Upstream and license

This repository is a fork of [ROOST's Osprey](https://github.com/roostorg/osprey).

Discord originally developed Osprey as an event-stream safety rules engine. This fork adds the SkyWatch AT Protocol deployment, plugins, rules integration, and statistical services.

See [LICENSE.md](LICENSE.md) for the Apache-2.0 license terms.
