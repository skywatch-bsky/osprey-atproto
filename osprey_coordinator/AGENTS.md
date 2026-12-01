# Osprey Coordinator

Last verified: 2026-11-15

## Purpose
The load-balancing front door for the Osprey rules engine: a standalone Rust gRPC
service that consumes actions from Kafka (or GCP PubSub) and distributes them to
connected osprey workers over a bidirectional stream — one outstanding action per
worker connection, with worker ack/nack driving Kafka offset commits. Also serves
a synchronous `ProcessAction` RPC for request/response classification.

## Contracts
- **Exposes**: `OspreyCoordinatorService.OspreyBidirectionalStream` (default :19950).
  Worker sends `Initial(ClientDetails)`, then one `AckOrNack` per delivered action
  (Ack may carry `ExecutionResult` + `Verdicts`); `Disconnect` carries a final
  ack/nack. `OspreyCoordinatorSyncActionService.ProcessAction` (:19951) returns
  `Verdicts` for a single action and mints snowflake action IDs.
- **Acknowledgment behavior**: Kafka auto-commit is disabled; ack calls
  `commit_consumer_state` and nack is a no-op. This commits consumer state,
  not an individual message offset; do not infer a per-message delivery
  guarantee from it. One shared ackable priority queue gives sync-action
  entries priority over Kafka-sourced ones.
- **Expects**: `ETCD_PEERS` (etcd **v2** API — the etcd service must run with
  `ETCD_ENABLE_V2=true`), `OSPREY_KAFKA_BOOTSTRAP_SERVERS` /
  `OSPREY_KAFKA_INPUT_STREAM_TOPIC` / `OSPREY_KAFKA_GROUP_ID`,
  `SNOWFLAKE_API_ENDPOINT`. Announces itself into etcd discovery (pigeon) as
  `osprey_coordinator` and `osprey_coordinator_sync_action`.

## Package boundaries and verification
This is a standalone Rust 2021 package, not a uv workspace member. The base
`docker-compose.yaml` runs the async worker directly from Kafka, without this
coordinator. Treat coordinator integration as a separate deployment path.

`Cargo.toml` depends on two local procedural-macro crates: `etcd_config_derive/`
and `metrics_derive/`. Keep their changes aligned with their consumers in `src/`.
From this directory, use `cargo check` and `cargo test` to verify Rust changes;
`build.rs` requires the protobuf compiler. Historical upstream comparisons are
recorded in repository documentation; re-check them before planning a sync.

## Key Files
- `src/main.rs` — service wiring: consumer (`kafka|pubsub`), bidi + sync gRPC
  servers, metrics workers, shutdown.
- `src/osprey_bidirectional_stream.rs` — the worker load-balancing stream
  (one outstanding action per connection).
- `src/consumer/kafka.rs` — rdkafka `StreamConsumer`; ack → offset commit.
- `src/snowflake_client.rs` — ID minting against `snowflake-id-worker`.
- `build.rs` — compiles repo-root `../proto` osprey protos + vendored google protos.
- `Dockerfile` — `rust:1.91` + protobuf-compiler; single-binary image.

## Gotchas
- The etcd client is the legacy `discord/rust-etcd` crate — **v2 HTTP API only**;
  without `ETCD_ENABLE_V2=true` on the etcd server, registration/discovery breaks.
  Do not bump the etcd image without re-checking v2 support.
- `example_docker_compose/run_osprey_with_coordinator/` is a separate example,
  not a drop-in override for the base Compose stack. The deployed async worker
  uses Kafka input directly; do not assume the example's worker environment
  enables a coordinator client in the current runtime.
- Proto source of truth is the repo-root `proto/` directory: `build.rs` (Rust)
  and `gen-protos.sh` (Python stubs into `osprey_rpc/src`) both consume it.
  Edit protos only there, then re-run `./gen-protos.sh`.
- Stream actions are JSON (default) or proto encoded (Kafka header
  `encoding: proto`).
- Upstream's async worker ships `lib/coordinator_input_stream.py` (a full asyncio
  client) but its CLI does not expose coordinator input; our vendored async
  worker omits that module entirely.
