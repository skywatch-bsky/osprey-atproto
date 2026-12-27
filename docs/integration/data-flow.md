# Data Flow

Osprey plugs into your platform rather than replacing it. Your systems publish events to Kafka, Osprey evaluates each event against SML rules, and output sinks deliver execution results and moderation actions downstream. Every path in that pipeline crosses an integration seam you can adapt without modifying the engine.

## Architecture at a glance

The tracked Compose template ([`docker-compose.yaml.example`](https://github.com/skywatch-bsky/osprey-atproto/blob/main/docker-compose.yaml.example)) wires the pipeline as the diagrams show. You can disable the optional Kafka execution-results sink in your own deployment.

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

To install and run the stack locally, start with [Installation](../getting-started/installation.md).

## Getting data in

The container entrypoint ([`tools/entrypoint.sh`](https://github.com/skywatch-bsky/osprey-atproto/blob/main/tools/entrypoint.sh)) launches `osprey-async-cli run` with `--input-source kafka`, and Osprey reads events from the topic in `OSPREY_KAFKA_INPUT_STREAM_TOPIC` (default `osprey.actions_input`). `OSPREY_KAFKA_GROUP_ID` is required; `OSPREY_KAFKA_OFFSET_RESET` defaults to `latest`; `OSPREY_ASYNC_MAX_CONCURRENT` defaults to `12`.

Osprey expects each Kafka message value to be a JSON object with this envelope:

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

- Osprey parses `send_time` as a Go-formatted timestamp.
- `data.action_id` is an integer action identifier.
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

For local replay without Kafka, run `osprey-async-cli run --rules-path <dir> --input-source file --input-file <path>` (add `--with-plugins` to load plugin UDFs and sinks instead of stdlib UDFs and stdout output). The file input reads one JSON object per line. To replay the example above, drop the outer Kafka wrapper, rename `action_id` to `id` and `action_name` to `name`, and keep the inner `data` unchanged:

```json
{"id":123,"name":"app.bsky.feed.post","data":{"did":"did:plc:...","eventMetadata":{},"operation":{"action":"create","collection":"app.bsky.feed.post","record":{"text":"Hello"}}}}
```

Missing `id`, `name`, and `data` default to `0`, `"unknown"`, and `{}`, respectively.

### Input integration seams

The deployed runtime fixes the input transport to Kafka: `tools/entrypoint.sh` passes `--input-source kafka`. The async plugin surface ([`osprey_worker/src/osprey/async_worker/adaptor/hookspecs.py`](https://github.com/skywatch-bsky/osprey-atproto/blob/main/osprey_worker/src/osprey/async_worker/adaptor/hookspecs.py)) defines five hooks (`register_async_output_sinks`, `register_udfs`, `register_ast_validators`, `register_action_proto_deserializer`, and `register_udf_helpers`) and does not provide a custom input-stream hook.

To feed events from another platform without modifying `osprey_worker/`, publish Osprey-compatible JSON envelopes to Kafka (as `at-kafka` does) or register a protobuf deserializer with `register_action_proto_deserializer`. Consuming directly from a non-Kafka transport requires engine changes in `osprey_worker/`; the [Development setup](../DEVELOPMENT.md) page covers the environment for those changes.

## Getting data out

After Osprey evaluates an event, the worker passes the resulting `ExecutionResult` to every sink returned by `register_async_output_sinks` in [`skywatch_plugins/src/register_async_plugins.py`](https://github.com/skywatch-bsky/osprey-atproto/blob/main/skywatch_plugins/src/register_async_plugins.py).

### Execution results (ClickHouse and optional Kafka)

- **ClickHouse (`AsyncClickhouseExecutionResultsSink`, always registered):** Osprey persists execution results in batches to `osprey_execution_results` (`OSPREY_CLICKHOUSE_TABLE`, schema in [`clickhouse-init/01-init.sql`](https://github.com/skywatch-bsky/osprey-atproto/blob/main/clickhouse-init/01-init.sql)). A flush starts when the buffer holds `OSPREY_CLICKHOUSE_BATCH_SIZE` rows or when the oldest buffered row has waited `OSPREY_CLICKHOUSE_FLUSH_INTERVAL_SECONDS` (code default `60`), whichever comes first. On a low-volume deployment the interval, not the batch size, starts each flush. Rows become visible to SQL queries only after that insert completes. The interval also bounds the crash window: rows buffered in memory are lost if the process crashes, because Kafka input commits may already have advanced past them. The interval bounds when a flush starts, not how long the insert takes or how Osprey retries a ClickHouse outage. Query execution results directly in ClickHouse with SQL; standalone statistical sidecars read this table out of band.
- **Kafka (`KafkaOutputToThreadSink`, optional):** Osprey publishes execution results to `osprey.execution_results` (`OSPREY_KAFKA_OUTPUT_TOPIC`) when `OSPREY_KAFKA_OUTPUT_SINK` is truthy. The sink defaults to `False` in code, and the tracked Compose example sets it to `True` so external consumers can subscribe to the results topic. Set `OSPREY_KAFKA_OUTPUT_SINK=False` if nothing consumes the topic.

### Labels and moderation effects (Ozone, PostgreSQL, Redis)

`AsyncOzoneLabelSink` (always registered) applies `AtprotoLabel`, `AtprotoList`, and `AtprotoTag` effects against the Bluesky Ozone API. The sink emits under the single identity `OSPREY_BLUESKY_LABELER_DID` and authenticates with `OSPREY_BLUESKY_PDS_URL`, `OSPREY_BLUESKY_IDENTIFIER`, and `OSPREY_BLUESKY_PASSWORD`. With placeholder credentials from [`.env.example`](https://github.com/skywatch-bsky/osprey-atproto/blob/main/.env.example), label effects remain planned in execution results and never reach Ozone: because async session authentication waits for first use, each emit attempt fails at Ozone authentication, logs an error, and increments `labels_emitted{status="error"}` until you configure real service-account credentials.

After a successful Ozone label API call, `AsyncOzoneLabelSink` performs a best-effort local write-through to the PostgreSQL `labels` table through `AsyncLocalDbLabelsService`: label additions upsert `(src, uri, val)`, and negations delete only the emitting labeler's matching `(src, uri, val)` row. Both mutations invalidate that URI's Redis cache entry after the database commit. If Redis invalidation fails, the database write still succeeds, and own-write visibility becomes bounded by the Redis cache TTL (`OSPREY_LABELS_CACHE_TTL_SECONDS`, default `60` seconds).

Independently, `label-consumer` (`ghcr.io/skywatch-bsky/labeler-tail:latest`) reads labeler DIDs from `labelers.yaml` and ingests external label feeds into the same PostgreSQL `labels` table, so `HasLabel` sees labels emitted outside this worker. For how `LABEL_VALUE_SOURCE_DIDS` and `OSPREY_BLUESKY_LABELER_DID` control which sources `HasLabel` trusts, see [Rule Development](../rules/index.md); for the Redis cache key layout and generation-guarded fill guarantees, see [Async Runtime](async-runtime.md).

## Environment variables

The pipeline reads its configuration from the environment variables in this table. Most come from [`docker-compose.yaml.example`](https://github.com/skywatch-bsky/osprey-atproto/blob/main/docker-compose.yaml.example), [`.env.example`](https://github.com/skywatch-bsky/osprey-atproto/blob/main/.env.example), and [`tools/entrypoint.sh`](https://github.com/skywatch-bsky/osprey-atproto/blob/main/tools/entrypoint.sh). `OSPREY_KAFKA_INPUT_STREAM_CLIENT_ID` and `OSPREY_STDOUT_OUTPUT_SINK` also appear in `docker-compose.yaml.example`, but the asyncio worker reads neither variable, so this table omits them.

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
| `OSPREY_CLICKHOUSE_HOST` | `osprey-worker` | ClickHouse HTTP hostname (`localhost` in code, `clickhouse` in the Compose example). |
| `OSPREY_CLICKHOUSE_PORT` | `osprey-worker` | ClickHouse HTTP port (`8123`). |
| `OSPREY_CLICKHOUSE_USER` | `osprey-worker` | ClickHouse username (`default`). |
| `CLICKHOUSE_PASSWORD` | `clickhouse`, `osprey-worker` | ClickHouse password (wired into `OSPREY_CLICKHOUSE_PASSWORD`). |
| `OSPREY_CLICKHOUSE_DB` | `osprey-worker` | ClickHouse database (`default`). |
| `OSPREY_CLICKHOUSE_TABLE` | `osprey-worker` | ClickHouse execution-results table (`osprey_execution_results`). |
| `OSPREY_CLICKHOUSE_BATCH_SIZE` | `osprey-worker` | Maximum rows per ClickHouse insert batch (`1000` in code, `10000` in tracked compose). |
| `OSPREY_CLICKHOUSE_FLUSH_INTERVAL_SECONDS` | `osprey-worker` | Maximum buffered batch age before a flush starts (default `60` seconds; positive integer). |
| `OSPREY_KAFKA_OUTPUT_SINK` | `osprey-worker` | Enables the optional Kafka execution-results sink (`False` in code, `True` in tracked compose). |
| `OSPREY_KAFKA_OUTPUT_TOPIC` | `osprey-worker` | Destination topic for Kafka execution results (`osprey.execution_results`). |
| `OSPREY_KAFKA_OUTPUT_CLIENT_ID` | `osprey-worker` | Client ID for the Kafka output producer (`localhost`). |
| `POSTGRES_HOSTS` | `osprey-worker` | JSON mapping providing the `osprey_db` PostgreSQL DSN for label reads and write-through. |
| `POSTGRES_PASSWORD` | `postgresosprey`, `osprey-worker`, `label-consumer` | PostgreSQL password referenced in DSNs. |
| `LABEL_CONSUMER_CONFIG` | `label-consumer` | Path to mounted `labelers.yaml` (`/etc/label-consumer/labelers.yaml`). |
| `LABEL_CONSUMER_POSTGRES_DSN` | `label-consumer` | PostgreSQL DSN where `label-consumer` writes ingested labels. |
| `OSPREY_REDIS_SERVERS` | `osprey-worker` | JSON list of Redis endpoints (tracked Compose example: `["redis:6379"]`). |
| `OSPREY_REDIS_MODE` | `osprey-worker` | Redis topology mode (`standalone`). |
| `OSPREY_REDIS_DB` | `osprey-worker` | Redis database index (`0`). |
| `OSPREY_BLUESKY_LABELER_DID` | `osprey-worker` | Single labeler DID used for Ozone emission and local write-through. |
| `OSPREY_BLUESKY_PDS_URL` | `osprey-worker` | PDS URL authenticating the labeler service account. |
| `OSPREY_BLUESKY_IDENTIFIER` | `osprey-worker` | Handle of the labeler service account. |
| `OSPREY_BLUESKY_PASSWORD` | `osprey-worker` | App password of the labeler service account. |
| `LABEL_VALUE_SOURCE_DIDS` | `osprey-worker` | JSON array of trusted labeler DIDs for `HasLabel` reads (keep aligned with `labelers.yaml`). |

To write custom UDFs, output sinks, or helpers for this pipeline, see [Integrations](integrations.md).
