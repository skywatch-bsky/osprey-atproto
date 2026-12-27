# Troubleshooting

For installation and first boot of the public default stack, see [Installation](../getting-started/installation.md).

## Setup and development fixes

### "uv: command not found"

**Fix**: Install uv using the installation script:

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
# Then restart your terminal
```

### Pre-commit hooks failing

**Fix**: Run hooks manually to see detailed errors:

```bash
uv run pre-commit run --all-files
```

### Type-check errors on protobuf files

**Fix**: The `ty` and ruff configurations in `pyproject.toml` exclude the generated protobuf files (`*_pb2.py`, `*_pb2.pyi`, `*_pb2_grpc.py`). The `ty` patterns live under `[tool.ty.src]` in the `exclude` list, and the ruff patterns live under `[tool.ruff]` in `extend-exclude`. If the tools report errors in a generated file, compare the file's path against those patterns, and extend a pattern when regenerated output introduces a new file name.

### Import errors during type checking

**Fix**: Install all dependencies:

```bash
uv sync
```

## Runtime symptoms

### The worker exits at startup with "`OSPREY_KAFKA_GROUP_ID is required`"

**Cause**: [`tools/entrypoint.sh`](https://github.com/skywatch-bsky/osprey-atproto/blob/main/tools/entrypoint.sh) refuses to start the worker without a Kafka consumer group ID.
**Fix**: Set `OSPREY_KAFKA_GROUP_ID` in your `.env` (the tracked Compose example uses `osprey-workers`).

### Rules match, but rows are missing from recent ClickHouse queries

**Cause**: Osprey buffers execution results and inserts them in batches. A flush starts when the buffer holds `OSPREY_CLICKHOUSE_BATCH_SIZE` rows or when the oldest buffered row has waited `OSPREY_CLICKHOUSE_FLUSH_INTERVAL_SECONDS` (default `60`), and rows become query-visible only after that insert completes. On a low-volume deployment, the interval delay dominates.
**Fix**: Wait for the flush, or lower `OSPREY_CLICKHOUSE_FLUSH_INTERVAL_SECONDS`. A crash before a flush loses rows still held in memory; [Data Flow](../integration/data-flow.md) describes the trade-offs.

### Labels never reach Ozone, and `labels_emitted{status="error"}` keeps increasing

**Cause**: The Ozone credentials in your `.env` are still the placeholders from `.env.example`. Osprey defers Ozone authentication until the first emission, so each emit attempt fails authentication, logs `Failed to emit label event`, and increments the error counter.
**Fix**: Set real service-account values for `OSPREY_BLUESKY_LABELER_DID`, `OSPREY_BLUESKY_PDS_URL`, `OSPREY_BLUESKY_IDENTIFIER`, and `OSPREY_BLUESKY_PASSWORD`, then restart the stack.

### Every `HasLabel` read returns `False`

**Cause**: Your configuration contains no trusted label read source, so Osprey trusts no labels. The worker logs `No trusted label read source configured` at startup. A read against a DID outside the trusted set logs `Ignoring untrusted labeler DID` and also returns `False`.
**Fix**: Set `LABEL_VALUE_SOURCE_DIDS` to a JSON array of trusted labeler DIDs, or set a valid `OSPREY_BLUESKY_LABELER_DID`. Keep the array aligned with the ingestion DIDs in `labelers.yaml`; [Rule Development](../rules/index.md) documents the trust rules.

### The log shows offset-commit warnings after a Kafka rebalance

**Cause**: The consumer left its group during a rebalance, and Kafka rejected the commit with `CommitFailedError`. Osprey already processed every record of the rejected batch, logs a warning, and returns to polling, so duplicate processing is possible but not guaranteed. Any other commit error fails the worker.
**Fix**: Keep per-batch wall time (`OSPREY_KAFKA_MAX_RECORDS` actions processed serially, plus poll and commit overhead) comfortably below `OSPREY_KAFKA_MAX_POLL_INTERVAL_MS`. A smaller record cap shortens each batch; one slow action can still exceed the interval. [Async Runtime](../integration/async-runtime.md) covers the acknowledgement contract.

### Velocity counters return `0` and cache UDFs return defaults

**Cause**: Redis is unavailable. The shared cache client degrades to defaults and no-ops instead of failing rule evaluation, so sliding-window counters (`IncrementWindow`, `GetWindowCount`) and `Cache*` UDFs return defaults.
**Fix**: Restore the Redis service and confirm the worker can reach it through `OSPREY_REDIS_SERVERS` (the tracked Compose example sets `["redis:6379"]`).

### The worker fails at startup after a timeout configuration change

**Cause**: Osprey validates `OSPREY_ASYNC_UDF_DEFAULT_TIMEOUT` and every UDF class `timeout` attribute before execution starts, and rejects booleans, zero, negative values, `NaN`, and infinity.
**Fix**: Set a finite number greater than zero, in seconds. [Async Runtime](../integration/async-runtime.md) documents the timeout contract.
