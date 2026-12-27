---
polytoken: true
---

# Osprey for AT Protocol

## Tech Stack
- Language: Python 3.14+ (GIL build)
- Engine: Osprey rules engine (SML rule files)
- ML inference: PyTorch (CPU wheels via the `pytorch-cpu` uv index) + transformers 5.x — local backends of the generic `ClassifierScore` UDF (classifiers declared per ruleset in `config/classifiers.yaml`; remote `http`/`systemone`/`llm` backends need no ML stack, `llm` speaks OpenAI-compatible chat completions); `lingua-language-detector` (Rust/PyO3, models inside the wheel) — in-process language detection (`SkywatchDetectLanguage`)
- Database: PostgreSQL (labels, metadata), ClickHouse (execution results)
- Messaging: Kafka (event stream)
- Cache: Redis
- Infrastructure: Docker Compose
- Package Manager: uv

## Progressive Disclosure

Keep this root file small. It should answer "where am I, how do I build, and where do I read next?" Detailed subsystem contracts belong in per-directory `AGENTS.md` files beside the owning code. **Size discipline:** every `AGENTS.md` body is limited to 400 lines, excluding frontmatter; `bash tools/check-agents-md.sh` enforces the limit and validates the `tools/` inventory.

## Talking To The User (binding; never remove or weaken)

Explain what happened in plain words. Use a private code name, file path, or ticket ID only when the user needs to type or open it, and say what it is. Main agents report in the conversation: do not create throwaway reports or bookkeeping files unless the operator explicitly requests them. Subagents may write scratch reports for handoffs between agents and return a concise summary instead of copying the report into the conversation.

## Never Bare The Main Checkout — Hard Ban (Priority)

**Each clone has exactly one `main` checkout: its primary working tree.** Only the merge owner may mutate it while holding the merge lock described under **Merge Lock**. Never set `core.bare`, and never create another checkout of `main` (branch or detached, in `/tmp` or elsewhere) — both have corrupted checkouts. Wait for ownership; do not build a private main or inspect, stash, reset, or repair another holder's dirty tree. Use the `merge-lock` skill for supervised operations and recovery. A stale worktree claim, dirty checkout after acquisition, or bare repository is a stop-and-surface condition, not permission to delete work or blind-commit. Preserve the index and worktree evidence; coordinate any repair explicitly.

## Per-Package AGENTS.md Requirement

Before placing features in a package or domain directory, read that area's `AGENTS.md` first: `osprey_worker/AGENTS.md`, `skywatch_plugins/src/services/AGENTS.md`, `skywatch_plugins/src/output_sinks/AGENTS.md`, and `skywatch_plugins/src/udfs/AGENTS.md` (with its `standard/` and `atproto/` subdirectories). Update the file in the same commit when responsibilities change; a new package or domain needs one before implementation code.

## Build Commands

- `uv run pytest` - Run all workspace member suites, including the asyncio worker runtime
- `uv run pytest tests/test_compose_secrets.py tests/test_example_rules.py tests/test_proto_codegen_fresh.py tests/test_osprey_rpc_package.py tests/test_dependency_pins.py` - Run the public-release contract tests (root `tests/` is outside testpaths by design; explicit path required)
- `pre-commit run --all-files` - Lint and type gates: ruff, ruff-format, `uv run ty check`, and proto-codegen freshness
- `docker compose up` - Start the full stack after provisioning the local `docker-compose.yaml` from the tracked `docker-compose.yaml.example` and `.env` from `.env.example` as described in `README.md` (no submodule initialization needed); use the isolated smoke script instead when verifying from a worktree beside the live deployment
- `docker compose --profile test_data up kafka-test-data-producer -d` - Generate test data
- `./scripts/smoke_public_boot.sh` - Boot the public default stack in full Docker isolation and assert the example-rules fixture outcomes
- `./scripts/smoke_public_boot.sh --operator-mode` - Render-only assertions of the resolved Compose configuration (.env + override; no boot)
- `mdbook build` - Build the documentation site from the repository root

