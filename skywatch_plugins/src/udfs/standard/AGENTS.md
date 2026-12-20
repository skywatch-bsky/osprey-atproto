# Standard.site Verification UDFs

Last verified: 2026-12-19

## Purpose

Establishes whether a `site.standard.publication` record is properly verified per the [standard.site verification spec](https://standard.site/docs/verification/), so the `standard_site` rule families can gate labels on verification status (policy: "only care about moderating verified sites").

Document records (`site.standard.document`) gate on their **publication's** verification: `VerifyDocumentPublication` resolves the document's `site` (the publication's at:// URI) through a Redis mapping to the publication endpoint and recomputes the status there (fetch-on-miss). The HTML link-tag document check remains **not implemented** — rationale: it requires HTML head parsing with real false-negative classes (JS-injected tags read as `'missing'`, and `missing` gates labels off), so it should ship with shadow-mode data on real-world verification rates first.

## Contracts

- **Exposes**: `VerifyStandardPublication` (UDF), `VerifyDocumentPublication` (UDF), `VerifyStandardPublicationArguments`, `VerifyDocumentPublicationArguments`
- **Guarantees**:
  - Both UDFs return one of exactly six statuses; only `'verified'` means verified. Every other status must gate moderation off.
  - `VerifyStandardPublication(at_uri, url)` fetches `https://{origin}/.well-known/site.standard.publication{path}` (https-forced, trailing slashes trimmed) and compares the trimmed body to `at_uri` exactly. Every well-formed evaluation also writes the non-trust mapping `stdverify:pub:{at_uri}` → endpoint URL (30d TTL), even on fetch errors.
  - `VerifyDocumentPublication(site)` resolves the publication at-uri via the mapping, then reuses the publication endpoint check against `site`; a never-seen publication (or Redis down) reads `'unknown-publication'`.
  - Response content-type is never checked (the real standard.site endpoint serves `application/octet-stream`).
- **Expects**: `async_cache_client` (Redis, shared with `IncrementWindow`). The UDFs are `AsyncUDFBase` implementations, so fetches run off the rule hot loop.

## Status taxonomy

| Status | Meaning |
|--------|---------|
| `'verified'` | Endpoint body equals the record's AT-URI exactly |
| `'mismatch'` | Endpoint present but names a different AT-URI (also: 200 with empty body) |
| `'missing'` | HTTP 404 / no well-known endpoint content |
| `'fetch-error'` | Network/timeout/HTTP error, SSRF guard refusal, deadline exceeded |
| `'invalid-url'` | Empty or malformed inputs (empty `url`/`site`, non-at:// or malformed `at_uri`) |
| `'unknown-publication'` | `VerifyDocumentPublication` only: no endpoint mapping for the publication's at-uri (never-seen publication, or Redis down) |

## Cache keys

Redis via the shared `async_cache_client`. The value key holds the **raw fetched body** (24h TTL); the error-marker key holds the outcome kind (1h TTL); the mapping key holds the publication's endpoint URL (30d TTL — a URL pointer, not a trust decision):

| Key | Value | TTL |
|-----|-------|-----|
| `stdverify:wk:{endpoint_url}` | well-known body (trimmed) | 24h |
| `stdverify:wkerr:{endpoint_url}` | `'missing'` or `'error'` | 1h |
| `stdverify:pub:{publication_at_uri}` | publication's `.well-known` endpoint URL | 30d |

## Invariants

- Only `'verified'` means verified; every other status must gate moderation off (ruleset side: `PublicationIsVerified`).
- Cache stores raw fetched values, never final status — the comparison always recomputes against the current record's AT-URI, so an rkey migration inside the TTL window is a clean `'mismatch'`.
- `''` cache value means miss: empty fetched values (e.g. 200 with empty body) are never written to the value key, and HTTP failures write only to the error-marker key.
- A cached 404 marker replays as `'missing'`; a cached error marker replays as `'fetch-error'` — statuses are stable across the negative-cache window.
- Redis down ⇒ `get_str` no-ops to `''` ⇒ reads miss and values refetch; never a false `'verified'` or false `'missing'`.
- Document path: `VerifyDocumentPublication` resolves the document's `site` argument (fed by `DocumentSiteOptional`) through the mapping key and reuses the same body cache (fetch-on-miss), so document traffic keeps each active publication's body warm (~1 fetch/site/day) and the status taxonomy is identical at both entry points.

## Key Decisions

- **The `stdverify:pub:` mapping is a URL pointer, never a status**: derived verification state is deliberately not cached — the raw body remains the single trust source and the comparison always recomputes, so an rkey migration inside any TTL window stays a clean `'mismatch'`. The 30d TTL is safe because the pointer carries no trust; a stale pointer can only name the endpoint the publication record itself last claimed, and any publication URL change is a publication event that rewrites it.
- **Fail-open moderation on fetch errors (accepted design)**: a site that times out moderation fetches while serving users gets `'fetch-error'` ⇒ labels skipped until a fetch succeeds (negative cache retries hourly). Gameable by adversarial sites; visibility comes from the status feature landing in ClickHouse.
- **SSRF guard + DNS connection pinning on every hop**: record-controlled URLs are attacker input. `_guarded_fetch` (the only outbound HTTP in this module) refuses non-http(s) schemes, userinfo-bearing URLs, and hosts whose resolved addresses are not all globally routable (`ipaddress`, plus explicit CGNAT 100.64.0.0/10). Redirects are followed **manually** (never `allow_redirects=True`), each hop guard-checked, max 3 hops — and an https fetch never follows a **downgrade** to plaintext http (an on-path forger on an insecure hop could otherwise manufacture `'verified'`). Bodies over the 64 KB cap are `'fetch-error'`, never silently truncated (a truncated prefix that happens to match the AT-URI must not read as verified). Bodies are read **raw** (`auto_decompress=False`, `Accept-Encoding: identity`) so an attacker-chosen Content-Encoding cannot be decompressed into memory before the cap applies; mid-body transport failures stay inside the status taxonomy as `'fetch-error'`. Whole-fetch wall-clock deadline 20s. The deadline is enforced as a true cancellable timeout via `asyncio.timeout` (the async worker runtime) — the 5s per-request timeout only bounds socket inactivity, so a slow-drip endpoint could otherwise hold the fetch open. Fetches run in per-fetch `aiohttp.ClientSession`s with `trust_env=False` so environment proxies cannot redirect the connection (a proxy would resolve the hostname itself, bypassing the pin). Because aiohttp re-resolves the hostname at connect time, the per-fetch `TCPConnector` gets a `_PinnedResolver` that answers only the just-validated hostname — keyed by the **IDNA-canonical** form (`idna`, uts46) shared by the preflight validation and the pin — with exactly the validated addresses (ports rewritten, honoring the caller's family filter) and refuses every other name. This closes the DNS-rebinding TOCTOU including its IDN variant. No process-wide resolution patching: all other hostnames resolve normally.
- **Timeout 5s** (vs `resolve_urls.py`'s 3s): verification hits arbitrary publication sites, not known shortener domains.

## Gotchas

- DNS rebinding is closed by connect-time pinning (see Key Decisions); the residual gap is only that the pin reflects the addresses validated at preflight, so a legitimate mid-fetch DNS change is not picked up until the next fetch.
- `parse_at_uri` is strict: exactly `at://did/collection/rkey`, no query/fragment, no empty segments or trailing slash; handle-based AT-URIs are rejected as `'invalid-url'`.
- SML models pass `Optional[str]` JsonData features (`PublicationUrlOptional`, `DocumentSiteOptional`) to the UDFs so a record omitting `url`/`site` evaluates verification (to `'invalid-url'`) instead of skipping the expression tree — the str-typed `required=False` JsonData gotcha.
- Tests (`skywatch_plugins/tests/udfs/test_standard_verify.py`) patch `async_cache_client` in this module's namespace (`udfs.standard.verify.async_cache_client`) and patch `_resolve_host` at the module seam for guard checks. Transport-level tests run against `aiohttp.test_utils.TestServer` with the loopback SSRF refusal relaxed.

## Key Files

- `verify.py` — pure URL/parsing/status helpers, SSRF guard + DNS pinning, guarded fetch shell, the publication + document UDFs
