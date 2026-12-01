# Agent findings — osprey_coordinator modernization & worker load balancing

Date: 2026-11-15 · Branch: `main` · Repo: `skywatch-bsky/skywatch-osprey` (upstream: `roostorg/osprey`)

Goal (operator direction): review the vendored `osprey_coordinator/` (untouched during the
asyncio/Python 3.14 modernization) against upstream `roostorg/osprey@main`, and determine what
it takes for the coordinator to run and load-balance our asyncio workers. This file replaces
the previous gevent-removal findings (that effort is complete: #41–#49, see git history and the
per-issue records).

Method: direct local verification (reads, `git fetch upstream`, `git diff 4168854 upstream/main`,
`cargo check`) plus an external-only researcher pass over upstream GitHub (report archived at
`tmp/upstream_report_full.md`, raw upstream evidence under `tmp/upstream_payloads/`). Claims are
marked verified (locally reproduced) or cited (upstream URL).

**Guard note carried forward: `sidecars/` and `skywatch_rules/` remain submodules and out of
scope. `osprey_coordinator/` is IN scope and is part of this repo (not a submodule).**

---

## 1. What the coordinator is and how it load-balances (verified locally)

The coordinator is a single Rust binary (edition 2021, no workspace) that turns the
Kafka/PubSub action stream into a pull-based, per-worker work distribution service:

- **Consumer** (`src/consumer/`, `main.rs`): `OSPREY_COORDINATOR_CONSUMER_TYPE=kafka|pubsub`
  (default kafka). Kafka path (`consumer/kafka.rs`): rdkafka `StreamConsumer`, group from
  `OSPREY_KAFKA_GROUP_ID` (default `osprey_coordinator_group`), `enable.auto.commit=false`,
  `auto.offset.reset=earliest`, topic `OSPREY_KAFKA_INPUT_STREAM_TOPIC` (default
  `osprey.actions_input` — the same topic our workers consume today). Message decoding:
  JSON/msgpack by default, protobuf when header `encoding: proto`; missing action IDs are
  minted via the snowflake service. Each message enters an ackable priority queue.
- **Priority queue** (`src/priority_queue.rs`): two unbounded async-channel queues (sync +
  async) with a biased select favoring sync actions. Each action carries a oneshot acking
  receiver; the Kafka consumer loop blocks on it (timeout `MAX_ACKING_RECEIVER_WAIT_TIME_MS`,
  default 60 s per compose) and on Ack calls `commit_consumer_state(Async)` — i.e. offsets
  advance only after a worker acked. Nack is a no-op (message reprocessed after restart /
  rebalance). At-least-once.
- **Worker stream** (`src/osprey_bidirectional_stream.rs`, :19950):
  `OspreyCoordinatorService.OspreyBidirectionalStream(stream Request) returns (stream
  OspreyCoordinatorAction)`. Protocol per connection: worker sends
  `Initial(ClientDetails{id})` → coordinator pushes one action → worker sends `AckOrNack`
  (Ack carries `ExecutionResult` + `Verdicts`; both are metrics-only server-side today) →
  coordinator pushes the next. `Disconnect` carries a final ack/nack. Idle connections are
  dropped after `MAX_PQ_RECEIVE_AWAIT_TIME_MS` (default 5000 ms) waiting for the next action.
  **Load balancing is emergent**: one outstanding action per connection caps each worker's
  in-flight work, and any connected worker can pull the next action from the shared queue.
  Client ID is not used for affinity.
- **Sync action RPC** (`src/sync_action_rpc.rs`, :19951):
  `ProcessAction(action_id?, action_name, action_data_json, timestamp) → Verdicts` —
  request/response classification; enqueues at sync priority into the same queue and awaits
  the acking oneshot. Used by `example_data/generate_coordinator_test_data.sh` (grpcurl).
- **Snowflake** (`src/snowflake_client.rs`): action IDs minted against
  `SNOWFLAKE_API_ENDPOINT` (our compose already runs `snowflake-id-worker` on :8088).