Wrap guarded builds and test runs with `python3 tools/host-build-lock.py run -- <command>` so they serialize with other guarded commands in this clone. Single-file Python scripts carry PEP 723 inline script metadata and run with `uv run <script>`; exceptions are documented in `docs/development/tools.md`.

`git commit --no-verify` is **banned by default**: it may be used only when the operator explicitly instructs it, only for commits confined to text files — `AGENTS.md` files, skills/configs under `.polytoken/`, or changes under `docs/` — and never for commits touching generated protobuf artifacts (`proto/`, `osprey_rpc/`), which always run the pre-commit hook.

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
- `tools/` - workflow tooling: task worktrees, checkout-local dev caches, build lock, merge coordination, and instruction-file checks (see `tools/AGENTS.md`)

## Configuration boundary
- `.env` (gitignored, real values) is what `docker compose` reads; `.env.example` is the tracked template. The compose files (tracked example, test overlay, and local copies) carry NO literal credentials — every `${VAR}` they reference must have a key in `.env.example` (enforced by `tests/test_compose_secrets.py`).
- The public repo tracks exactly two compose inputs: `docker-compose.yaml.example` (the public default stack; CI and local deployments copy it to a gitignored local `docker-compose.yaml`) and `docker-compose.test.yaml` (the container-test overlay that `tools/run-tests.sh` adds via `-f docker-compose.yaml -f docker-compose.test.yaml`). A gitignored `docker-compose.override.yaml` can add deployment-specific settings such as a custom ruleset mount, replicas, database bindings, classifier checkpoints, and `api_key_env` credential passthrough; it auto-merges into plain `docker compose` invocations but NOT into explicit `-f` chains. The public repo has no tracked override template.
- The worker resolves rules from `OSPREY_RULES_PATH` (default `./example_rules/`). The worker Dockerfile bakes `example_rules`, so a clean public clone builds the image. Custom rulesets live outside this fork; a local Compose override mounts the directory and points `OSPREY_RULES_PATH` at it.

## Worktree workflow when a deployment runs from this checkout
If a deployment runs from this checkout, it may bind-mount `./osprey_worker`, `./skywatch_plugins`, and `./tools/entrypoint.sh`. Do the implementation work in a detached git worktree, and never run `docker compose up`/`down` from the worktree: fixed `container_name` values and host ports belong to the running stack. Verify worktree changes with `config`/`build`/`pull` and the isolated smoke in `scripts/smoke_public_boot.sh`.

## Coding Rules

- **Tests must not assume wall-clock speed** — loaded machines flake. Timing behavior gets controlled time (an injected clock seam), never shortened production constants; concurrency waits on gates, not sleeps.
- **Tests own their host cleanup.** Every test or tool that uses a host-shared resource removes it itself, on success and failure alike; "the test is slow" never justifies leaving it.
- **Tests and checks must earn their place.** Keep a test only if deleting it would let a wrong result pass silently, lose data, damage the host, or open an isolation boundary; a guard that fails loudly needs no test of its own; a check must fail on the thing itself, never only on a missing note its author filed.
- **Comments must earn their place (binding).** No comment may describe how the code changed over time or restate what the code says; only one recording a deliberate operator decision the operator asked to persist may stay. Rule: the `comment-value` skill.
- Formatting and typing run through pre-commit: ruff + ruff-format, and `uv run ty check`. Never write a bare `except:`.
- **Make invalid states unrepresentable.** When modifying a persisted or wire structure, do not loosen invariants to accommodate old data; version the structure and migrate forward (old→new). Validate at construction (pydantic models, dataclass validation). Ask the operator when the migration strategy is unclear.
- Do not add personal coding-agent preferences to repo AGENTS files.

## Architecture: Label Flow
The label system has two paths:

