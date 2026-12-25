# Data Flow

This page describes how events enter the Osprey asyncio worker, how execution results and moderation actions leave it, and which integration boundaries you can adapt without modifying the engine.

## Architecture at a glance

The diagrams below show the pipeline as wired in the tracked Compose template ([`docker-compose.yaml.example`](https://github.com/skywatch-bsky/osprey-atproto/blob/main/docker-compose.yaml.example)). Operators may disable the optional Kafka execution-results sink in their own deployment.

```text
Event and execution-result pipeline:

  AT Protocol Relay (wss://bsky.network)
                 │
                 ▼
      at-kafka (firehose relay)
    ATKAFKA_OSPREY_COMPATIBLE=true
                 │
                 ▼
    Kafka topic: osprey.actions_input
   (created by kafka-topic-creator)
                 │
                 ▼
    osprey-worker (osprey-async-cli run) ◄──► snowflake-id-worker (IDs)
    evaluates SML rules (--max-concurrent 12)
       │          │          │            ◄──► Redis (velocity/cache UDFs)
       ▼          ▼          ▼
  ClickHouse   Kafka topic   AsyncOzoneLabelSink
  (always)     (optional;         │
  osprey_      enabled in         ▼
  execution_   tracked       Bluesky Ozone API
  results      compose)      (labels, lists, tags)
     │         osprey.execution_results
     ▼
  Statistical sidecars
  (out-of-band SQL consumers)
```

```text
Label read and write paths:

  Read path (HasLabel via AsyncLocalDbLabelsService):
    osprey-worker ──► Redis cache ──(on miss)──► PostgreSQL (labels)
                           ▲                             │
                           └─── generation-guarded fill ─┘

  Write paths:
    label-consumer (labeler-tail) ──────────────────────────► PostgreSQL (labels)
    AsyncOzoneLabelSink (after Ozone success)
      ├──► best-effort write-through ───────────────────────► PostgreSQL (labels)
      └──► post-commit invalidation ────────────────────────► Redis cache
```

For how a single event is evaluated against SML rules inside the worker, see [Writing Rules](../rules/index.md). For consumer threading, concurrency limits, and shutdown mechanics, see [Async Runtime](async-runtime.md).

## Getting data in

The container entrypoint ([`entrypoint.sh`](https://github.com/skywatch-bsky/osprey-atproto/blob/main/entrypoint.sh)) launches `osprey-async-cli run` with `--input-source kafka` and reads from `osprey.actions_input` (`OSPREY_KAFKA_INPUT_STREAM_TOPIC`). `OSPREY_KAFKA_GROUP_ID` is required; `OSPREY_KAFKA_OFFSET_RESET` defaults to `latest`; `OSPREY_ASYNC_MAX_CONCURRENT` defaults to `12`.

`AsyncKafkaInputStream.decode()` (`osprey_worker/src/osprey/async_worker/sinks/sink/input_stream.py`) expects each Kafka message value to be a JSON object with this envelope:

```json
{
  "send_time": "2026-01-01T00:00:00.000000Z",
  "data": {
    "action_id": 123,
    "action_name": "app.bsky.feed.post",
    "data": {
      "did": "did:plc:...",
      "eventMetadata": {},
      "operation": {
        "action": "create",
        "collection": "app.bsky.feed.post",
        "record": {"text": "Hello"}
      }
    }
  }
}
```

- `send_time` is parsed as a Go-formatted timestamp.
- `data.action_id` is parsed as an integer action identifier.
- `data.action_name` is the collection NSID for record events, or `identity` or `account` for the corresponding non-record events.
- `data.data` carries the AT Protocol event payload that model files extract via JSON paths (`$.did`, `$.eventMetadata.*`, `$.operation.*`).

The [top-level rules](https://github.com/skywatch-bsky/osprey-atproto/blob/main/example_rules/rules/index.sml) check `IsOperation` for records and `ActionName` for identity and account events. The [record rules](https://github.com/skywatch-bsky/osprey-atproto/blob/main/example_rules/rules/record/index.sml) select posts by operation and collection:

<!-- fmt: off -->

```python
Require(
  rule='rules/record/post/index.sml',
  require_if=(IsCreate or IsUpdate) and Collection == 'app.bsky.feed.post',
)
```

<!-- fmt: on -->

In the tracked Compose stack, `at-kafka` consumes the AT Protocol firehose and publishes this envelope to `osprey.actions_input` when `ATKAFKA_OSPREY_COMPATIBLE=true`. Deterministic fixture events in the same format live in [`example_data/atproto_fixtures.py`](https://github.com/skywatch-bsky/osprey-atproto/blob/main/example_data/atproto_fixtures.py).

For local replay without Kafka, run `osprey-async-cli run --rules-path <dir> --input-source file --input-file <path>` (add `--with-plugins` to load plugin UDFs and sinks instead of stdlib UDFs and stdout output). `AsyncFileInputStream` (`osprey_worker/src/osprey/async_worker/cli/main.py`) reads one JSON object per line. To replay the example above, drop the outer Kafka wrapper, rename `action_id` to `id` and `action_name` to `name`, and keep the inner `data` unchanged:

```json
{"id":123,"name":"app.bsky.feed.post","data":{"did":"did:plc:...","eventMetadata":{},"operation":{"action":"create","collection":"app.bsky.feed.post","record":{"text":"Hello"}}}}
```

Missing `id`, `name`, and `data` default to `0`, `"unknown"`, and `{}`, respectively.

### Input integration seams

The deployed runtime fixes the input transport to Kafka (`entrypoint.sh` passes `--input-source kafka`). The async plugin surface (`osprey_worker/src/osprey/async_worker/adaptor/hookspecs.py`) defines five hooks — `register_async_output_sinks`, `register_udfs`, `register_ast_validators`, `register_action_proto_deserializer`, and `register_udf_helpers` — and does not provide a custom input-stream hook.

To feed events from another platform without modifying `osprey_worker/`, publish Osprey-compatible JSON envelopes to Kafka (as `at-kafka` does) or register a protobuf deserializer with `register_action_proto_deserializer`. Consuming directly from a non-Kafka transport requires engine changes in `osprey_worker/`.

## Getting data out

After the worker evaluates an event, it passes the resulting `ExecutionResult` to every sink returned by `register_async_output_sinks` in [`skywatch_plugins/src/register_async_plugins.py`](https://github.com/skywatch-bsky/osprey-atproto/blob/main/skywatch_plugins/src/register_async_plugins.py).

### Execution results (ClickHouse and optional Kafka)

- **ClickHouse (`AsyncClickhouseExecutionResultsSink`, always registered):** Persists execution results in batches to `osprey_execution_results` (`OSPREY_CLICKHOUSE_TABLE`, schema in [`clickhouse-init/01-init.sql`](https://github.com/skywatch-bsky/osprey-atproto/blob/main/clickhouse-init/01-init.sql), batch size `OSPREY_CLICKHOUSE_BATCH_SIZE`). Rows are flushed at the batch size, or when the oldest buffered row reaches `OSPREY_CLICKHOUSE_FLUSH_INTERVAL_SECONDS` (code default 60) since its append — whichever comes first — so the flush of a low-volume batch starts within one interval of the oldest row's append. Query visibility additionally waits for that insert to complete. The interval also bounds the crash window: rows buffered in memory are lost if the process crashes, because the Kafka input commits may already have advanced past them. Insert-completion latency, transport retries, and re-queues during a ClickHouse outage are separately configured concerns outside this bound. Operators query execution results directly in ClickHouse with SQL, and standalone statistical sidecars read this table out of band.
- **Kafka (`KafkaOutputToThreadSink`, optional):** Publishes execution results to `osprey.execution_results` (`OSPREY_KAFKA_OUTPUT_TOPIC`) when `OSPREY_KAFKA_OUTPUT_SINK` is truthy. The sink defaults to `False` in code and is set to `True` in `docker-compose.yaml.example` so external consumers can subscribe to the results topic; set `OSPREY_KAFKA_OUTPUT_SINK=False` if nothing consumes it.

### Labels and moderation effects (Ozone, PostgreSQL, Redis)

`AsyncOzoneLabelSink` (always registered) applies `AtprotoLabel`, `AtprotoList`, and `AtprotoTag` effects against the Bluesky Ozone API under the single emitting identity `OSPREY_BLUESKY_LABELER_DID`, authenticated with `OSPREY_BLUESKY_PDS_URL`, `OSPREY_BLUESKY_IDENTIFIER`, and `OSPREY_BLUESKY_PASSWORD`. With placeholder credentials from [`.env.example`](https://github.com/skywatch-bsky/osprey-atproto/blob/main/.env.example), label effects remain planned in execution results and are not sent to Ozone: because async session authentication is deferred to first use, each emit attempt fails at Ozone authentication, logs an error, and increments `labels_emitted{status="error"}` until real service-account credentials are configured.

After a successful Ozone label API call, `AsyncOzoneLabelSink` performs a best-effort local write-through to the PostgreSQL `labels` table through `AsyncLocalDbLabelsService`: label additions upsert `(src, uri, val)`, and negations delete only the emitting labeler's matching `(src, uri, val)` row. Both mutations invalidate that URI's Redis cache entry after the database commit. If Redis invalidation fails, the database write still succeeds and own-write visibility becomes bounded by the Redis cache TTL (`OSPREY_LABELS_CACHE_TTL_SECONDS`, default `60` seconds).

Independently, `label-consumer` (`ghcr.io/skywatch-bsky/labeler-tail:latest`) reads labeler DIDs from `labelers.yaml` and ingests external label feeds into the same PostgreSQL `labels` table so `HasLabel` sees labels emitted outside this worker. For how `LABEL_VALUE_SOURCE_DIDS` and `OSPREY_BLUESKY_LABELER_DID` control which sources `HasLabel` trusts, see [Writing Rules](../rules/index.md); for Redis cache key layout and generation-guarded fill guarantees, see [`skywatch_plugins/src/services/AGENTS.md`](https://github.com/skywatch-bsky/osprey-atproto/blob/main/skywatch_plugins/src/services/AGENTS.md).

## Environment variables

The table below lists the main pipeline variables, including the ClickHouse flush interval read directly by the worker. Most are defined in [`docker-compose.yaml.example`](https://github.com/skywatch-bsky/osprey-atproto/blob/main/docker-compose.yaml.example), [`.env.example`](https://github.com/skywatch-bsky/osprey-atproto/blob/main/.env.example), and [`entrypoint.sh`](https://github.com/skywatch-bsky/osprey-atproto/blob/main/entrypoint.sh). `OSPREY_KAFKA_INPUT_STREAM_CLIENT_ID` and `OSPREY_STDOUT_OUTPUT_SINK` also appear in `docker-compose.yaml.example`, but both are sync-runtime leftovers that `osprey-async-cli` ignores.

| Variable | Component | Purpose |
| --- | --- | --- |
| `OSPREY_RULES_PATH` | `osprey-worker` | Ruleset directory passed to `osprey-async-cli run` (default `./example_rules/`). |
| `OSPREY_KAFKA_BOOTSTRAP_SERVERS` | `osprey-worker` | JSON list of Kafka broker addresses (default `["kafka:29092"]`). |
| `OSPREY_KAFKA_INPUT_STREAM_TOPIC` | `osprey-worker` | Kafka topic for incoming actions (default `osprey.actions_input`). |
| `OSPREY_KAFKA_GROUP_ID` | `osprey-worker` | Required Kafka consumer group ID (`osprey-workers` in tracked compose). |
| `OSPREY_KAFKA_OFFSET_RESET` | `osprey-worker` | Offset reset policy when no committed offset exists (default `latest`). |
| `OSPREY_KAFKA_MAX_POLL_INTERVAL_MS` | `osprey-worker` | Maximum time between Kafka polls before the consumer leaves its group (default `300000`). |
| `OSPREY_KAFKA_MAX_RECORDS` | `osprey-worker` | Records per poll batch, committed after processing (default `1`). |
| `OSPREY_ASYNC_MAX_CONCURRENT` | `osprey-worker` | Maximum concurrent async UDF executions per worker (default `12`). |
| `SNOWFLAKE_API_ENDPOINT` | `osprey-worker` | Endpoint for `snowflake-id-worker` (`http://snowflake-id-worker:8088`). |
| `ATKAFKA_RELAY_HOST` | `at-kafka` | AT Protocol firehose relay WebSocket URL (`wss://bsky.network`). |
| `ATKAFKA_BOOTSTRAP_SERVERS` | `at-kafka` | Kafka broker address for firehose output (`kafka:29092`). |
| `ATKAFKA_OUTPUT_TOPIC` | `at-kafka` | Destination Kafka topic (`osprey.actions_input`). |
| `ATKAFKA_OSPREY_COMPATIBLE` | `at-kafka` | Emits the Osprey JSON envelope when set to `true`. |
| `ATKAFKA_IGNORED_COLLECTIONS` | `at-kafka` | Comma-separated AT Protocol collections skipped at ingest (`app.bsky.feed.like`). |
| `OSPREY_CLICKHOUSE_HOST` | `osprey-worker` | ClickHouse HTTP hostname (`clickhouse`). |
| `OSPREY_CLICKHOUSE_PORT` | `osprey-worker` | ClickHouse HTTP port (`8123`). |
| `OSPREY_CLICKHOUSE_USER` | `osprey-worker` | ClickHouse username (`default`). |
| `CLICKHOUSE_PASSWORD` | `clickhouse`, `osprey-worker` | ClickHouse password (wired into `OSPREY_CLICKHOUSE_PASSWORD`). |
| `OSPREY_CLICKHOUSE_DB` | `osprey-worker` | ClickHouse database (`default`). |
| `OSPREY_CLICKHOUSE_TABLE` | `osprey-worker` | ClickHouse execution-results table (`osprey_execution_results`). |
| `OSPREY_CLICKHOUSE_BATCH_SIZE` | `osprey-worker` | Maximum rows per ClickHouse insert batch (`10000`). |
| `OSPREY_CLICKHOUSE_FLUSH_INTERVAL_SECONDS` | `osprey-worker` | Maximum buffered batch age before a flush starts (default `60` seconds; positive integer). |
| `OSPREY_KAFKA_OUTPUT_SINK` | `osprey-worker` | Enables the optional Kafka execution-results sink (`False` in code, `True` in tracked compose). |
| `OSPREY_KAFKA_OUTPUT_TOPIC` | `osprey-worker` | Destination topic for Kafka execution results (`osprey.execution_results`). |
| `OSPREY_KAFKA_OUTPUT_CLIENT_ID` | `osprey-worker` | Client ID for the Kafka output producer (`localhost`). |
| `POSTGRES_HOSTS` | `osprey-worker` | JSON mapping providing the `osprey_db` PostgreSQL DSN for label reads and write-through. |
| `POSTGRES_PASSWORD` | `postgresosprey`, `osprey-worker`, `label-consumer` | PostgreSQL password referenced in DSNs. |
| `LABEL_CONSUMER_CONFIG` | `label-consumer` | Path to mounted `labelers.yaml` (`/etc/label-consumer/labelers.yaml`). |
| `LABEL_CONSUMER_POSTGRES_DSN` | `label-consumer` | PostgreSQL DSN where `label-consumer` writes ingested labels. |
| `OSPREY_REDIS_SERVERS` | `osprey-worker` | JSON list of Redis endpoints (`["redis:6379"]`). |
| `OSPREY_REDIS_MODE` | `osprey-worker` | Redis topology mode (`standalone`). |
| `OSPREY_REDIS_DB` | `osprey-worker` | Redis database index (`0`). |
| `OSPREY_BLUESKY_LABELER_DID` | `osprey-worker` | Single labeler DID used for Ozone emission and local write-through. |
| `OSPREY_BLUESKY_PDS_URL` | `osprey-worker` | PDS URL authenticating the labeler service account. |
| `OSPREY_BLUESKY_IDENTIFIER` | `osprey-worker` | Handle of the labeler service account. |
| `OSPREY_BLUESKY_PASSWORD` | `osprey-worker` | App password of the labeler service account. |
| `LABEL_VALUE_SOURCE_DIDS` | `osprey-worker` | JSON array of trusted labeler DIDs for `HasLabel` reads (keep aligned with `labelers.yaml`). |

To write custom UDFs, output sinks, or helpers for this pipeline, see [Integrations & Plugins](integrations.md).
