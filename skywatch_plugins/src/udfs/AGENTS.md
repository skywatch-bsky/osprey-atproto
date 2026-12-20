# UDFs (SkyWatch Plugin)

Last verified: 2026-12-19

## Purpose
This package extends the Osprey SML rules language with SkyWatch-specific
functions. UDFs run once per relevant event on the Kafka firehose hot path, so
every implementation choice here trades against per-event latency and external
I/O volume: rule authors compose these functions freely, and a busy PDS or
post can evaluate a UDF thousands of times per minute.

## Contracts
- **Exposes**: UDF classes registered in `register_async_plugins.register_udfs()`
  (the sole registration surface — the legacy `register_plugins.py` sync
  adaptor was deleted). Each UDF pairs
  an `ArgumentsBase` subclass (type hints + attribute docstrings — these drive
  the generated SML stubs and static validation) with a
  `AsyncUDFBase[..., RValue]` implementation (async-native as of #45).
- **Guarantees**: every I/O UDF implements `async def async_execute` and sets a
  class-level `timeout` >= its documented internal budget (the async executor
  wraps each execution in `asyncio.timeout(type(udf).timeout)`; default 2.0 s
  would silently undercut per-UDF deadlines — see
  `tests/udfs/test_async_udf_timeout_budgets.py`). Redis is accessed only
  through the shared `async_cache_client` singleton on the async path (full
  API mirrors the sync client) so sentinel/cluster support and silent
  degradation stay uniform; the sync `cache_client` remains only for the
  transitional legacy worker.
- **Executor strategies per UDF**: `cache`, `resolve_urls`,
  `resolve_host_ips`, `sentiment`, `toxicity`, `verify` are native async
  (aiohttp / aiodns / asyncpg); `shield` is native async with the same
  fail-open + breaker contracts; `spam_title` offloads CPU-bound torch
  inference to a dedicated single-worker `ThreadPoolExecutor` bridge
  (`_SPAM_EXECUTOR`) so the event loop never blocks; `hate_score` uses the
  same single-worker bridge shape (`_HATE_EXECUTOR`) plus bounded admission
  (max two in-flight, worker-owned slots) because the post path can
  saturate — overload fails open (`skipped_overloaded`) instead of turning
  into runtime node errors; `lang_detect` uses a measured single-worker
  thread bridge (`_LANG_EXECUTOR`) with LAZY model loading — never
  eager-preload on the bridge, per the recorded heartbeat numbers in
  `models/README.md` — a wider admission bound (max eight in-flight;
  detection is sub-ms-typical), a deterministic-result LRU memo of raw
  `(code, confidence)` (no TTL — pure function), and a
  no-linguistic-content guard that rejects URL/mention/emoji-only text
  before any model work.
- **Per-UDF behavior varies — check before relying on it.** Fail-open error
  handling, deterministic sorted/deduplicated output, and negative caching are
  the patterns established by `resolve_host_ips.py`, not package-wide
  guarantees: `DidFromUri` treats absent (`None`) and empty-string URIs as
  absent (returns `None`) and deliberately re-raises invalid-URI parse errors
  for other malformed values,
  and `resolve_urls.py` preserves input order and duplicates (output position
  must correspond to input) while caching only changed successful
  resolutions.
- **Expects**: `async_cache_client.initialize(config)` has run for the async
  path (it happens in `register_async_plugins.register_async_output_sinks`),
  and argument values are fully resolved by the executor before
  `async_execute` is called.

## Dependencies
- **Uses**: `shared.cache` owns cache clients, singletons, and TTL constants.
  `udfs.cache` re-exports these names for existing imports and keeps the `Cache*` UDF classes.
  UDFs also use the osprey engine's `udf.arguments` / `udf.base`.
- **Used by**: SML rules in the public default `example_rules/` and
  operator-provided rulesets (production rules live in the separate private
  `skywatch-bsky/osprey-ruleset` repository), via registered names;
  `register_async_plugins.py` wires registration.
- **Boundary**: Consume Redis exclusively through the shared cache clients —
  `async_cache_client` on the async path and `cache_client` on the
  transitional legacy sync path. A second Redis client would bypass their
  sentinel/cluster support and silent-degradation posture. Do not import
  from `services/` or `output_sinks/`.

## Key Decisions
- When Redis is down, `async_cache_client` (async path) and `cache_client`
  (transitional legacy sync path) return defaults/no-ops; network-resolving
  UDFs are designed so that this turns their cache layers into documented
  degradation paths instead of outages.
- `get_str`'s miss default is `''`, so negative-cache sentinels must be
  non-empty (see the `'-'` sentinel in `resolve_host_ips.py`); an empty marker
  is indistinguishable from a miss.
- `resolve_host_ips.py` is the reference for per-event network lookups: cache
  positive resolutions for days, negatively cache failures under the same key
  for a shorter TTL (a dead host would otherwise generate DNS traffic on every
  event), and prefer this pattern for new lookups.
- Its in-process memo in front of Redis is a lock-guarded `OrderedDict` with
  prefix-walk eviction: insertion order is expiry order (monotonic clock), so
  eviction is O(evicted) and refreshes must pop-then-reinsert to preserve the
  ordering invariant.
- Input normalization runs before any I/O, and scheme detection is anchored at
  the start of the input: host-like inputs tolerate schemes, paths,
  query/fragment suffixes, userinfo, ports, and bracketed IPv6, and hostile
  values normalize to empty rather than raising.

## Invariants
- Every UDF in `register_udfs()` is importable at module top level.
- In the network-resolving UDFs, no exception escapes `async_execute` — not from
  urlparse, dnspython, requests, or Redis. This is a design goal per UDF, not
  something inherited by writing a new one.
- In the resolvers, cache keys are built from the normalized input, so input
  variants share entries; excluded and short-circuit paths perform zero I/O.
- Tests mock I/O at module seams (`resolver`, `async_cache_client`, injectable
  `_now`) and never touch live network, Redis, or Postgres.

## Key Files
Key Files covers the modules with non-obvious contracts. The full registered
set is the return list of `register_udfs` in `register_async_plugins.py`.
- `cache.py` - `Cache*` UDF classes and compatibility re-exports from `shared.cache`.
- `../shared/cache.py` - `CacheClient`, `AsyncCacheClient`, their singletons, and TTL constants.
  Infrastructure callers import here to keep service imports independent of UDFs.
- `resolve_urls.py` - HTTP-resolving UDF; positional-output contract (input
  order preserved)
- `resolve_host_ips.py` - DNS-resolving UDF via aiodns; the reference for
  layered caching (exclusions → memo → Redis → network) and fail-open error
  handling; dnspython→pycares error-code mapping table in `_classify_ares_error`
- `shield.py` - heavyweight external-inference UDF (circuit breaker,
  observability); aiohttp transport with outcome remapping
  (`_contains_connect_timeout`)
- `spam_title.py` - in-process ML UDF: local CPU distilled classifier for
  standard_site titles run on the single-worker executor bridge
  (`_SPAM_EXECUTOR`). The registration invariant (every UDF importable at
  module top level) extends to heavy ML deps: torch/transformers imports live
  INSIDE the model factory body (`_build_model`), never at module top level.
  Lazy single-flight model load with 60 s retry suppression; no circuit
  breaker (nothing remote to protect). Tests build tiny checkpoints in
  `tmp_path` (see `test_tiny_checkpoint_scores_via_bridge`) — no `models/`
  dependency; the two remaining `local_model`-marked tests are additive and
  skip when `models/` isn't staged.
- `hate_score.py` - in-process ML UDF: DynaBench-R4 P(hate) for post text on
  its own single-worker bridge (`_HATE_EXECUTOR`) with the same lazy
  single-flight loader contract and the torch-imports-inside-the-factory
  invariant. Adds bounded admission for the high-volume post path: at most
  two in-flight calls (one running + one queued), slots owned by the worker
  wrapper (released when the thread callable actually finishes, surviving
  caller timeout/cancellation), `asyncio.shield` so an expired internal
  deadline (30 s, backstopped by the 60 s class timeout) never cancels
  admitted work, and caller-owned outcome publication (the wrapper returns
  a structured result; a timed-out caller drops it — no double-counting).
  Tests mirror `test_spam_title.py` plus admission/lifecycle suites; the
  real-checkpoint smoke fixtures skip when `models/` isn't staged.
- `lang_detect.py` - in-process language-detection UDF
  (`SkywatchDetectLanguage`): lingua ISO 639-1/639-3 code for post text,
  embed-card text, or profile text, with a confidence threshold
  (`OSPREY_LANG_MIN_CONFIDENCE`) and a deterministic fail-open `None`
  contract. Same lazy single-flight loader and
  imports-inside-the-factory invariant as the torch scorers, extended to
  lingua — models ship inside the wheel (provenance is the `uv.lock` pin;
  no `models/` staging, no `OSPREY_*_MODEL_DIR`), so the UDF is enabled by
  default with the `OSPREY_LANG_DETECT_ENABLED` kill switch. Measured
  single-worker thread bridge with LAZY model loading (the recorded
  heartbeat numbers are in `models/README.md`), wider bounded admission
  (max eight in-flight, worker-owned slots), a no-linguistic-content guard
  (URL/mention/emoji-only text → deterministic `None`, no model call), and
  a bounded LRU memo of raw `(code, confidence)` so differently-configured
  instances re-apply their own threshold without re-running detection.
  Rules-integration guide with engine-validated SML snippets:
  `skywatch_plugins/docs/language-detection.md`.

## Gotchas
- Patch time through the module's `_now = monotonic` indirection; patching
  `time.monotonic` itself mutates shared stdlib state under ddtrace.
- Argument docstrings are extracted from the AST: they must be plain string
  literals placed directly under the annotated attribute, or the generated
  stub loses the parameter docs.
- Mutable list defaults on Arguments classes are safe to declare (the
  argument machinery deep-copies defaults) but never mutate them.
- Run plugin tests with `uv run pytest skywatch_plugins/tests -q`. A bare
  `uv run pytest` at the repository root runs the three configured workspace
  test paths. The configured paths exclude the standalone sidecars.
