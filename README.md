# Osprey for AT Protocol

Osprey for AT Protocol is a fork of [ROOST's Osprey](https://github.com/roostorg/osprey) for platforms and moderation teams. It evaluates AT Protocol events with SML rules and user-defined functions. Output sinks record results or apply moderation actions.

## Install and run

You need Git, Docker with the Compose plugin, and an internet connection. Use a terminal on Linux, macOS, or Windows with WSL. You do not need Python, a moderation account, or the optional statistical services.

Use a machine without another Osprey deployment. The public configuration uses fixed container names and host ports.

1. Open a terminal in the folder where you want to keep the project.
2. Download the source:

   ```sh
   git clone https://github.com/skywatch-bsky/osprey-atproto
   ```

3. Enter the project folder:

   ```sh
   cd osprey-atproto
   ```

4. Copy the [Compose template](docker-compose.yaml.example):

   ```sh
   cp docker-compose.yaml.example docker-compose.yaml
   ```

5. Copy the [environment template](.env.example) and restrict access to the copy:

   ```sh
   cp .env.example .env
   chmod 600 .env
   ```

   Keep the example settings for this local run. Do not add moderation credentials. Do not overwrite either local file when updating an existing deployment.

6. Start the services:

   ```sh
   docker compose up
   ```

7. Look for `Rules path: ./example_rules/` in the terminal. This confirms that the worker selected the [example rules](example_rules/README.md). The worker reads public events. The terminal shows service logs, not a web interface.
8. Press Ctrl+C to stop the services.

## System requirements

The public default stack requires at least **64 GB RAM, 16 CPU cores, and an xfs filesystem**. These figures apply to the Compose topology with 12 `osprey-worker` replicas and 24 partitions for each Kafka topic, as configured in [`docker-compose.yaml.example`](docker-compose.yaml.example). For more detail about the worker runtime, see the [async runtime guide](docs/integration/async-runtime.md).

## Developer setup

1. Follow steps 1–5 of [Install and run](#install-and-run) to prepare the checkout and local settings.
2. Use Python 3.14 with the GIL enabled and [uv](https://docs.astral.sh/uv/). Install the workspace dependencies from the project folder:

   ```sh
   uv sync
   ```

3. Run the workspace tests:

   ```sh
   uv run pytest
   ```

   [pyproject.toml](pyproject.toml) selects tests in `osprey_worker`, `osprey_rpc`, and `skywatch_plugins`. Pass paths explicitly to test files under `tests/`.

4. Check the code before submitting changes:

   ```sh
   uv run ruff check
   uv run ruff format --diff
   uv run ty check
   ```

Use `docker compose up --build` on a dedicated machine to build and run the development stack. Compose starts Kafka, PostgreSQL, ClickHouse, and Redis. It also initializes the ClickHouse schema. For container tests, [run-tests.sh](run-tests.sh) combines your local Compose file with [docker-compose.test.yaml](docker-compose.test.yaml):

```sh
./run-tests.sh
```

## Migrate trusted label sources

`HasLabel` checks labels from trusted sources. The worker selects read sources in this order:

1. `LABEL_VALUE_SOURCE_DIDS`: a JSON array of trusted labeler identifiers (DIDs). Keep the list aligned with [labelers.yaml](labelers.yaml), which controls label collection. This list replaces `OSPREY_LABELER_DIDS`.
2. `OSPREY_BLUESKY_LABELER_DID`: the single labeler that emits labels. The worker trusts this source when the value is a valid DID and no explicit source list applies.

If none supplies a source, the worker trusts no labels.

For an existing deployment, update **both** `.env` and the worker environment in your local Compose files. Compare your worker settings with [docker-compose.yaml.example](docker-compose.yaml.example). Adding a setting to `.env` alone does not pass it into the worker. If reads relied on the removed built-in fallback DID, add that DID to `LABEL_VALUE_SOURCE_DIDS`. Recreate the worker after changing its environment.

## Configure rules and moderation actions

The public worker uses `./example_rules/`. For a custom ruleset, create a `docker-compose.override.yaml` beside your `docker-compose.yaml`; Compose merges it automatically into plain `docker compose` commands. In that override, mount the rules directory and set `OSPREY_RULES_PATH` to its path inside the container. Declare each label in the ruleset’s `config/labels.yaml`.

Review the active rules and output sinks before adding real credentials. Ozone sinks can apply moderation actions. Set `OSPREY_BLUESKY_LABELER_DID`, `OSPREY_BLUESKY_IDENTIFIER`, `OSPREY_BLUESKY_PASSWORD`, and `OSPREY_BLUESKY_PDS_URL` for the authorized account. Git ignores `.env`. Do not commit credentials. Replace development database passwords before exposing database ports beyond localhost.

The [classifier registry](example_rules/config/classifiers.yaml) lists the example scoring services and local models. See [model preparation](models/README.md) before enabling a local classifier.

## Documentation

Start with the [documentation guide](docs/README.md) or read [how to update the docs](docs/docs.md). Read the Markdown files directly in the repository.

## Getting help

Bugs, feature ideas, and documentation problems go to the [issue tracker](https://github.com/skywatch-bsky/osprey-atproto/issues). Use the [Bug report form](https://github.com/skywatch-bsky/osprey-atproto/issues/new?template=bug_report.yml) or the [Feature request form](https://github.com/skywatch-bsky/osprey-atproto/issues/new?template=feature_request.md) so reports carry the details maintainers need. The full list of channels, including documentation fixes and the sidecar boundary, is in [Getting help](docs/support.md).

Security vulnerabilities are never reported in a public issue. Follow [SECURITY.md](SECURITY.md) and use GitHub's private vulnerability reporting.

See [LICENSE.md](LICENSE.md) for the Apache-2.0 license terms.
