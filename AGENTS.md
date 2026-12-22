# Osprey for AT Protocol

YOU MUST IGNORE SUBMODULES WHEN DEVELOPING. THEY ARE TO BE DEVELOPED IN THEIR OWN REPOS

Last verified: 2026-12-22

## Tech Stack
- Language: Python 3.14+ (GIL build)
- Engine: Osprey rules engine (SML rule files)
- ML inference: PyTorch (CPU wheels via the `pytorch-cpu` uv index) + transformers 5.x — local backends of the generic `ClassifierScore` UDF (classifiers declared per ruleset in `config/classifiers.yaml`; remote `http`/`systemone`/`llm` backends need no ML stack, `llm` speaks OpenAI-compatible chat completions); `lingua-language-detector` (Rust/PyO3, models inside the wheel) — in-process language detection (`SkywatchDetectLanguage`)
- Database: PostgreSQL (labels, metadata), ClickHouse (execution results)
- Messaging: Kafka (event stream)
- Cache: Redis
- Infrastructure: Docker Compose
- Package Manager: uv

## Commands
- `uv run pytest` - Run all workspace member suites, including the asyncio worker runtime
- `uv run pytest tests/test_compose_secrets.py tests/test_example_rules.py tests/test_proto_codegen_fresh.py tests/test_osprey_rpc_package.py tests/test_dependency_pins.py` - Run the public-release contract tests — the same five files the Release Contract workflow runs (root `tests/` is outside testpaths by design; explicit path required)
- `docker compose up` - Start the full stack after provisioning the local `docker-compose.yaml` from the tracked `docker-compose.yaml.example` and `.env` from `.env.example` as described in `README.md` (no submodule initialization needed); use the isolated smoke script instead when verifying from a worktree beside the live deployment
- `docker compose --profile test_data up kafka-test-data-producer -d` - Generate test data
- `./scripts/smoke_public_boot.sh` - Boot the public default stack in full Docker isolation and assert the example-rules fixture outcomes (AC.5)
- `./scripts/smoke_public_boot.sh --operator-mode` - Render-only assertions of the operator topology (.env + override; no boot)

## Project Structure
- `osprey_worker/` - Osprey rules engine, worker libraries, and asyncio runtime via `osprey-async-cli`
- `osprey_rpc/` - RPC / protobuf definitions
- `skywatch_plugins/` - SkyWatch AT Protocol plugin implementation (UDFs, services, sinks)
- `example_rules/` - the default public ruleset: a full-capability exemplar of the rule system with fictional patterns; `docker-compose.yaml` mounts it and sets `OSPREY_RULES_PATH=./example_rules/`
- `models/` - gitignored local model checkpoints for `ClassifierScore` local backends, staged as `models/<classifier-id>/` per the ruleset's `config/classifiers.yaml` (staging + provenance in `models/README.md`)
- `sidecars/` - statistical sidecars (git submodule → `skywatch-bsky/osprey-sidecars`), each a standalone project (not uv workspace members): `signup_anomaly/`, `url_overdispersion/`, `account_entropy/`, `url_cosharing/`, `quote_overdispersion/`, `quote_cosharing/`
- `example_data/` - Test data generation scripts (`atproto_fixtures.py` emits the ATProto-shaped fixture set for the example ruleset)
- `clickhouse-init/` - ClickHouse schema for the worker's `osprey_execution_results` table; sidecar schema lives in the sidecars repo at `clickhouse-init/` (`skywatch-bsky/osprey-sidecars`, opt-in install)
- `tests/` - public-release contract tests (compose secrets, example rules, protobuf codegen freshness + inventory, osprey-rpc packaging, dependency pin alignment); outside pytest testpaths on purpose — the in-container suite has no Docker socket or `.git`

## Public/private configuration boundary
- `.env` (gitignored, real values) is what `docker compose` reads; `.env.example` is the tracked template. The compose files (tracked example, test overlay, and operator-local copies) carry NO literal credentials — every `${VAR}` they reference must have a key in `.env.example` (enforced by `tests/test_compose_secrets.py`).
- The public repo tracks exactly two compose inputs: `docker-compose.yaml.example` (the public default stack; operators and CI copy it to a gitignored local `docker-compose.yaml`) and `docker-compose.test.yaml` (the container-test overlay that `run-tests.sh` adds via `-f docker-compose.yaml -f docker-compose.test.yaml`). The private operator topology (custom ruleset mount, replicas, tailnet ClickHouse bindings, classifier checkpoints, `api_key_env` credential passthrough) lives in a gitignored `docker-compose.override.yaml`, which auto-merges into plain `docker compose` invocations but NOT into explicit `-f` chains. There is no tracked override template in the public repo; that topology is documented in the private repository.
- The worker resolves rules from `OSPREY_RULES_PATH` (default `./example_rules/`). The worker Dockerfile bakes `example_rules`, so a clean public clone builds the image. Custom or production rulesets live outside this fork; the operator override mounts their directory and points `OSPREY_RULES_PATH` at it.

