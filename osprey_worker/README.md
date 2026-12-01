# Osprey worker

This workspace member provides the Osprey rules engine and worker libraries for SkyWatch developers and operators. `osprey.async_worker` is the sole deployed worker runtime. The `osprey.worker` package supplies compatibility types and shared configuration, instrumentation, storage, sink, and acknowledgement contracts. It is not a second production executor.

## Install and run

There is no standalone end-user installation for this member. Operators run the worker as part of the repository's configured service stack.

Follow the repository's [setup and deployment instructions](../README.md#developer-setup) for prerequisites, configuration, startup, and shutdown. Review rules and output sinks before starting services. They can apply moderation actions to external services.

To change or test the worker, follow [Developer setup](#developer-setup).

## Developer setup

Use Python 3.14 or higher with the GIL enabled, [uv](https://docs.astral.sh/uv/), and Git. Deployment also requires Docker with Compose. See the [development guide](../docs/DEVELOPMENT.md) for platform-specific setup.

1. Get the source from [the public repository](https://github.com/skywatch-bsky/osprey-atproto), and initialize the public sidecars submodule (`git submodule update --init sidecars`).
2. Open a terminal in the repository root, not the `osprey_worker` directory.
3. Install the locked workspace environment:

   ```sh
   uv sync --locked
   ```

The root [pyproject.toml](../pyproject.toml) includes the common and development dependency groups by default. The member [pyproject.toml](pyproject.toml) defines both command-line entry points. `osprey-async-cli` runs the worker. `osprey-cli` publishes rules.

For a configured local deployment, follow the [stack configuration instructions](../README.md#configure-and-start-the-stack), then run:

```sh
docker compose up
```

The terminal shows service logs. Press Ctrl+C to stop the foreground stack. Keep credentials outside version control. The linked instructions cover required services, environment variables, and local model files.

### Test and check changes

Run the member suite from the repository root:

```sh
uv run pytest osprey_worker -q
```

This includes tests nested under the source tree. Some legacy storage tests require the repository's Postgres test configuration. Startup-audit tests require initialized rules data.

The async-runtime and worker property suites use local fakes and do not require Kafka, Pub/Sub, Redis, or Postgres services. The rules-data requirement still applies to startup-audit tests.

See the [Python verification notes](../docs/development/python-314-verification.md) for known suite limitations. A successful test run ends with a pytest summary and no failures or errors.

Run the workspace tests and worker lint and format checks from the repository root:

```sh
uv run pytest
uv run ruff check --no-fix osprey_worker
uv run ruff format --diff osprey_worker
```

### Worker property tests

The root pytest configuration registers two Hypothesis profiles. It automatically marks tests under `osprey_worker/tests/property` with `property`. Health checks remain enabled.

Each generated async example owns fresh fake state and uses event handshakes. Bounded watchdogs diagnose nontermination. They do not determine ordering or success.

Run the deterministic routine profile with a 50-example limit per property:

```sh
HYPOTHESIS_PROFILE=routine uv run pytest osprey_worker/tests/property -m property -q
```

Run discovery with a 500-example limit per property and no Hypothesis deadline:

```sh
HYPOTHESIS_PROFILE=discovery uv run pytest osprey_worker/tests/property -m property -q
```

Discovery uses the persistent local `.hypothesis/` example database. Keep that directory while investigating a failure.

To replay a failure, rerun the printed pytest node ID with the same profile. If Hypothesis prints `@reproduce_failure(...)`, temporarily add that decorator with the same Hypothesis version.

Promote every confirmed failure to an ordinary deterministic regression:

1. Reduce the generated trace to a readable example.
2. Add a non-Hypothesis test with explicit expected behavior.
3. Prove it fails against the unmodified production revision for the claimed reason.
4. Apply the smallest complete fix.
5. Prove the same test passes.
6. Remove temporary replay decorators.
7. Rerun the originating property family and the member suite.

Do not replace event handshakes with real-time sleeps. Cancellation and teardown tests must release fake gates and close generators. They must also cancel and drain every task they own.
