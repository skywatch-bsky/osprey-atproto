# Labels Services

Last verified: 2026-12-22

## Purpose
Provide trusted label reads for `HasLabel` without per-evaluation Ozone requests.
Keep local label state consistent with successful Ozone mutations.

## Contracts
- **Exposes**: `LocalDbLabelsService` (legacy sync), `AsyncLocalDbLabelsService`,
  `OzoneClient`, `AsyncOzoneClient`, `OzoneSession`, and `AsyncOzoneSession`.
- The sync service satisfies `LabelsServiceBase`. `read_labels()` returns `EntityLabels`.
  `read_modify_write_labels_atomically()` uses row locks and rolls back local failures.
  Ozone failures are logged without rollback of the local transaction.
- The async service implements `AsyncExternalService` with `(entity, labeler)` keys,
  including `(entity, None)`. Every async `HasLabel` helper must accept these tuple keys.
  `register_udf_helpers` in `register_async_plugins.py` binds the provider.
  A missing binding raises `KeyError`. There is no default provider.
- `labeler=None` unions trusted sources. A trusted DID restricts reads to that source.
  `labeler_is_trusted` rejects untrusted DIDs and warns once per DID per process.
  Async `HasLabel` then returns `False`, including for `status='removed'` and `error_on_empty=True`.
  Legacy sync reads ignore `labeler=` and have no Redis cache.
- `cache_ttl()` returns `None` to retain accessor values for the execution context's lifetime; the service's Redis cache is separate.
  `handle_read_error` remains fail-open.
- `write_through_label` upserts a local row. `delete_label` deletes only `(src, uri, val)`.
  Async mutations invalidate the URI cache after the database commit.
- Both Ozone clients use the pure builders in `ozone_payloads.py`.
  `add_or_remove_tag(..., cid=None)` forwards the CID for record strongRefs.
  DID subjects use repoRefs without a CID.
- Label/tag methods raise on non-retryable failures and exhausted transient retries.
  Exhaustion logs the attempt count. `add_did_to_list` retains log-and-return failures.

## Configuration
- `POSTGRES_HOSTS` configures PostgreSQL under the `osprey_db` key.
- `resolve_labeler_dids` first reads `LABEL_VALUE_SOURCE_DIDS`, a nonempty JSON array of DID strings.
  It deduplicates valid entries in order. Invalid configuration logs an error and uses the next fallback.
  The only fallback is a valid `OSPREY_BLUESKY_LABELER_DID`.
  When neither yields a DID, the worker logs a warning, the trusted set is empty, and every async read returns `False`.
- `OSPREY_LABELER_DIDS` is removed. Services no longer read it. Migrate read lists to `LABEL_VALUE_SOURCE_DIDS`.
- `OSPREY_BLUESKY_LABELER_DID` remains the single emission and write-through source identity.
  `OSPREY_BLUESKY_IDENTIFIER` and `OSPREY_BLUESKY_PASSWORD` configure Ozone authentication.
- Services resolve read trust at construction. Recreate workers after configuration changes.
  Keep `LABEL_VALUE_SOURCE_DIDS` aligned with the ingestion DIDs in root `labelers.yaml`.

## Redis Cache Contract
- `LabelCache` uses `shared.cache.async_cache_client`. Services do not import `udfs.cache`.
- `OSPREY_LABELS_CACHE_TTL_SECONDS` defaults to 60 seconds. Set it to `0` to disable caching.
- Rows use `osprey:labels:rows:{<sha256(uri)>}`. Generation tokens use `osprey:labels:gen:{<sha256(uri)>}`.
  Both keys share the stable URI hash tag so Lua operations stay in one Redis Cluster slot.
  Payloads contain all sources for the URI. Apply trust, labeler, and expiry filters on every read.
  Replicas with different trust sets can share entries. Trust changes need no cache flush.
- Cache misses, including malformed payloads, read PostgreSQL. Empty results can be cached.
  External ingestion does not invalidate Redis. Get a Redis `TIME` deadline before generation acquisition and the SELECT.
  Route deadline and fill scripts through the same URI hash slot. Worker and Redis clocks need not agree.
  The fill script checks Redis `TIME` and the generation atomically, then uses `PXAT` for the absolute deadline.
  Queued EVAL calls cannot install rows after that deadline. Missing deadlines skip fills.
  Atomic fills cap expiry at the existing entry's expiry, so out-of-order snapshots cannot extend staleness.
  This bounds shared-cache staleness, not responses already in flight or accessor values retained by an execution context.
- Acquire a unique generation token before the SELECT. Fill only through an atomic generation comparison.
  Missing tokens skip the fill. Missing or changed generations reject stale fills.
- Post-commit invalidation atomically replaces the token and deletes cached rows.
  Successful invalidation prevents an older in-flight read from restoring stale rows across replicas.
- Redis errors degrade to misses or skipped writes. Failed invalidation logs a warning without failing the database mutation.
  Own-write visibility then becomes TTL-bounded. Wedged Redis can reach the UDF timeout and fail-open path.

## Dependencies and Boundaries
- PostgreSQL owns the `labels` table with primary key `(src, uri, val)` and `cid`, `cts`, `exp` columns.
  The Go `label-consumer` and local services share this table.
- Async database access uses SQLAlchemy asyncio and asyncpg.
  Keep `osprey.worker.lib.storage.postgres` off the async import path because it patches psycogreen.
  `tests/services/test_async_modules_import_closure_is_gevent_free.py` guards this boundary.
- Services use `shared.cache`, not `udfs/`, `input_streams/`, or `output_sinks/`.

## Session and Storage Invariants
- Exclude expired labels on every read without deleting their database rows.
- Use `get_instance()` for Ozone client/session singletons.
  Sync client construction propagates authentication failures instead of retaining a broken session.
- Sync session creation retries indefinitely on 429/transient failures.
  Refresh retries three transient failures, then creates a session.
  Rate-limit waits do not consume the transient retry budget. Sync HTTP calls have a 10-second timeout.
- Async sessions defer authentication until the first `await get_headers()` because construction precedes the event loop.

## Key Files
- `label_sources.py` - Shared trusted-source configuration resolution.
- `label_cache.py` - Row codec, generation-guarded fills, and atomic invalidation.
- `async_local_db_labels_service.py` - Cached async provider and post-commit invalidation.
- `local_db_labels_service.py` - Legacy sync provider and atomic Ozone/local mutations.
- `ozone_client.py`, `async_ozone_client.py` - Ozone API transports.
- `ozone_session.py`, `async_ozone_session.py` - Authentication and retry behavior.

## Gotchas
- `ozone_labels_service.py` and `ozone_direct_db_labels_service.py` are unregistered legacy implementations.
  Their mutation paths need emit-failure handling before reuse.
- `OzoneClient.get_did_labels()` is not part of the active provider read path.

## Manual pages to keep current
Read-source trust resolution and the label cache contract are documented in the manual: `docs/rules/index.md` (read-source trust semantics), `docs/integration/data-flow.md` (label read and write paths), `docs/integration/async-runtime.md` (labels read path), and `docs/integration/integrations.md` (labels service helpers). Changing behavior documented on those pages means updating the page in the same change.