## Implementation rule while the live stack runs from this checkout
The live deployment bind-mounts `./osprey_worker`, `./skywatch_plugins`, and `./entrypoint.sh` from this directory. Implementation work happens in a detached git worktree (branch created inside the worktree, never in the live checkout); `docker compose up`/`down` is NEVER run from the worktree against unmodified compose files (the fixed `container_name` values and host ports belong to the live stack) — worktree verification is `config`/`build`/`pull` plus the isolated generated-compose smoke in `scripts/smoke_public_boot.sh`.

## Architecture: Label Flow
The label system has two paths:

**Read path:** `label-consumer` runs `ghcr.io/skywatch-bsky/labeler-tail:latest` and ingests skywatch.blue and label.haus labels into the Postgres `labels` table. It reads DIDs from `labelers.yaml` and resolves endpoints through the `relay.labeler.community` registry. The deployed async runtime binds `HasLabel` to `AsyncLocalDbLabelsService` through `register_udf_helpers`. This service uses a shared Redis read cache with generation-guarded fills and post-commit invalidation.

`LABEL_VALUE_SOURCE_DIDS` configures read-source trust, not emission identity. Keep this JSON DID array aligned with `labelers.yaml`. Read sources resolve in order: `LABEL_VALUE_SOURCE_DIDS`, then a valid `OSPREY_BLUESKY_LABELER_DID`, then the optional `FALLBACK_LABELER_DID` (a read-trust-only setting, never an emission identity); when none yields a DID, the worker trusts no labels and every read returns `False`. Services no longer read `OSPREY_LABELER_DIDS`. Async `HasLabel(labeler=None)` matches any trusted source. A labeler DID restricts reads to that trusted source. An untrusted DID returns `False` with a warning. Legacy sync reads have no Redis cache and ignore `labeler=`.

**Write path:** Ozone sinks emit as the single `OSPREY_BLUESKY_LABELER_DID`. After a successful API call, they attempt a local upsert for additions or a source-scoped delete for negations. Async mutations invalidate the URI cache after commit. If Redis invalidation fails, own-write visibility becomes TTL-bounded instead of immediate. See `skywatch_plugins/src/services/AGENTS.md` for cache configuration and guarantees.

**Rules follow-up:** Declare labels in the selected ruleset's `config/labels.yaml` before rules reference them. Public exemplar labels belong in `example_rules/config/labels.yaml`; production label.haus label changes belong in `config/labels.yaml` in the separate private rules repository.

## Architecture: Statistical Sidecars
Standalone Python projects (`sidecars/signup_anomaly/`, `sidecars/url_overdispersion/`, `sidecars/account_entropy/`, `sidecars/url_cosharing/`, `sidecars/quote_overdispersion/`, `sidecars/quote_cosharing/`) that run outside the Osprey worker. Each follows the same Functional Core / Imperative Shell pattern: `config.py`, `queries.py`, `analyzer.py` (core); `db.py`, `main.py` (shell). They depend only on ClickHouse (read from `osprey_execution_results`, write to their own results table) and have no imports from `osprey_worker` or each other. Not uv workspace members.

## Conventions
- Plugin registration via `register_async_plugins.py` hookimpls (`register_udfs`, `register_async_output_sinks`, `register_udf_helpers`)
- Domain AGENTS.md files exist in `skywatch_plugins/src/services/`, `skywatch_plugins/src/output_sinks/`, `skywatch_plugins/src/udfs/`, and its `standard/` and `atproto/` subdirectories
- Documentation tree: `docs/README.md` is the docs entry point. `docs/SUMMARY.md` lists the topics; pages are plain Markdown read directly in the repository
- Statistical sidecars live in the `sidecars/` git submodule and follow the Functional Core / Imperative Shell pattern documented in each sidecar's CLAUDE.md there
- See `example_rules/README.md` for the public ruleset layout and capability examples. Production rules work happens in the separate private rules repository (`skywatch-bsky/osprey-ruleset`).
- Single-file Python scripts carry PEP 723 inline script metadata and run with `uv run <script>`, no venv activation. Multi-file projects keep `pyproject.toml`. Exceptions (workspace-run, no PEP 723 block, `uv run python scripts/<script>.py`): `scripts/smoke_clickhouse_async_sink.py` imports first-party workspace modules, and `scripts/check_proto_codegen.py` must generate its comparison bytes with the workspace-pinned `grpcio-tools` via `gen-protos.sh`. Submodules (`sidecars/`) are out of scope. Details: `docs/development/tools.md`
