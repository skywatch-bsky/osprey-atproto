# Async Runtime

The deployed worker runs on Python 3.14's `asyncio` event loop through `osprey-async-cli run`. Root [`entrypoint.sh`](https://github.com/skywatch-bsky/osprey-atproto/blob/main/entrypoint.sh) maps the `osprey-worker` Docker command to:

```bash
uv run osprey-async-cli run \
    --rules-path "${OSPREY_RULES_PATH:-./example_rules/}" \
    --with-plugins \
    --input-source kafka \
    --kafka-topic "${OSPREY_KAFKA_INPUT_STREAM_TOPIC:-osprey.actions_input}" \
    --kafka-bootstrap-servers ... \
    --kafka-group-id "${OSPREY_KAFKA_GROUP_ID:?...}" \
    --kafka-offset-reset "${OSPREY_KAFKA_OFFSET_RESET:-latest}" \
    --max-concurrent "${OSPREY_ASYNC_MAX_CONCURRENT:-12}"
```

The public default stack's operator-provided system requirements for its 12-worker, 24-partition topology are in the root [System requirements](../../README.md#system-requirements) section.

`osprey.async_worker` is the sole deployed worker runtime. It reuses `osprey.engine` for SML parsing, AST validation (`validate_sources`), execution-graph compilation (`compile_execution_graph`), and the `ExecutionContext` and `UDFRegistry` types, and imports shared configuration, metrics, and acknowledgement base classes from `osprey.worker`. The separate `osprey-cli` entry point only publishes rules (`push-rules`); it does not run the worker.

## Startup sequence

