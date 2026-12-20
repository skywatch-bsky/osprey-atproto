# SkyWatch plugins

SkyWatch plugins provides AT Protocol functions, services, and output sinks for developers who extend the Osprey rules engine.

## Install and run

This is a workspace package, not a standalone end-user application. A workspace manages related Python packages together.
There is no separate application launch command for this package.
Use the [repository setup guide](../README.md#developer-setup) to run the Osprey stack.
To change or test the plugins, follow [developer setup](#developer-setup) below.

## Developer setup

Use Python 3.14 or higher, Git, and [uv](https://docs.astral.sh/uv/), the workspace package manager.
The manifests do not specify a minimum uv version or a supported operating-system list.
The root development dependencies include pytest, Hypothesis, and Ruff.

1. Get the source from [skywatch-bsky/osprey-atproto](https://github.com/skywatch-bsky/osprey-atproto), and initialize the public sidecars submodule (`git submodule update --init sidecars`).
2. Open a terminal in the repository root, which contains the root `pyproject.toml` and `uv.lock`.
3. Install the locked workspace dependencies:

   ```sh
   uv sync --frozen
   ```

4. Run the plugin tests:

   ```sh
   uv run pytest skywatch_plugins/tests -q
   ```

Pytest reports passed, skipped, and failed tests when the run finishes.
Tests marked `local_model` require staged checkpoints and skip when those files are absent.
See the [model setup instructions](../models/README.md) before running those tests.
For service configuration and database setup, use the [repository setup guide](../README.md#developer-setup).

Run these checks without changing source files:

```sh
uv run ruff check --no-fix skywatch_plugins
uv run ruff format --check skywatch_plugins
```

The root Ruff configuration enables automatic fixes, so `--no-fix` makes the lint command read-only.
This package defines no standalone application command or dedicated build script in its manifest.

## Text classifiers

Use `ClassifierScore` to get a score for text. The rule names a classifier from the ruleset’s [classifier registry](../example_rules/config/classifiers.yaml). Use `score_kind` to request a specific score. A missing score returns `None`, not zero.

The registry supports local checkpoints, HTTP services, OpenAI-compatible LLM services, and System One. The public examples require no scoring service or checkpoint to start. See the [classifier guide](docs/classifiers.md) for configuration and the [model instructions](../models/README.md) for local staging.

## Property tests

Hypothesis generates inputs and reduces failures to smaller examples.
The suite covers URI parsing, facets, text cleaning, host lookup, URL resolution, labels, Ozone, and ClickHouse sinks.
The [profile configuration](tests/property/conftest.py) marks all tests in this directory with `property`.
Run the following commands from the repository root in a POSIX-compatible shell.

### Routine checks

Run the bounded routine profile:

```sh
HYPOTHESIS_PROFILE=routine uv run pytest skywatch_plugins/tests/property -m property -q
```

The routine profile is the default when `HYPOTHESIS_PROFILE` is unset.
It uses deterministic generation, 50 examples per property, and a 500-millisecond deadline per example.
Both profiles enable shrinking and failure-blob output.

### Discovery

For a longer search with fresh random inputs, select the discovery profile:

```sh
HYPOTHESIS_PROFILE=discovery uv run pytest skywatch_plugins/tests/property -m property -q
```

Discovery uses 500 examples per property and disables the per-example deadline.
Unlike routine, discovery uses nondeterministic generation and enables the Hypothesis example database.
Keep the local `.hypothesis/` database while investigating. Discovery can reuse saved examples on later runs.

### Replay a failure

1. Copy the failing node ID from the pytest output. A node ID identifies one test by its path and name.
2. Rerun that node with the profile that found the failure.

For example, this command runs an existing URI property:

```sh
HYPOTHESIS_PROFILE=discovery uv run pytest skywatch_plugins/tests/property/test_at_uri_properties.py::test_structured_uri_components_and_roundtrip -q
```

Replace that node ID with the failing node ID. Use `routine` if that profile found the failure.
Discovery can replay saved examples from the local database. Without saved examples, a fresh discovery run can generate different inputs.
If Hypothesis prints a `@reproduce_failure(...)` decorator, temporarily add it to the failing test and rerun that node.
Use the same Hypothesis version for failure-blob replay. Remove the temporary decorator after creating a permanent regression test.

### Promote a failure to a regression test

1. Reduce the failure to a readable input or operation sequence.
2. Add a deterministic regression test with the expected result.
3. Run that test against the production code before the fix. Confirm that it fails for the expected reason.
4. Apply the minimal fix.
5. Run the same regression test. Confirm that it passes.
6. Run the routine property suite and the complete plugin suite.

This existing regression test shows the focused command format:

```sh
uv run pytest skywatch_plugins/tests/property/test_at_uri_properties.py::test_query_delimiter_is_not_part_of_first_key -q
```

Replace the node ID with your regression test for the before-and-after checks.
Then run both suites:

```sh
HYPOTHESIS_PROFILE=routine uv run pytest skywatch_plugins/tests/property -m property -q
uv run pytest skywatch_plugins/tests -q
```

Use an explicit `@example` when the input also belongs in the broader property.
Do not use a saved seed, failure blob, or example database as the permanent regression test.
