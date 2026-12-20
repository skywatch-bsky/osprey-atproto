# Async Worker Runtime

The `osprey-worker` compose service runs the asyncio runtime in
`osprey_worker/src/osprey/async_worker/`, alongside the engine and worker libraries. The gevent runtime and its
`osprey-worker-gevent` rollback entrypoint were removed in #46.

## What runs now

- `entrypoint.sh osprey-worker` execs `osprey-async-cli run` with the
  configured ruleset (`OSPREY_RULES_PATH`, default `./example_rules/`),
  `--with-plugins`, and Kafka input.
- `--with-plugins` loads only the `osprey_async_plugin` entry-point group.
  Skywatch's glue lives in `skywatch_plugins/src/async_register.py`: it
  registers the same UDFs as the sync plugin, wraps the three sync output
  sinks (ClickHouse results, Ozone labels, Kafka output) in `to_thread`
  bridges, binds the async `HasLabel` to a `LocalDbLabelsService` adapter,
  and starts the prometheus listener plus a 1/60s liveliness tick.
- Consume loop is sequential (one action at a time); concurrency lives
  inside action execution (`--max-concurrent` UDF semaphore, default 12).
  Blocking-I/O UDFs (cache, DNS/URL resolution, ML scorers, verify) ride the
  sanctioned legacy `execute_async=True` thread-pool path; pure-computation
  UDFs run inline.
- The deployment framework (compose replicas, per-worker processes) is
  unchanged — upstream's async CLI ships no process/partition supervisor.

## Environment / flag mapping

| Compose env | CLI flag | Consumer |
|---|---|---|
| `OSPREY_KAFKA_INPUT_STREAM_TOPIC` | `--kafka-topic` (default `osprey.actions_input`) | `AsyncKafkaInputStream` |
| `OSPREY_KAFKA_BOOTSTRAP_SERVERS` (JSON list) | `--kafka-bootstrap-servers` (comma-separated; entrypoint strips JSON punctuation) | `KafkaConsumer(bootstrap_servers=...)` |
| `OSPREY_KAFKA_GROUP_ID` (required) | `--kafka-group-id` | consumer group / offsets |
| `OSPREY_KAFKA_OFFSET_RESET` (unset ⇒ `latest`) | `--kafka-offset-reset` | first poll position for a new group |
| `OSPREY_ASYNC_MAX_CONCURRENT` (unset ⇒ 12) | `--max-concurrent` | async UDF semaphore |
| `OSPREY_RULES_PATH` (unset ⇒ `./example_rules/`) | `--rules-path` | `StaticSourcesProvider` |

All other `OSPREY_*` envs (ClickHouse, Redis, Postgres, Bluesky/Ozone,
Shield, spam-local models, snowflake, metrics) are read by the shared
`CONFIG` singleton exactly as before. `OSPREY_INPUT_STREAM_SOURCE` is gone —
async input selection is flag-driven. `OSPREY_RULES_SINK_NUM_WORKERS` has no
async counterpart (see below). `OSPREY_PROM_METRICS_PORT`/`_ADDR` are read by
the glue (compose: 8089/0.0.0.0).

Rollback: none since #46 — the gevent runtime and its entrypoint are gone.
Roll forward by pinning the previous async-worker image tag.

## Kafka semantics: gevent vs async

| Aspect | gevent worker (before #44) | async worker (#44) |
|---|---|---|
| Consumer | kafka-python `PatchedKafkaConsumer` (FairRLock patch), plugin `KafkaInputStream` | plain kafka-python on one executor thread (`AsyncKafkaInputStream`) |
| Group / assignment | `OSPREY_KAFKA_GROUP_ID` (`osprey-workers`), `RoundRobinPartitionAssignor` | `--kafka-group-id` (`osprey-workers`), kafka-python default assignors |
| Offset reset (no committed offset / new group) | kafka-python default `latest` — the old consumer constructor set no `auto_offset_reset` | `--kafka-offset-reset` (default `latest`), wired from `OSPREY_KAFKA_OFFSET_RESET` — unset in compose ⇒ `latest`; behavior matches by default, not by construction |
| Offset commits | client auto-commit (`enable_auto_commit=True`, 5s interval; no explicit `commit()` anywhere in the fork; acking contexts are `NoopAckingContext`) | manual commit, auto-commit disabled: `consumer.commit()` only after the polled batch has been fully yielded/processed |
| Redelivery window | crash can lose unprocessed actions and can replay processed-but-uncommitted ones (possible loss and replay; auto-commit fires on the 5s timer whether or not processing completed, so at-least-once is not guaranteed) | at-least-once processing/attempt semantics: a crash reprocesses the entire in-flight batch (bounded by `max_records`); durable sink delivery is a separate concern — the ClickHouse sink buffers up to `OSPREY_CLICKHOUSE_BATCH_SIZE` rows in memory and flushes that buffer on shutdown via the sink stop chain |
| Backpressure | sequential single-record `next(consumer)`; no queue on the plugin path | sequential consume; poll capped by `max_records`; sink drains one action at a time |
| Decode errors | logged + Sentry + skipped, offset advances | logged + skipped, offset advances (commit at batch end includes skips) |
| Sampling | `ActionSampler` over `ActionConfigs` config subkey | same (`osprey_skip_async` data flag additionally skips) |
| New knobs | `OSPREY_RULES_SINK_NUM_WORKERS` (80 greenlets) | `--max-concurrent` (async UDF semaphore, default 12) |

## Shutdown

Earlier sync runtime releases had no signal handler and no output-sink teardown
(SIGTERM → default kill). The async CLI installs SIGTERM/SIGINT handlers that
set an asyncio event and run a bounded drain (hard-coded 10s: input-stream
stop + in-flight action, cancellation fallback, sink errors surfaced), then
logs `Async worker shutdown complete`. Compose sets `stop_grace_period: 60s`
to bound the container side (drain + kafka consumer close + interpreter
teardown). `docker compose kill -s SIGTERM osprey-worker` (or `docker stop`)
observes the drain.

## Concurrency and sink semantics

- Before: `PooledSink` with 80 greenlets (`OSPREY_RULES_SINK_NUM_WORKERS`)
  and per-sink `gevent.Timeout` 5s / retries 0; sink fan-out via
  `MultiOutputSink`.
- Now: sequential `classify_one` per action with internal UDF concurrency;
  fan-out via `AsyncMultiOutputSink` (`asyncio.gather`), per-sink
  `asyncio.timeout` + retries. The transitional `to_thread` wrappers pin
  explicit budgets — ClickHouse 30s, Ozone 30s, Kafka output 10s — instead of
  the async runtime's 2s default.

## Known transitional limitations (#45/#46)

- Sync sinks run via `ToThreadOutputSink`; native async ports are #45.
- Blocking UDFs run via the legacy `execute_async=True` thread-pool path;
  native async ports are #45.
- No Envoy check server equivalent (`envoy_status` is sync-only; nothing in
  compose health-checks the worker).
- The liveliness metric keeps the name `gevent_tick_duration` for dashboard
  continuity, produced by a daemon thread instead of the gevent watcher.
- The ClickHouse sink's `stop()` now flushes the buffered batch through the
  sink stop chain (wired during the async runtime migration; the pre-existing
  missing-argument latent bug in that call is fixed).