In [`osprey_worker/src/osprey/async_worker/cli/main.py`](https://github.com/skywatch-bsky/osprey-atproto/blob/main/osprey_worker/src/osprey/async_worker/cli/main.py), `osprey-async-cli run` executes startup in a fixed order:

1. **Configuration:** `init_config()` loads environment variables into the global `CONFIG` singleton and sets the worker-type metric tag to `async`.
2. **Plugin discovery (`--with-plugins`):** `bootstrap_plugin_engine()` loads the first-party async stdlib plugin and all installed packages in the `osprey_async_plugin` entry-point group, then runs hooks in order:
   - `bootstrap_async_ast_validators()` collects `register_ast_validators`.
   - `bootstrap_async_udfs(config)` collects `register_udfs` (plugin UDFs override stdlib UDFs that share the same class name), validates and applies `OSPREY_ASYNC_UDF_DEFAULT_TIMEOUT`, and binds runtime helpers from `register_udf_helpers`.
   - `AsyncOspreyEngine` loads the ruleset via `StaticSourcesProvider(Sources.from_path(rules_path))`, attaches the `ConfigRegistry` validator, validates sources, compiles the initial `ExecutionGraph` synchronously, and calls `gc.collect()` followed by `gc.freeze()` (`_freeze_resident_graph`) so the collector stops rescanning the resident graph on each cycle. When dynamic source updates occur, recompilation runs on a single-worker `ThreadPoolExecutor` so the event loop stays responsive; compile errors keep the previous active graph.
   - `bootstrap_async_output_sinks(config)` collects `register_async_output_sinks` into an `AsyncMultiOutputSink`. If no plugin registers a sink, the CLI logs a warning and falls back to `AsyncStdoutOutputSink`.
   - The hook specification in [`adaptor/hookspecs.py`](https://github.com/skywatch-bsky/osprey-atproto/blob/main/osprey_worker/src/osprey/async_worker/adaptor/hookspecs.py) also declares `register_action_proto_deserializer`.
3. **Stdlib-only mode (no `--with-plugins`):** `bootstrap_stdlib_engine()` loads only stdlib UDFs and validators with `AsyncStdoutOutputSink`. It registers no native async UDFs, so native async UDF timeout configuration does not apply.
4. **Stream attachment and lifecycle:** The CLI builds the configured input stream (`AsyncKafkaInputStream`, `AsyncFileInputStream`, or an empty `AsyncStaticInputStream`), wires it into `AsyncRulesSink`, and runs `rules_sink.run()` until completion or a `SIGTERM`/`SIGINT` signal. On signal, the CLI calls `rules_sink.stop()` and waits up to 10 seconds for the task to drain before cancelling it.

## Kafka consumer thread bridge and acknowledgement

`build_kafka_input_stream()` reads the poll controls `OSPREY_KAFKA_MAX_POLL_INTERVAL_MS` (default `300000`) and `OSPREY_KAFKA_MAX_RECORDS` (default `1`) from the environment after `init_config()`, rejects boolean and non-positive values for both keys before any consumer is constructed, and creates a `kafka-python` `KafkaConsumer` with `enable_auto_commit=False`, `max_poll_interval_ms`, and `max_poll_records` set from them. The tracked Compose example forwards both keys through defaulted `${VAR}` interpolation with matching `.env.example` values; the controls apply when the worker process starts, so operators with gitignored local copies of the Compose example must add the same environment passthrough (or refresh their copy) to use them.

Because `kafka-python` is blocking, `AsyncKafkaInputStream` in [`sinks/sink/input_stream.py`](https://github.com/skywatch-bsky/osprey-atproto/blob/main/osprey_worker/src/osprey/async_worker/sinks/sink/input_stream.py) runs `poll()` (default `poll_timeout_ms=1000`, `max_records=1`), `commit()`, and `close()` on a dedicated single-worker `ThreadPoolExecutor` (`async-kafka-consumer`). Keeping poll timeouts bounded lets `stop()` interrupt cleanly between polls without blocking the event loop.

Each Kafka record value is decoded as JSON with the envelope `{"send_time": ..., "data": {"action_id": ..., "action_name": ..., "data": {...}}}` into an `Action`. Records that fail to decode are logged and skipped without stopping the stream.

`AsyncKafkaInputStream` yields each decoded action wrapped in `NoopAckingContext` (a `BaseAckingContext` subclass whose `__exit__` calls `_ack()` or `_nack()` based on `should_nack`). `AsyncRulesSink.run()` in [`sinks/sink/rules_sink.py`](https://github.com/skywatch-bsky/osprey-atproto/blob/main/osprey_worker/src/osprey/async_worker/sinks/sink/rules_sink.py) iterates `async for message_context in self._input_stream` and processes each action to completion before advancing the generator.

Offsets are committed manually once per polled batch, only after every decoded record in that batch has been processed and only if the stream has not been stopped. With `enable_auto_commit=False`, this provides at-least-once delivery: a crash mid-batch reprocesses the batch on restart rather than losing actions to an offset committed before execution.

If Kafka rejects that commit with `kafka.errors.CommitFailedError` — the consumer left its group during a rebalance, and the next ordinary poll rejoins it — the stream logs a warning and returns to polling without attempting another commit first. Every record of the rejected batch was already processed before the commit, so duplicate processing is possible but not guaranteed. Any other commit error propagates and fails the worker. Keep per-batch wall time — `OSPREY_KAFKA_MAX_RECORDS` actions processed serially, plus poll and commit overhead — comfortably below `OSPREY_KAFKA_MAX_POLL_INTERVAL_MS`; one slow action can still exceed it, and a smaller record cap shortens each batch.

Before invoking the executor, `AsyncRulesSink` skips any action whose `data` sets `osprey_skip_async` to a truthy value, assigns a generated snowflake ID if `action_id` is missing, and applies `ActionSampler` using per-action `sample_rate` values from `ActionConfigs`.

## Per-event execution and concurrency

`AsyncRulesSink` consumes one event at a time from the input stream. Inside a single event, `executor.execute()` in [`osprey_worker/src/osprey/async_worker/executor.py`](https://github.com/skywatch-bsky/osprey-atproto/blob/main/osprey_worker/src/osprey/async_worker/executor.py) evaluates the dependency graph across three UDF paths:

- **Sync UDFs (`execute_async=False`):** Pure computation, run inline on the event loop. When async tasks are pending, the loop yields via `await asyncio.sleep(0)` every 100 inline steps.
- **Native async UDFs (`AsyncUDFBase` and `AsyncBatchableUDFBase`):** Awaited directly on the event loop as `asyncio.Task` objects. Ready batchable calls are grouped and dispatched through `async_execute_batch()`.
- **Legacy async-flagged sync UDFs (`UDFBase` with `execute_async=True`):** Dispatched to the event loop's thread pool through `run_in_executor`.

The `--max-concurrent` option (default `12`, configured in Compose via `OSPREY_ASYNC_MAX_CONCURRENT`) creates a per-execution `asyncio.Semaphore` that caps concurrent async UDF tasks, batch tasks, and legacy thread-pool dispatches within that action evaluation. Setting `--max-concurrent 0` disables async scheduling.

If execution raises or is cancelled, the executor cancels all owned child tasks and drains them with a 10-second cleanup budget (`_OWNED_TASK_CLEANUP_SECONDS`) before propagating the failure.

## Native async UDF timeouts

`AsyncUDFBase.timeout` and `AsyncBatchableUDFBase.timeout` default to `2.0` seconds (`DEFAULT_ASYNC_UDF_TIMEOUT` in [`adaptor/interfaces.py`](https://github.com/skywatch-bsky/osprey-atproto/blob/main/osprey_worker/src/osprey/async_worker/adaptor/interfaces.py)).

At plugin bootstrap, `OSPREY_ASYNC_UDF_DEFAULT_TIMEOUT` overrides that inherited base-class default. The value must be a positive finite number; booleans, zero, negative values, `NaN`, and infinity are rejected. Concrete UDF subclasses may define their own class-level `timeout` attribute (for example, `ClassifierScore` sets `60.0` seconds and cache UDFs set `5.0` seconds), and bootstrap validates those overrides before execution starts.

The executor enforces `asyncio.timeout(type(udf).timeout)` around `async_execute()` **after** semaphore admission, so waiting for a concurrency slot does not consume the UDF's execution deadline. For batched calls, the shared batch deadline is `max(type(udf).timeout for udf in udfs)`.

When a timeout expires, `TimeoutError` is converted into a `NodeErrorInfo` through the standard node-failure handler. Native async UDFs must not suppress `asyncio.CancelledError`; catch it only to clean up resources, then re-raise it.

## Labels read path and Redis cache

`register_udf_helpers` in [`skywatch_plugins/src/register_async_plugins.py`](https://github.com/skywatch-bsky/osprey-atproto/blob/main/skywatch_plugins/src/register_async_plugins.py) constructs `AsyncLocalDbLabelsService`, initializes its async PostgreSQL engine (`SQLAlchemy` asyncio + `asyncpg`), and binds it to the async stdlib `HasLabel` UDF. Trusted read-source resolution rules are documented in [Writing Rules](../rules/index.md).

`LabelCache` caches PostgreSQL label rows in Redis (`OSPREY_LABELS_CACHE_TTL_SECONDS`, default `60`; set `0` to disable) using hash-tagged row and generation keys (`osprey:labels:rows:{<sha256(uri)>}` and `osprey:labels:gen:{<sha256(uri)>}`) so Lua scripts stay in one Redis Cluster slot. Before querying PostgreSQL on a miss, the service fetches a Redis `TIME` deadline and a unique generation token; the fill script writes rows only if the generation still matches and the deadline has not passed. This prevents stale in-flight reads from overwriting newer state without requiring clock synchronization between workers and Redis.

After an Ozone label mutation succeeds, `AsyncLocalDbLabelsService` commits the local upsert or source-scoped delete and atomically replaces the generation token while deleting cached rows. If Redis invalidation fails, the database commit remains intact and own-write visibility becomes TTL-bounded. Read errors fail open to empty labels. See [`skywatch_plugins/src/services/AGENTS.md`](https://github.com/skywatch-bsky/osprey-atproto/blob/main/skywatch_plugins/src/services/AGENTS.md) for the complete cache contract.

## Output sink fan-out and contracts

Every async output sink subclasses `AsyncBaseOutputSink` and implements three methods plus two class attributes:

- `will_do_work(result: ExecutionResult) -> bool` — reports whether `push()` will act on this result.
- `async def push(result: ExecutionResult) -> None` — delivers the result.
- `async def stop() -> None` — flushes pending work and closes resources on shutdown.
- `timeout: float` (default `2.0`) and `max_retries: int` (default `0`).

`AsyncMultiOutputSink` in [`sinks/sink/output_sink.py`](https://github.com/skywatch-bsky/osprey-atproto/blob/main/osprey_worker/src/osprey/async_worker/sinks/sink/output_sink.py) filters registered sinks with `will_do_work(result)` and runs matching pushes concurrently through `asyncio.gather()`. Each sink push runs inside `asyncio.timeout(sink.timeout)` for up to `sink.max_retries + 1` attempts; non-timeout exceptions wait `0.5 * attempt` seconds before retrying. Exhausted timeouts and errors are logged and metriced per sink without aborting sibling sinks.

`skywatch_plugins/src/register_async_plugins.py` registers the following sinks (the ClickHouse and Ozone sinks set `timeout = 30.0`; the Kafka bridge sets `timeout = 10.0`):

1. **`AsyncClickhouseExecutionResultsSink` (always registered):** Buffers and writes execution results to ClickHouse. On flush failure it re-queues the batch and records metrics without raising, preventing `AsyncMultiOutputSink` from retrying and duplicating rows. On `stop()`, it flushes the buffered snapshot and waits for in-flight HTTP inserts without cancelling them.
2. **`KafkaOutputToThreadSink` (conditional):** A `ToThreadOutputSink` wrapper around the stdlib `KafkaOutputSink` (running blocking producer calls via `asyncio.to_thread`), registered only when `OSPREY_KAFKA_OUTPUT_SINK` is truthy (`False` by default in code; set `True` in [`docker-compose.yaml.example`](https://github.com/skywatch-bsky/osprey-atproto/blob/main/docker-compose.yaml.example)). Publishes execution results to `OSPREY_KAFKA_OUTPUT_TOPIC` using `OSPREY_KAFKA_BOOTSTRAP_SERVERS` and `OSPREY_KAFKA_OUTPUT_CLIENT_ID`.
3. **`AsyncOzoneLabelSink` (always registered):** Enforces `apply_if` (`suppressed` and `dependent_rule`), emits labels, tags, and moderation-list additions through Ozone, and performs best-effort local write-through and Redis cache invalidation.

## Redis-backed counting

Sliding-window velocity UDFs (`IncrementWindow`, `GetWindowCount`) and `Cache*` UDFs in [`skywatch_plugins/src/udfs/cache.py`](https://github.com/skywatch-bsky/osprey-atproto/blob/main/skywatch_plugins/src/udfs/cache.py) read and write Redis through the shared `async_cache_client` initialized during `register_async_output_sinks`. When Redis is unavailable, `async_cache_client` degrades to defaults and no-ops rather than failing rule evaluation, so window counters return `0`.

## Further reading

- Authoring async UDFs and output sinks: [Integrations](integrations.md)
- Label service and cache invariants: [`skywatch_plugins/src/services/AGENTS.md`](https://github.com/skywatch-bsky/osprey-atproto/blob/main/skywatch_plugins/src/services/AGENTS.md)
- Output sink invariants: [`skywatch_plugins/src/output_sinks/AGENTS.md`](https://github.com/skywatch-bsky/osprey-atproto/blob/main/skywatch_plugins/src/output_sinks/AGENTS.md)
- Setup and runtime issues: [Troubleshooting](../development/troubleshooting.md)