- **etcd** (`src/etcd/`, `etcd_config/`, `discovery/`): config watches + TTL-based service
  announcement (pigeon registers `osprey_coordinator` and `osprey_coordinator_sync_action`).
  The etcd client is the legacy `discord/rust-etcd` crate pinned to rev `e3fc824` — **etcd v2
  HTTP API only**, hence `ETCD_ENABLE_V2=true` on the compose etcd service (pinned
  `quay.io/coreos/etcd:v3.5.15`).
- **Proto contract** (repo-root `proto/`): one source of truth feeding both the coordinator's
  `build.rs` (prost/tonic) and `gen-protos.sh` (Python stubs into `osprey_rpc/src`). Messages:
  `OspreyCoordinatorAction{ack_id, action_id, action_name, action_data{json|proto bytes},
  secret_data{json}, timestamp}`, `Request{ActionRequest{Initial|AckOrNack} | Disconnect}`,
  `Ack{ExecutionResult, Verdicts}`, `ProcessActionRequest/Response`.
- **Packaging**: `Dockerfile` — `rust:1.91` + `protobuf-compiler`, `cargo build --release`,
  single-binary entrypoint. `dev_env.sh` exports `ETCD_PEERS`, `PUBSUB_EMULATOR_HOST`,
  `POD_IP`. `BUILD` files are Bazel leftovers (unused here). Local proc-macro crates:
  `etcd_config_derive/`, `metrics_derive/` (+ an embedded `src/metrics/metrics_derive`).

**Build verification**: `cargo check` on rustc 1.98.1 / cargo 1.98.1 / protoc 36.1 — compiles
clean, 0 errors, 211 warnings (mostly dead code). No `Cargo.lock` is committed, so resolution
floats within the declared ranges.

## 2. Upstream state at main (verified via `git fetch upstream` + researcher citations)

Seven commits touch `osprey_coordinator/` since our vendored base `4168854` (2025-12-04):