**Read path:** `label-consumer` runs `ghcr.io/skywatch-bsky/labeler-tail:latest` and ingests labels into the Postgres `labels` table. It reads labeler DIDs from `labelers.yaml` and resolves endpoints through the `relay.labeler.community` registry. The deployed async runtime binds `HasLabel` to `AsyncLocalDbLabelsService` through `register_udf_helpers`. This service uses a shared Redis read cache with generation-guarded fills and post-commit invalidation.

`LABEL_VALUE_SOURCE_DIDS` configures read-source trust, not emission identity. Keep this JSON DID array aligned with `labelers.yaml`. Read sources resolve in order: `LABEL_VALUE_SOURCE_DIDS`, then a valid `OSPREY_BLUESKY_LABELER_DID`; when neither yields a DID, the worker warns and trusts no labels, so every read returns `False`. Services no longer read `OSPREY_LABELER_DIDS`. Async `HasLabel(labeler=None)` matches any trusted source. A labeler DID restricts reads to that trusted source. An untrusted DID returns `False` with a warning. Legacy sync reads have no Redis cache and ignore `labeler=`.

**Write path:** Ozone sinks emit as the single `OSPREY_BLUESKY_LABELER_DID`. After a successful API call, they attempt a local upsert for additions or a source-scoped delete for negations. Async mutations invalidate the URI cache after commit. If Redis invalidation fails, own-write visibility becomes TTL-bounded instead of immediate. See `skywatch_plugins/src/services/AGENTS.md` for cache configuration and guarantees.

**Rules follow-up:** Declare labels in the selected ruleset's `config/labels.yaml` before rules reference them. The public exemplar labels belong in `example_rules/config/labels.yaml`; custom rulesets declare their labels in their own `config/labels.yaml`.

## Conventions
- Plugin registration via `register_async_plugins.py` hookimpls (`register_udfs`, `register_async_output_sinks`, `register_udf_helpers`)
- Domain AGENTS.md files exist in `skywatch_plugins/src/services/`, `skywatch_plugins/src/output_sinks/`, `skywatch_plugins/src/udfs/`, and its `standard/` and `atproto/` subdirectories
- Documentation tree: `docs/README.md` is the docs entry point. `docs/SUMMARY.md` is the mdBook table of contents; read the Markdown directly in the repository or run `mdbook build` from the repository root to build the GitHub Pages site. The inverse map from sidebar pages to owning code is in `docs/AGENTS.md`; the Getting Started pages (`docs/getting-started/installation.md`, `docs/getting-started/quick-start.md`) track the root README install-and-run steps and the tracked Compose templates
- Statistical sidecars live in the `sidecars/` git submodule and follow the Functional Core / Imperative Shell pattern documented in each sidecar's CLAUDE.md there
- See `example_rules/README.md` for the public ruleset layout and capability examples.
- Single-file Python scripts carry PEP 723 inline script metadata and run with `uv run <script>`, no venv activation. Multi-file projects keep `pyproject.toml`. Exceptions (workspace-run, no PEP 723 block, `uv run python scripts/<script>.py`): `scripts/smoke_clickhouse_async_sink.py` imports first-party workspace modules, and `scripts/check_proto_codegen.py` must generate its comparison bytes with the workspace-pinned `grpcio-tools` via `tools/gen-protos.sh`. Submodules (`sidecars/`) are out of scope. Details: `docs/development/tools.md`

## Branch Model

Single long-lived branch: **`main`**. All work squash-merges to `main` through the supervised landing in the `merge-lock` skill. There is no `stable` branch and no patch/minor branching.

## Merge Lock

Merge ownership is a host-local `flock` on `<git-common-dir>/merge-lock.lock` (untracked, created on first use). Wrap **every** main-tree mutation (fetch/ff-only sync, squash merge, integration commit, push) in its own `flock -w` invocation so concurrent sessions serialize; between two locked mutations, re-check that `origin/main` is an ancestor of the source before integrating. The integration commit's pre-commit hooks are the commit gate and `uv run pytest` is the test gate; never bracket the gates with duplicate full runs. Never push `--force` (or force-with-lease) to `main`; publication is real only when `git ls-remote origin refs/heads/main` equals the pushed SHA. **Every main landing is operator-gated**: obtain fresh, explicit operator acceptance in the current session before any main operation. Full commands and failure rules: `.polytoken/skills/merge-lock/SKILL.md`.

