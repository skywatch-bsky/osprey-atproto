# Python 3.14 free-threading audit

Baseline: `ac8fdac`. Scope: first-party Python workspace, not either git submodule.
This is a readiness audit, not certification of the full worker on 3.14t.
The deployment still uses the GIL build and one event loop per worker process.

## Ownership rules

Startup completes before execution or compilation threads consume registries and configuration.
Do not bootstrap two differently configured workers in one process.
Async clients, tasks, queues, accessors, and locks belong to one event loop.
A threading lock does not make an async client portable across event loops.
Do not mutate registries or configuration during compilation.

## Shared-state inventory

Paths below are relative to the corresponding `src/osprey` tree or `skywatch_plugins/src`.
“Retained” means the current ownership contract avoids a runtime race, not that arbitrary thread sharing is supported.

| Module | Mutation surface | Current protection | Hazard and disposition |
| --- | --- | --- | --- |
| worker/lib/singleton.py | Lazy creation, explicit publication, test replacement | New per-holder `RLock` around reads and writes | Concrete check-then-create race. Fixed. Factory failure leaves the holder retryable. Factory dependencies must be acyclic. Cross-holder cycles deadlock during concurrent initialization because factories hold their own holder locks. Test overrides remain serial-test-only. |
| worker/lib/singletons.py | `CONFIG`, `CONFIG_REGISTRY` publication | Generic holder lock. Configuration occurs during startup | Retained startup ownership. The lock does not protect later mutation of the contained objects. |
| worker/lib/config/__init__.py; engine/config/config_registry.py; worker/lib/sources_config/__init__.py; engine/stdlib/_registry.py | Config maps, registry bootstrap flag, memoized registry | Startup configuration and registration | Retained startup-only contract. Concurrent reconfiguration is unsupported. |
| worker/lib/clickhouse_client_holder.py | `CLICKHOUSE` publication and connection creation | Generic holder lock and `threading.local` clients | Retained. Configure before use. Clients do not cross threads. |
| async_worker/singletons.py | Async `ENGINE` lazy construction | Generic holder lock | Fixed publication through shared helper. Engine resources still belong to one loop. |
| worker/_stdlibplugin/udf_register.py; worker/_stdlibplugin/validator_regsiter.py | Hook return collections | New list per hook call | No shared mutable registry here. Retained. |
| engine/udf/registry.py; engine/executor/node_executor_registry.py; engine/ast_validator/validator_registry.py; engine/query_language/udfs/registry.py | Name maps, validator sets, executor class registration | Startup registration, then read-only use | Retained. No concurrent registration during compilation or iteration. Tests must serialize global validator bootstrap. |
| async_worker/adaptor/plugin_manager.py | Pluggy registry, cached plugin load, class-level UDF timeouts | Startup bootstrap, per-engine UDF registry and helpers | Retained startup-only contract. `lru_cache` is not a single-flight initializer. Parallel bootstrap remains unsupported. |
| engine/ast/grammar.py | Parser state and parsed AST cache | Per-source semaphores, compilation ownership | Retained single compiler per engine. Mutable cached ASTs are not safe for concurrent independent engines. Full multi-engine thread support remains gated. |
| async_worker/engine.py | Current execution graph, AST cache eviction, config callbacks | Dedicated one-worker compile executor. Loop publishes completed graph | Retained. No concurrent external graph mutation. The #44/#46 graph lifetime and recorder guards remain the regression net. |
| engine/executor/execution_context.py; async_worker/executor.py | Node results, execution state, effects, counters | Per-execution/task state | Retained. Do not share an execution context across threads. |
| engine/executor/external_service_utils_base.py | Plain accessor cache and partially filled entries | Per-execution accessor ownership | Retained legacy helper. Not thread-safe if shared. Never share one accessor across executor threads. |
| async_worker/lib/external_service.py | Cached tasks/futures and active batch loaders | One loop, cache entry published before await | Retained. Local 3.14t workload verifies 100 concurrent same-key reads call the service once. |
| engine/udf/arguments.py; engine/ast_validator/validators/validate_static_types.py; engine/ast_validator/validators/validate_experiments.py | `lru_cache` entries | Standard-library cache lock | Retained. Duplicate pure computation is acceptable. Cached return values must not be mutated. |
| engine/utils/periodic_execution_yielder.py | Activation context | `threading.local` | Retained per-thread state. |
| udfs/cache.py | Sync and async Redis client holders, pools | Startup initialize. Redis owns shared remote values | Retained. Async client belongs to one loop. Request arguments and returned values are local. Multi-command Redis operations are not transactions. |
| udfs/list.py; udfs/censorize.py | Global list/regex caches and source replacement | Synchronous calls on loop. Source hook after compile | Retained single-loop ownership. No cross-thread cache calls or concurrent source replacement. Multi-loop workers require snapshots or locks before adoption. |
| udfs/resolve_host_ips.py | Lazy resolver, layered memo, Redis entries | Memo `threading.Lock`, copied cached values. Resolver belongs to loop | Retained. No await inside memo lock. Loop-bound resolver must not cross threads. |
| udfs/standard/verify.py | Publication/body/error cache, pinned DNS addresses | Redis remote state. Per-request resolver and connection pin | Retained. No mutable process DNS cache in this module. Layered DNS memo lives in resolve_host_ips.py. |
| async_worker/stdlib_udfs/async_mx_lookup.py; engine/stdlib/udfs/mx_lookup.py | Lazy async resolver or sync resolver cache | Async loop ownership. dnspython LRU internal lock | Retained. No concurrent resolver reconfiguration. |
| udfs/shield.py | Breaker state, admission count, warn-once capability state | Short `threading.Lock` sections | Retained. HTTP/session lifetime remains loop-bound. |
| udfs/spam_title.py | Model publication, retry timestamps, warning state | Model lock and dedicated single-worker inference executor | Retained. Native torch/transformers closure remains outside verified subset. |
| udfs/hate_score.py | Model publication, retry timestamps, warning state, admission in-flight counter | Model lock, dedicated single-worker inference executor, admission counter under its own lock (try-acquire/release only) | Retained. Slots are owned by the worker wrapper (released thread-side after timeout/cancellation); counters/gauges publish only on the loop side; late thread results are dropped, never published. Native torch/transformers closure remains outside verified subset. |
| services/local_db_labels_service.py; worker/lib/storage/labels.py; worker/lib/storage/postgres.py | DB rows, session factories, provider singleton | Per-operation sessions and DB transactions/row locks | Retained. Sessions never cross threads. Existing empty-row insert races are database semantics, not fixed by a Python lock. |
| services/async_local_db_labels_service.py; services/label_state.py | Service pointer, async engine, label writes | Startup pointer assignment, per-operation AsyncSession, composite-key upsert | Retained single-loop service. Pure label-state functions keep no shared state. |
| services/ozone_client.py; services/ozone_session.py | Client/session singleton, token refresh | Init lock. Sync session `RLock`. Async session loop lock | Retained. Async transports must stay on their loop. |
| services/ozone_labels_service.py; services/ozone_direct_db_labels_service.py | Legacy provider/client references and DB sessions | Startup construction, per-operation DB session | Retained legacy backends. Not part of the async import closure. |
| output_sinks/async_clickhouse_execution_results_sink.py | Row buffer, schema, flush task ownership | `asyncio.Lock` for buffer/schema and tracked tasks | Retained #45 design. Stop drains owned work. Locks do not arbitrate OS threads. |
| output_sinks/clickhouse_execution_results_sink.py | Legacy row buffer/schema | `RLock` | Retained legacy path, outside async bootstrap. |
| output_sinks/async_ozone_label_sink.py; output_sinks/ozone_label_sink.py | Applied effects and write-through | Effects are input-only. Per-operation remote writes and DB upserts | Retained. Write-through follows Ozone success and stays best-effort. No process label dictionary. |
| async_worker/sinks; async_worker/lib/publisher.py | Queues, sink tasks, batches | Loop-owned queues/tasks and shutdown drain | Retained. Pubsub SDK work executes through its own thread-safe API bridge. |
| worker/lib/pubsub/publisher_client.py | Legacy publish batch | Existing threading lock | Retained legacy helper. |
| register_async_plugins.py; shared/metrics.py | Registration hooks, metrics startup flag, liveness thread, counters | Startup-only wiring. Metrics library synchronization | Retained. Do not call startup hooks concurrently. Liveness thread does not mutate UDF caches or registries. |

