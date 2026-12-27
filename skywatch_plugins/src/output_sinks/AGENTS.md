# Output Sinks

Last verified: 2026-12-24

## Purpose
Apply side effects from rule execution results. Sinks receive `ExecutionResult` objects and act on their effects (labels, list memberships) and execution metadata.

## Contracts
- **Exposes**: `OzoneLabelSink`, `AsyncOzoneLabelSink` (async runtime),
  `ClickhouseExecutionResultsSink`, `AsyncClickhouseExecutionResultsSink` (async runtime)
- **Guarantees**: Sinks implement `BaseOutputSink` (sync) or `AsyncBaseOutputSink`
  (async, async `push`/`stop`). `will_do_work()` returns whether `push()` will act.
  `push()` is idempotent for label additions and negations (local upsert/delete semantics). Async sink
  budgets: both async sinks set `timeout = 30.0` (the async runtime default is
  2 s and would silently tighten the sync-legacy 5-30 s budgets).
- **Async ClickHouse divergence (documented in #45)**: a flush failure re-queues
  the batch and reports metrics but does NOT raise — under `AsyncMultiOutputSink`
  a raise would retry-push the same result after rows were already re-queued,
  duplicating them. The async sink's `stop()` flushes the batch it snapshots
  (the sync sink's `stop()` calls `_flush_batch()` without its argument —
  pre-existing bug, fixed only in the async implementation). The sync sink
  files remain in this directory but the async runtime does not register them.
  Their removal is tracked in #46. Schema fetch is lazy (first push) since `__init__` cannot
  await; batch and schema evolution run under `asyncio.Lock`s.
- **Async ClickHouse client (issue #73)**: `clickhouse-connect[async,lz4]==1.13.0` —
  the native aiohttp-backed client via `get_async_client` (the executor-backed
  0.14.1 async client no longer exists upstream). The never-cancel shutdown
  policy is unchanged, but its rationale is now native: cancelling an
  in-flight insert aborts a real HTTP request mid-flight (ambiguous
  delivery), so deferred insert tasks are never cancelled and keep row
  ownership until they actually complete; `stop()` leaves the client open
  while any task remains because closing it would abort pending requests.
  The `[lz4]` extra preserves compression on Python 3.14, where lz4 became
  opt-in (clickhouse-connect 1.12.0+).
- **Async ClickHouse interval flush (OSP-21)**: besides the batch-size flush,
  a deadline-based ticker task (lazily started on the first push, since
  `__init__` cannot await and there is no start hook) flushes the buffer when
  its oldest row has been buffered for
  `OSPREY_CLICKHOUSE_FLUSH_INTERVAL_SECONDS` (default 60). The deadline is
  anchored to the row's monotonic append time — never to a previous flush's
  completion — and each due flush runs as its own concurrent task, so a slow
  or deferred in-flight flush cannot postpone the next deadline. A re-queued
  failed batch re-anchors at its re-append only when the buffer was empty;
  rows already buffered keep their earlier deadline, and the re-queued rows
  flush no later than it. Rows buffered in memory are lost if the process
  crashes (Kafka commits may already have advanced); the interval bounds
  that crash window and when the flush starts, not query visibility — rows
  become query-visible only once that insert completes. `stop()` terminates
  the ticker cooperatively (stop flag plus wake event, no cancellation)
  before running the existing never-cancel drain, and awaits the flush
  tasks the ticker handed off.
- **Expects**: Sinks are registered via `register_async_output_sinks` in
  `register_async_plugins.py` — the sole registration surface. The legacy
  `register_output_sinks` entry in the deleted `register_plugins.py` no longer
  exists. Config provides credentials for Ozone API and
  database connections. The async Ozone sink uses the async labels service for local additions and deletions.
  Keep `osprey.worker.lib.storage.postgres` off this path because it patches psycogreen.

## OzoneLabelSink
- Gates effect application via `apply_if`: skips effects with `suppressed=True`, skips effects where `dependent_rule` is set and `dependent_rule.value` is `False`
- Both sinks forward `AtprotoLabelEffect.neg` to the Ozone client.
  After success, additions upsert locally. Negations delete only `(src, uri, val)` for the emitting labeler.
  Other labelers' rows remain intact, even when they have the same URI and label value.
- Async additions use `AsyncLocalDbLabelsService.write_through_label`. Async negations use `delete_label`.
  Both methods invalidate the URI cache after commit. Failed invalidation leaves TTL-bounded visibility without failing the database mutation.
  Legacy sync mutations do not use Redis.
- Applies `AtprotoListEffect` via Ozone API (add DID to moderation list)
- Sync and async sinks apply `AtprotoTagEffect` with `cid=effect.cid` forwarded to the Ozone client, producing valid record-subject strongRefs when the record CID is supplied; DID subjects are unchanged.
- Both sinks catch label/tag emit failures and log entity/label or entity/tag context. `labels_emitted` / `tags_emitted` increment with `status="error"` on real Ozone failures, rather than the false `status="ok"` previously caused by swallowed client errors.
- Write-through is best-effort: failures are logged as warnings (the label-consumer will eventually deliver the label via firehose)

## Dependencies
- **Uses**: `udfs/atproto/label.py` (AtprotoLabelEffect), `udfs/atproto/list.py` (AtprotoListEffect), `services/ozone_client.py` (OzoneClient), PostgreSQL (`labels` table via `LabelsModel`), `prom_metrics`
- **Used by**: Osprey worker async sink pipeline via `register_async_output_sinks` in `register_async_plugins.py`
- **Boundary**: Sinks must not import from rule files or modify effect objects

## Key Decisions
- **apply_if gating in the sink**: The UDF synthesizes intent (`dependent_rule`, `suppressed`); the sink enforces it. Fail-closed: if a rule errors, the effect is suppressed.
- **Write-through after Ozone**: Local mutations avoid the label-consumer round-trip.
  Async cache invalidation preserves immediate own-write visibility when Redis succeeds.
- **Best-effort write-through**: Failure does not fail the label application -- eventual consistency via firehose is the fallback

## Invariants
- `OzoneLabelSink` checks `suppressed` before `dependent_rule` (suppressed is a hard block)
- Write-through only fires after successful Ozone API call
- `_labeler_did` must be set for write-through to activate (empty string disables it)
- Prometheus metric `labels_emitted` is always incremented regardless of write-through outcome
- `ClickhouseExecutionResultsSink` re-queues batches on insert failure (no silent data loss)
- A flush of the oldest buffered row starts within one interval
  (`OSPREY_CLICKHOUSE_FLUSH_INTERVAL_SECONDS`, default 60) of that row's
  append; a re-queued failed batch re-anchors at its re-append only when the
  buffer was empty, so across repeated failure cycles (a sustained ClickHouse
  outage) buffered rows can age past a single interval before their next
  flush starts. Size flush, re-queue-without-raise, and the never-cancel
  shutdown drain are unchanged

## Key Files
- `ozone_label_sink.py` - Sync label/list/tag effect sink with apply_if gating, label write-through, and emit metrics. Still present but not registered by the async runtime (removal tracked in #46)
- `async_ozone_label_sink.py` - Async label/list/tag effect sink with the same CID forwarding and emit error reporting
- `clickhouse_execution_results_sink.py` - Sync ClickHouse analytics sink with auto-schema. Still present but not registered by the async runtime (removal tracked in #46)
- `async_clickhouse_execution_results_sink.py` - Async ClickHouse analytics sink: lazy schema fetch, batch re-queue on flush failure, never-cancel shutdown policy, deadline-based interval flush bounding buffered-row age

## Manual pages to keep current
Sink behavior is documented in the manual: `docs/integration/async-runtime.md` (output sink fan-out and contracts), `docs/integration/data-flow.md` (execution results, ClickHouse flush interval, Kafka output sink, Ozone write-through), and `docs/integration/integrations.md` (async output sinks). Changing flush, re-queue, timeout, or write-through behavior means updating the owning page in the same change.
