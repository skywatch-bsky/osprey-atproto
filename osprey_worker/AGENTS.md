# Osprey Engine and Worker Runtime

Last verified: 2026-12-22

## Purpose and layout
This member contains the rules engine, shared worker infrastructure, and the sole deployed worker runtime.

- `src/osprey/engine/` contains the SML parser, AST, type system, UDF framework, and execution machinery used by the deployed runtime.
- `src/osprey/async_worker/` is the sole deployed worker runtime. `osprey-async-cli` is its worker entry point.
- `src/osprey/worker/` contains shared compatibility and infrastructure code: configuration, storage, instrumentation, data types, sink interfaces, and acknowledgement contracts imported by `osprey.async_worker`. It is not an alternate production execution implementation.
- Preserve the `osprey.engine`, `osprey.worker`, and `osprey.async_worker` import paths. SkyWatch plugins and the async runtime depend on these interfaces.
- `osprey-cli` publishes rules; it does not run the deployed worker.
- Root `entrypoint.sh` maps Compose's `osprey-worker` command to `osprey-async-cli run` with plugins and Kafka input. It passes `--rules-path "${OSPREY_RULES_PATH:-./example_rules/}"`; the public image includes `example_rules/`, and a local Compose override selects a different ruleset through `OSPREY_RULES_PATH`.
- Kafka consumption uses a thread bridge for the blocking kafka-python consumer.
- Keep fork-specific plugin behavior in `skywatch_plugins/` where the extension hooks permit it.
- Execution behavior belongs only in `osprey.async_worker`; there is no non-async execution path in this member. Change `osprey.worker` only when the async runtime directly consumes the shared contract.

## Maintenance
The engine and async runtime form one workspace member. This fork has structurally diverged from upstream discord/osprey: gevent was replaced with the asyncio runtime (`osprey-async-cli`), and the coordinator component was removed. Upstream changes therefore arrive as manual porting efforts, not cherry-picks. Port engine-core pieces (SML parser, AST, type system, UDF framework) only when they preserve the fork's deployed contracts. Keep execution-result queries ClickHouse-only when porting upstream code. Runtime and coordination surfaces must be re-implemented against the fork's asyncio architecture.

## Verification
From the repository root, `uv run pytest osprey_worker -q` tests this member, including the production-startup import audit against `example_rules/` by default. The audit resolves relative rules paths against the workspace root; an explicitly configured `OSPREY_RULES_PATH` must contain a nonempty `main.sml` or the audit fails. Database-backed tests require a disposable PostgreSQL instance configured through `POSTGRES_HOSTS`.
Run worker properties with `HYPOTHESIS_PROFILE=routine uv run pytest osprey_worker/tests/property -m property -q` or substitute `discovery` for a 500-example search.

## Manual pages to keep current
This member's behavior is documented in the manual: `docs/concepts.md` (engine concepts and execution-result surfaces), `docs/rules/index.md` (SML syntax and rule structuring as implemented by the engine), `docs/rules/configuration.md` (ruleset configuration discovery and merge), `docs/rules/why-sml.md` (SML restrictions and validators), `docs/integration/integrations.md` (plugin loading through the hook machinery), `docs/integration/async-runtime.md` (startup, Kafka bridge, executor, UDF timeouts), and `docs/integration/data-flow.md` (input envelope, pipeline topology, environment variables). Changing behavior documented on those pages means updating the page in the same change; the inverse map in `docs/AGENTS.md` lists page-to-code ownership.