## Issue target drift

- `CONFIG` and `CONFIG_REGISTRY` remain in `worker/lib/singletons.py`.
- The sync `ENGINE` was deleted in #46. Async `ENGINE` still exists in `async_worker/singletons.py`.
- `CLICKHOUSE` moved to `worker/lib/clickhouse_client_holder.py` in #41.
- The active Kafka dependency is kafka-python, not aiokafka. Its pinned 2.0.3 wheel is pure Python.
- The sync database driver is psycopg2-binary, not psycopg 3. The async labels driver is asyncpg.
- The statistical sidecars remain out of scope because they are a separate repository.

## Local verification and manual workflow

Run `bash scripts/verify-freethreading.sh` from a Linux x86_64 checkout with uv installed.
The script installs 3.14t and recreates an isolated `.venv-freethreading`.
It does not sync or import the full workspace.
The suite imports real graph, singleton, and async external-service modules.
It checks the interpreter build flag and the GIL before and after dependency imports and workload execution.
It does not force `PYTHON_GIL=0`, which could hide an incompatible extension's request to enable the GIL.
Seven tests cover publication contention, retry, overrides, independent graph workloads, and async cache deduplication.

`.github/workflows/freethreading.yml` runs this exact script with `workflow_dispatch` only.
There are no push or pull-request triggers. This is the inert workflow required for the later CI rebuild.
It is not a claim that the full worker supports 3.14t.