| SHA | Date | Message |
|---|---|---|
| `7c45a31` | 2026-11-12 | fix(coordinator): compile infinite try_stream! bodies on rustc 1.100 (#613) |
| `ce4e696` | 2026-08-18 | [Performance] Improve engine and coordinator performance (#454) |
| `1581a02` | 2026-08-11 | [coordinator] retry transient snowflake errors (#448) |
| `74c8c85` | 2026-06-25 | Experimental asyncio-native worker + metrics & engine/coordinator improvements (#341) |
| `51a36db` | 2026-06-23 | ci: create license-check workflows (#340) |
| `cd4e499` | 2026-06-04 | [worker] [coordinator] remove unused hashring features (#336) |
| `4168854` | 2025-12-04 | (our base) Add dockerignore, add kafka support for coordinator (#70) |

Full-tree diff `4168854..upstream/main` scoped to `osprey_coordinator/`: **27 files,
+664/−1528**:

- **Deleted (~1.5k lines, #336)**: `hashring/mod.rs` (261), `discovery/ring.rs` (431),
  `discovery/watcher.rs` (289), `discovery/limits.rs` (91), `discovery/types/ring.rs` (58),
  `discovery/error.rs`, plus `pigeon/grpc_client.rs` (289). Rationale per upstream: ring
  routing was Discord-internal, unused in open-source Osprey.
- **Added**: `snowflake_client.rs` +179 (retry transient 429/5xx/transport errors, up to 3
  retries with quadratic 50 ms-base backoff; no retry on permanent 4xx, #448);
  `pub_sub_streaming_pull/message_ack_queue.rs` +93 and `streaming_pull_manager.rs` +319
  (renewal batching, per-tick caps + tests, #454); `main.rs` — new `--service-name` /
  `OSPREY_COORDINATOR_SERVICE_NAME` CLI option (registers `{name}` and `{name}_sync_action`)
  and an `is_shutting_down` gate; `sync_action_rpc.rs` +18 (reject with `Unavailable` while
  draining); `osprey_bidirectional_stream.rs` +2 (bidi acks/sent counters);
  `coordinator_metrics.rs` +6, `pigeon/health.rs` +5, `etcd_watcherd/rpc/server.rs` +10,
  `priority_queue.rs`/`shutdown_handler.rs`/`flow_control.rs`/`pubsub.rs` small hardening.
- **Cargo.toml**: only `license = "Apache-2.0"` and a dev-dependency (`tokio` `test-util`).
  **No dependency bumps**: tonic stays 0.11, prost 0.12, tokio 1.4, rdkafka 0.38, and etcd
  stays the discord/rust-etcd git rev — upstream did not migrate to `etcd-client`.
- **Wire contract**: `git diff 4168854 upstream/main -- proto/osprey/` is **empty** — the
  osprey protos are byte-identical. All proto/ churn is google vendor-tree pruning
  (`proto/google/rpc/code.proto`, `proto/google/type/date.proto` etc. deleted; 87 files,
  −8.6k lines) plus regenerated `osprey_rpc` stubs (gencode vintage churn from newer
  grpcio-tools, +2.7k lines of regen). `build.rs`, `Dockerfile`, `dev_env.sh`, `BUILD` and
  `test_data/` are unchanged.
- **Packaging/CI added upstream**: `.github/workflows/publish-coordinator-image.yml` (publishes
  the coordinator image on releases), `license-check-rust.yml`, `release-osprey-rpc.yml`
  (attaches `osprey-rpc` sdist/zip to releases). Upstream `osprey_rpc/pyproject.toml` now
  declares its own runtime deps: `grpcio>=1.82.1`, `protobuf>=7.35,<8` (ours: `dependencies =
  []`; grpcio is pinned 1.75.1 and protobuf 6.31.1 in the root workspace `common` group).
- Release 1.2.0 notes (cited): engine/coordinator performance work, snowflake retries, grpc 7 /
  grpcio 1.82 adoption for osprey-rpc; 1.2.1 is a certifi security bump only.

Consequence: **the coordinator update is a parity sync of targeted patches, not a rewrite** —
and the wire protocol our Python client must speak is exactly what our vendored stubs already
encode.

## 3. The Python side today (verified locally)

- The async worker (`osprey_async_worker/`) has **no coordinator client**: zero
  `osprey.rpc` imports anywhere under `src/`; `lib/discovery/__init__.py` is empty; there is
  no `lib/pigeon/`, no `lib/etcd/`, no `lib/coordinator_input_stream.py`. Inputs are
  `file|kafka` only (`cli/main.py --input-source`); Kafka consumption is
  `AsyncKafkaInputStream` (kafka-python polled off-loop, manual commit per processed batch,
  group `osprey-workers`). The only "coordinator" reference is a CLI comment describing how a
  coordinator-style stream would ack/nack during graceful shutdown.
- The gevent-era coordinator input stream (`osprey_worker/.../osprey_coordinator_input_stream.py`)
  is gone from our fork (removed with the sync runtime in #46); upstream still ships it.
- `osprey_rpc/` already contains generated Python stubs for both coordinator services
  (`bidirectional_stream/v1/service_pb2_grpc.py`, `sync_action/v1/service_pb2_grpc.py`),
  regenerated by root `gen-protos.sh` (`uv run -m grpc_tools.protoc` from `proto/` into
  `osprey_rpc/src`; the mypy `.pyi` outputs were dropped in #47). `requires-python >=3.14`.
- Integration points the port needs all exist in our fork:
  `AsyncBaseInputStream` (async iterator yielding `BaseAckingContext[Action]`),
  `VerdictsAckingContext` (`osprey_worker/.../sinks/utils/acking_contexts_base.py`), and the
  proto-deserializer plugin hook (`bootstrap_async_action_proto_deserializer` in
  `async_worker/adaptor/plugin_manager.py`).
- Compose: base `docker-compose.yaml` has kafka, clickhouse, postgresosprey, redis,
  snowflake-id-worker, at-kafka, label-consumer + six sidecars; `osprey-worker` runs 12
  replicas consuming `osprey.actions_input` directly. The coordinator overlay
  (`example_docker_compose/run_osprey_with_coordinator/docker-compose.coordinator.yaml`) is
  upstream-lineage and **stale for our stack**: it references bigtable, minio,
  minio-bucket-init and postgres (services we don't have) and sets the gevent-era
  `OSPREY_INPUT_STREAM_SOURCE=osprey_coordinator` worker env, which our async worker ignores.

## 4. Upstream's async coordinator client — the porting candidate (verified from upstream payloads + git)

Upstream `osprey_async_worker/src/osprey/async_worker/lib/coordinator_input_stream.py`
(524 lines, added in #341) is a complete asyncio client:

- `OspreyCoordinatorBiDirectionalStream`: one bidi gRPC stream via `grpc.aio`; outgoing
  `Request`s (initial `ClientDetails`, ack/nacks, graceful `Disconnect`) flow through an
  `asyncio.Queue` consumed as the request iterator; incoming
  `OspreyCoordinatorAction`s are exposed via `__aiter__`; error handling logs/captures
  (sentry) and counts metrics per RPC error code.
- `OspreyCoordinatorInputStream(AsyncBaseInputStream)`: reconnect loop with jittered rotation
  (disconnect after 60–120 s uptime), JSON/proto deserialization (proto path uses the
  `bootstrap_async_action_proto_deserializer` plugin hook, JSON fallback), nack on
  undecodable actions, ack-after-yield carrying `Verdicts` (respecting
  `context.should_nack`), graceful disconnect on shutdown, and pause-and-rotate during rule
  reloads via an `AsyncInputStreamReadySignaler` (mirror of the gevent worker's behavior at
  upstream `osprey_worker/.../osprey_coordinator_input_stream.py:325-331`).
- `GrpcConnectionDiscoveryPool` with three modes: legacy sync-gevent `Directory` (default
  constructor — unusable for us), `from_static(address)` (no etcd), `from_async_discovery`
  (async etcd `AsyncServiceWatcher`, lazy init on first `get_connection()`, random channel
  choice = spreading streams across coordinator pods, backoff while no instances).
- **Upstream has NOT wired it into its CLI** — `--input-source` choices are still
  `file|kafka`; the module ships for embedders. Wiring it into a runtime is fork work.
- Porting the *async-discovery* mode drags in modules our vendored async worker omitted:
  `lib/discovery/async_directory.py` (384 lines), `lib/discovery/hash_ring.py` (80),
  `lib/etcd/sources_provider.py` (218, provides `AsyncInputStreamReadySignaler`), and the
  whole `lib/pigeon/` package (~800 lines). The *static-address* mode needs none of them —
  but the module's top-level imports (`async_directory`, `etcd.sources_provider`) must be
  trimmed or the modules vendored for even static mode to import.
- Our fork diverged from upstream's async worker (rewritten Kafka stream semantics, sink
  concurrency, shutdown drain), so the file needs adaptation, not verbatim copy: verify
  `Action(secret_data=..., encoding=...)` kwargs against our engine's `Action` dataclass and
  reuse our `NoopAckingContext`/`VerdictsAckingContext` machinery.

## 5. Gap analysis — what "run and load balance osprey" takes

Ranked; items 1–3 are the plan-worthy work, 4–6 are constraints/notes.

1. **Async coordinator input-stream client (the real gap).** Port
   `coordinator_input_stream.py` into `osprey_async_worker/lib/`, starting with
   `from_static` mode (worker env points at `osprey-coordinator:19950`; no etcd on the
   Python side — our workers use rules from disk and never touch etcd today). Trim or vendor
   the async-discovery imports. Wire selection into our worker CLI/entrypoint (e.g.
   `--input-source coordinator` or `OSPREY_INPUT_STREAM_SOURCE=coordinator` mirror), keeping
   our graceful-shutdown drain contract (the stream's `stop()` must ack/nack the in-flight
   action and send `Disconnect` inside the existing 10 s budget).
2. **Coordinator parity sync (cheap, wire-compatible).** Apply upstream's post-base changes:
   deletions (#336), snowflake retries (#448), pubsub hardening (#454), rustc 1.100
   `try_stream!` fix (#613 — matters if we bump the toolchain; our Dockerfile pins
   `rust:1.91` which predates the breakage), service-name CLI + sync-action drain gate
   (#341/#454). No proto changes; no Rust dependency changes required.
3. **Compose overlay rewrite for our stack.** Replace the stale overlay with one against our
   base compose: add `etcd` (`quay.io/coreos/etcd:v3.5.15`, `ETCD_ENABLE_V2=true`, health
   check), add `osprey-coordinator` (env: `RUST_LOG`, `ETCD_PEERS=http://etcd:2379`,
   `SNOWFLAKE_API_ENDPOINT=http://snowflake-id-worker:8088`,
   `OSPREY_COORDINATOR_CONSUMER_TYPE=kafka`, bidi/sync ports, `POD_IP`, `OSPREY_KAFKA_*` for
   `osprey.actions_input`, queue timeouts), and a worker override switching input to the
   coordinator (static address). Keep the grpcurl `coordinator-test-data-producer` profile
   (works against :19951; our `snowflake-id-worker` and `example_data/` already exist).
   Decision to plan: whether the worker keeps `deploy.replicas` scaling (coordinator mode
   makes replica count the load-balancer lever) and which consumer group the coordinator uses
   vs. direct-Kafka workers (the two modes must not share a group).
4. **Delivery semantics to preserve**: at-least-once; offsets commit on ack only
   (`commit_consumer_state` is position-based — per-partition ordering caveat if actions are
   nacked mid-stream); one-outstanding-action per connection bounds worker concurrency;
   rotation every 60–120 s keeps streams fresh; idle streams are dropped after
   `MAX_PQ_RECEIVE_AWAIT_TIME_MS` (5000 ms) when the queue is empty, so workers poll by
   reconnecting.
5. **Long-term risk, out of scope**: the etcd v2 API is legacy — the pinned etcd v3.5.15
   image still serves it via `ETCD_ENABLE_V2=true`, but any etcd image bump must re-check v2
   support (or the coordinator migrates to an etcd-v3 crate first). Same story for
   `discord/rust-etcd` (unmaintained) and the old tonic/hyper stack: parity sync now, and a
   dependency modernization (tonic 0.13+, etcd-client) remains optional future work — it is
   not required to run or load-balance.
6. **Non-goals confirmed**: no `osprey_ui`/`ui_api` dependency in the coordinator; pubsub
   path exists upstream but our deployment is Kafka; the Bazel `BUILD` files stay unused;
   `osprey_rpc` upstream-side dependency/publishing changes are optional to adopt (our stubs
   already match the wire contract; grpcio 1.75.1 provides `grpc.aio`).

## 6. Evidence index

- Local: `git fetch upstream && git diff 4168854 upstream/main -- osprey_coordinator/`,
  `git log upstream/main -- osprey_coordinator`, direct reads of `osprey_coordinator/src/**`,
  `proto/osprey/**`, `docker-compose.yaml`, `example_docker_compose/run_osprey_with_coordinator/`,
  `osprey_async_worker/src/**`, `osprey_rpc/`, `gen-protos.sh`; `cargo check` (clean).
- External (researcher, cited inline in `tmp/upstream_report_full.md`): upstream
  `osprey_async_worker/src/osprey/async_worker/lib/coordinator_input_stream.py` and `cli/main.py`,
  coordinator `Cargo.toml`/`build.rs`/`Dockerfile`/`main.rs`/`snowflake_client.rs`/`etcd/client.rs`,
  commit #336/#448/#454/#613/#341 via api.github.com, compose overlay + README at main,
  `release-osprey-rpc.yml`, `publish-coordinator-image.yml`, releases 1.2.0/1.2.1.
- Raw upstream file payloads: `tmp/upstream_payloads/` (untracked scratch; safe to delete
  after planning).
