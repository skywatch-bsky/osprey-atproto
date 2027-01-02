# UDFs (SkyWatch Plugin)

Last verified: 2026-12-20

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
  `resolve_host_ips`, and the `verify` publication checks are native async
  (aiohttp / aiodns / asyncpg). `classifier_score` dispatches by backend:
  `local` backends run torch inference on a per-classifier single-worker
  `ThreadPoolExecutor` bridge with bounded admission (`max_in_flight`,
  default two, worker-owned slots — overload fails open with
  `skipped_overloaded` instead of turning into runtime node errors);
  `http`/`systemone`/`llm` backends are native async over the shared aiohttp
  session with a per-classifier circuit breaker. `lang_detect` uses a
  measured single-worker thread bridge (`_LANG_EXECUTOR`) with LAZY model
  loading — never eager-preload on the bridge — a wider admission bound (max eight
  in-flight; detection is sub-ms-typical), a deterministic-result LRU memo
  of raw `(code, confidence)` (no TTL — pure function), and a
  no-linguistic-content guard that rejects URL/mention/emoji-only text
  before any model work.
- **`classifier_score` is fail-open end to end.** Every unknown
  `classifier_id`, empty text, failed `when_all` gate, unknown
  `score_kind`, misconfiguration, unstaged model, overload, timeout,
  breaker trip, or inference error returns `None`; only caller
  cancellation propagates (`CancelledError`). Guard order: unknown id →
  empty text → `when_all` → unknown kind. Metric publication is owned by
  the UDF exactly once per completed invocation (backends never publish),
  and log lines carry exception types only — never post text, endpoints,
  or credential values.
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
  custom rulesets, via registered names;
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
- The six purpose-built scorer UDFs (`SkywatchHateScore`,
  `SkywatchSpamTitleScore`, `SkywatchPiiScore`, `AnalyzeSentiment`,
  `AnalyzeToxicity`, `ShieldEvaluate`) were consolidated into one generic
  `ClassifierScore` UDF plus a ruleset-level backend registry
  (`config/classifiers.yaml`), with no deprecated aliases — a breaking
  change for rulesets that referenced them. The per-UDF metric families
  became label-parameterized `osprey_classifier_*` families keyed by a
  `classifier` label (`lang_detect_*` stayed untouched).
- Language detection stays a bespoke UDF (`lang_detect.py`) rather than a
  `ClassifierScore` backend: detection is a fixed capability shipped in the
  wheel, not user-configured inference.

## Invariants
- Every UDF in `register_udfs()` is importable at module top level —
  including heavy ML deps: torch/transformers/lingua imports live inside
  model-factory bodies, never at module top level.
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
- `host.py` - strict bare-DNS-hostname validation (`canonical_host`) and whole-label
  host-list matching (`match_host_list`); the pure core behind `ListContainsHost`
  and `ExtractDomains`' whole-URL mode. Matching is complete-label only, so a
  listed host matches its subdomains but never text lookalikes; invalid entries
  are skipped individually and never disable siblings. Rule-visible contract:
  `docs/rules/index.md` (Host matching with `ListContainsHost`).
- `resolve_urls.py` - HTTP-resolving UDF; positional-output contract (input
  order preserved)
- `resolve_host_ips.py` - DNS-resolving UDF via aiodns; the reference for
  layered caching (exclusions → memo → Redis → network) and fail-open error
  handling; dnspython→pycares error-code mapping table in `_classify_ares_error`
- `classifier_score.py` - the generic scorer UDF (`ClassifierScore`): rules
  declare `classifier_id` + `text` (plus optional `score_kind`, `when_all`);
  the ruleset's `config/classifiers.yaml` maps the id to a backend spec, so
  you can register classifiers or model endpoints without code changes.
  Class-level `timeout = 60.0` is the max budget across backends; every
  backend-internal budget stays strictly below it (asserted in
  `tests/udfs/test_async_udf_timeout_budgets.py`).
- `classifiers/` - the backend framework behind `ClassifierScore`:
  `config.py` (pure YAML-schema → validated spec; a structural failure
  makes the entry inert with a one-time ERROR log, tuning values degrade
  field-by-field), `registry.py` (lazy per-process registry over
  `OSPREY_RULES_PATH` + `config/classifiers.yaml`, mirroring `list.py`),
  `breaker.py` (per-classifier circuit-breaker instances, no singleton),
  `shared_fetch.py` (30 s TTL / 256-entry memo + per-key single-flight —
  `http`/`systemone` key `(classifier_id, sha256(text))` and share one
  request across sibling kinds, `llm` asks each kind as its own request),
  and `backends/`: `local` (both torch families — lazy single-flight load
  with 60 s retry suppression, per-classifier executor bridge, SHA-256
  digest verification failing open on mismatch, and an artifact-presence
  guard that keeps a configured-but-unstaged model at `skipped_unconfigured`
  before any admission, loader, or torch import), `http`, `systemone`
  (one request answers all kinds, ≤26 questions), and `llm` (P(yes) from
  OpenAI-compatible logprobs; exact mode needs the server's `/tokenize` +
  `logprob_token_ids` — vLLM — otherwise `scoring: topk`). The shipped
  exemplar of every backend lives in `example_rules/config/classifiers.yaml`,
  inert by default (executable contract:
  `tests/udfs/classifiers/test_default_config_inert.py`).
- `lang_detect.py` - in-process language-detection UDF
  (`SkywatchDetectLanguage`) — deliberately kept bespoke, NOT a
  `ClassifierScore` backend (detection is a fixed capability shipped in the
  wheel, not user-configured inference): lingua ISO 639-1/639-3 code
  for post text,
  embed-card text, or profile text, with a confidence threshold
  (`OSPREY_LANG_MIN_CONFIDENCE`) and a deterministic fail-open `None`
  contract. Same lazy single-flight loader and
  imports-inside-the-factory invariant as the `ClassifierScore` local
  backends (`classifiers/backends/local.py`), extended to
  lingua — models ship inside the wheel (provenance is the `uv.lock` pin;
  no `models/` staging, no `OSPREY_*_MODEL_DIR`), so the UDF is enabled by
  default with the `OSPREY_LANG_DETECT_ENABLED` kill switch. Measured
  single-worker thread bridge with LAZY model loading, wider bounded admission
  (max eight in-flight, worker-owned slots), a no-linguistic-content guard
  (URL/mention/emoji-only text → deterministic `None`, no model call), and
  a bounded LRU memo of raw `(code, confidence)` so differently-configured
  instances re-apply their own threshold without re-running detection.
  Rules-integration guide:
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

## Manual pages to keep current
Rule-visible UDF behavior is documented in the manual: `docs/rules/index.md` (UDF calls, list-backed matching), `docs/integration/integrations.md` (writing UDFs, effect UDFs, classifiers and language detection, hash and list lookups), `docs/rules/configuration.md` (classifiers section), and `docs/rules/examples.md` (ClassifierScore and language-detection examples). Changing a UDF's rule-visible contract means updating the owning page in the same change.