### Recorded output

```text
Python 3.14+freethreaded is already installed
Using CPython 3.14.4+freethreaded
Creating virtual environment at: .venv-freethreading
Activate with: source .venv-freethreading/bin/activate
Using Python 3.14.4 environment at: .venv-freethreading
Resolved 5 packages in 1ms
Installed 5 packages in 6ms
 + iniconfig==2.3.1
 + packaging==26.3
 + pluggy==1.7.0
 + pytest==8.3.5
 + result==0.5.0
3.14.4 free-threading build (main, Apr 14 2026, 14:26:34) [Clang 22.1.3 ]
GIL enabled: False
.......                                                                  [100%]
7 passed in 0.04s
```

The original singleton failed the contention test with three factory calls. The guarded version passes.
The pinned grpcio binary probe failed: `grpcio==1.75.1 has no usable wheels`.
The separate kafka-python probe passed: `kafka 2.0.3 GIL enabled: False`.
Dependency trackers and the boundary of this evidence are covered in §6.4 of the findings document from this audit, which is not tracked in this repository.

## Regression gates

- Root protocol suite: `21 failed, 1388 passed, 17 skipped, 4 xfailed` in 26.21 seconds, matching the accepted baseline.
- Async member: `143 passed` in 17.97 seconds, with the pinned rules submodule initialized read-only.
- First-party Ruff check and format: passed. The initial unrestricted format check traversed the rules submodule and reported existing formatting there.
- `uv run --no-sync ty check`: `All checks passed!`. No baseline change was needed.
- `uv run --no-sync pre-commit run --all-files`: all nine hooks passed.
- `uv sync --frozen`: `Checked 220 packages in 1ms`, with no missing-README warning.
- `bash -n scripts/verify-freethreading.sh` and `git diff --check`: passed.
- Both submodule pointers remain unchanged. The new workflow does not appear in the remote active workflow list.

The LSP diagnostic tool rejected this pre-created sibling worktree path. The repository Ty gate above completed successfully.
The missing async-member README is a behavior-free carried repair from #43.

### Review follow-up verification

The threaded graph workload now requires eight simultaneous workers at a five-second entry barrier and asserts distinct worker identities.
The updated 3.14t verifier reports `GIL enabled: False` and `7 passed in 0.04s`.
A scratch control replaced its executor with `ThreadPoolExecutor(max_workers=1)`.
The control exited 1 with `threading.BrokenBarrierError`, so serial execution cannot pass this test.
All 52 audit source locators resolve to tracked files or directories after correction and expansion.
The sweep also removed the stale `register_plugins.py` locator.
The root suite reports `21 failed, 1388 passed, 17 skipped, 4 xfailed` in 20.31 seconds.
Its 21 failed node IDs exactly match the previous run. The async member reports `143 passed` in 18.26 seconds.
Ruff check and format, Ty, and all pre-commit hooks pass. The type baseline and both submodule pointers are unchanged.