`tools/host-build-lock.py` serializes guarded builds and tests among themselves within this clone; its lock is independent of the merge lock, and holding one does not confer the other. `tools/merge-coordinator.py` can supervise commands (`serve`, `health`, `exec`, `finish`, `result`) with Epic scope local-only and refusing `main`; Redis-backed main scope (`redis://broker:6379`, lease key `osprey-atproto:merge-coordinator:main`, queue prefix `osprey-atproto:merge-queue:`) exists for cross-machine coordination but is not part of this repository's landing procedure. The unattended `land` fast-lane is disabled.

## Workflow Tools

Task worktrees live flat under `.worktrees/<branch>`. Create one from the primary checkout with `tools/worktree-create.bash <branch>` (refuses existing branches and paths, never copies `.envrc` or installs commit hooks; `--sync` opts into `uv sync`); remove it with `tools/worktree-remove.bash` (refuses dirty checkouts and reclaims the checkout's cache). Checkout-local caches and scratch: `eval "$(python3 tools/dev-cache.py init --shell)"` or `tools/dev-cache-env.sh`; the cache root defaults to `$XDG_CACHE_HOME/osprey-atproto/dev/<clone-id>/<worktree>`, and `POLYTOKEN_DEV_CACHE_ROOT` overrides it without sharing between unrelated clones. Instruction checks: `bash tools/check-agents-md.sh`. Tool self-tests: the unittest command in `tools/AGENTS.md`. Details: `tools/AGENTS.md`, `tools/README.md`.

## User Documentation

The user-facing manual lives in `docs/` (mdBook): `docs/README.md` is the entry point and `docs/SUMMARY.md` the table of contents. Writing rules are in `docs/AGENTS.md`. Changes to observable behavior need matching docs updates flagged for human review.

## Deferral Policy

Deferrals are only for **computational impossibility** — not for things that are
hard or require research. Any deferral triggers an independent deferral-skeptic
review by a general-purpose subagent with an adversarial model. No escape-hatch language in plans.

## Atlassian Anchoring

Atlassian is the primary system of record. Do not proactively connect — wait for the operator. No Notion, no PRDs in the repo.

## Read Next

| Topic | File |
|---|---|
| Worker architecture, rules engine, asyncio runtime | `osprey_worker/AGENTS.md` |
| Label services and Redis cache contract | `skywatch_plugins/src/services/AGENTS.md` |
| Output sinks | `skywatch_plugins/src/output_sinks/AGENTS.md` |
| UDF library (classifiers, atproto, standard) | `skywatch_plugins/src/udfs/AGENTS.md` |
| Public ruleset layout and examples | `example_rules/README.md` |
| Development environment and tooling | `docs/DEVELOPMENT.md`, `docs/development/tools.md` |
| Documentation writing rules | `docs/AGENTS.md` |
| Workflow tools (worktrees, caches, locks) | `tools/AGENTS.md`, `tools/README.md` |

## Manual pages to keep current
Repository-level behavior is documented in the manual: `docs/README.md` (product overview), `docs/getting-started/installation.md` (installation and Compose templates), `docs/getting-started/quick-start.md` (fixtures, rules, and results), `docs/DEVELOPMENT.md` (development setup), `docs/development/workflow.md` (workflow), `docs/development/tools.md` (development tools), `docs/development/troubleshooting.md` (troubleshooting), `docs/development/polytoken-setup.md` (coding-agent setup), `docs/licensing.md` (license and sidecars), and `docs/support.md` (help and security reporting). When these behaviors change, update the corresponding pages; `docs/AGENTS.md` maps each page to its owning code.
