# Human Test Plan: OzoneSession Rate Limit Resilience

> Paths in this plan reflect the repository tree at its date. `example_plugins/` has since been renamed to `skywatch_plugins/`.

## Prerequisites
- Working development environment with `uv` installed
- All tests passing: `cd /path/to/worktree && uv run pytest example_plugins/tests/services/test_ozone_session.py example_plugins/tests/services/test_ozone_client.py osprey_worker/src/osprey/engine/udf/tests/test_arguments.py -v`
- Access to the full Docker Compose stack (`docker compose up`)

## Phase 1: Code Review Verification

| Step | Action | Expected |
|------|--------|----------|
| 1.1 | Open `example_plugins/src/services/ozone_session.py` and inspect `_create_session()`. | The `while True:` loop handles 429 (sleep on `RateLimit-Reset`), 500+ (backoff retry), `ConnectionError`/`Timeout` (backoff retry), and 4xx (raise immediately). `requests.post` is called with `timeout=_SESSION_TIMEOUT` (10). |
| 1.2 | Inspect `_refresh_session()`. | Loop bounded by `transient_failures < _MAX_REFRESH_RETRIES` (3). 429 waits don't increment `transient_failures`. 401/403 falls back to `_create_session()`. After 3 transient failures, falls back to `_create_session()`. |
| 1.3 | Inspect `_parse_rate_limit_reset()`. | Returns `_RATE_LIMIT_DEFAULT_WAIT` (60.0) when header is missing or malformed. Floors at `_RATE_LIMIT_MIN_WAIT` (1.0) when computed wait is negative. |
| 1.4 | Open `example_plugins/src/services/ozone_client.py` and inspect `get_instance()`. | Double-checked locking pattern. If `cls(config)` raises (because `OzoneSession.get_instance()` raises), the assignment `cls._instance = cls(config)` never completes, so `_instance` stays `None`. |
| 1.5 | Inspect `add_did_to_list()`. | Guard `if self._session is None:` logs error and returns -- no `assert` statement that could raise `AssertionError`. |
| 1.6 | Open `osprey_worker/src/osprey/engine/udf/arguments.py` line 267. | `@lru_cache(maxsize=128)` decorator on `items()` classmethod. |

## Phase 2: Integration Smoke Test (Docker Compose)

| Step | Action | Expected |
|------|--------|----------|
| 2.1 | Start the stack: `docker compose up -d`. Wait for services to be healthy. | All containers start. Osprey worker logs show "Bluesky session created for DID: did:plc:..." -- confirming `_create_session()` succeeded against the real PDS. |
| 2.2 | Verify the worker processes events by sending test data: `docker compose --profile test_data up kafka-test-data-producer -d`. | Worker logs show rule evaluations. No session-related errors in logs. |
| 2.3 | Check that `get_headers()` triggers a refresh after 30 minutes of uptime (or shorten `_refresh_interval` temporarily for testing). | Logs show either a successful refresh or a fallback to `_create_session()` -- no unhandled exceptions. |

## End-to-End: Session Recovery Under PDS Downtime

**Purpose:** Validate that the worker survives a PDS outage during session creation and recovers automatically.

**Steps:**
1. Start the full stack with `docker compose up -d`.
2. Wait for the worker to create its initial session (log: "Bluesky session created for DID: ...").
3. Block outbound traffic to the PDS (e.g., `sudo pfctl` rule or iptables DROP on the PDS hostname).
4. Force a session refresh by either waiting 30 minutes or temporarily setting `_refresh_interval = timedelta(seconds=5)` and triggering an event.
5. Observe worker logs: expect "Transient error during session refresh" warnings with increasing backoff delays, then "falling back to create_session" after 3 failures, then "Transient error during session creation" with indefinite retries.
6. Restore network access to the PDS.
7. Observe worker logs: expect "Bluesky session created for DID: ..." within one backoff cycle. Worker resumes processing events normally.

## Human Verification Required

The test requirements document states no acceptance criteria require human verification -- all 24 ACs are fully automatable. The integration and end-to-end scenarios above are supplementary validation for confidence in production readiness, not required by any specific AC.

## Traceability

| Acceptance Criterion | Automated Test | Manual Step |
|----------------------|----------------|-------------|
| AC1.1 -- 429 with RateLimit-Reset retry | `test_ac1_1_create_session_handles_429_with_retry` | 1.1 |
| AC1.2 -- Transient error backoff | `test_ac1_2_create_session_handles_transient_error_with_backoff` | 1.1 |
| AC1.3 -- Non-retryable error raises | `test_ac1_3_create_session_raises_on_non_retryable_error` | 1.1 |
| AC1.4 -- Missing RateLimit-Reset fallback | `test_ac1_4_missing_ratelimit_reset_header` | 1.3 |
| AC1.5 -- Malformed RateLimit-Reset fallback | `test_ac1_5_malformed_ratelimit_reset_header` | 1.3 |
| AC1.6 -- Past timestamp minimum wait | `test_ac1_6_ratelimit_reset_timestamp_in_past` | 1.3 |
| AC1.7 -- Multiple consecutive 429s | `test_ac1_7_create_session_retries_multiple_429s` | 1.1 |
| AC2.1 -- Refresh transient retry with backoff | `test_ac2_1_refresh_session_retries_on_transient_error` | 1.2 |
| AC2.2 -- Refresh auth error fallback | `test_ac2_2_...401`, `test_ac2_2_...403` | 1.2 |
| AC2.3 -- Refresh exhausted retries fallback | `test_ac2_3_refresh_session_fallback_on_exhausted_retries` | 1.2 |
| AC2.4 -- Refresh 429 no budget consumption | `test_ac2_4_refresh_session_handles_429_without_consuming_retry_budget` | 1.2 |
| AC3.1 -- Create uses Backoff utility | `test_ac3_1_create_session_uses_backoff_for_transient_errors` | 1.1 |
| AC3.2 -- Refresh uses Backoff utility | `test_ac3_2_refresh_session_uses_backoff_for_transient_errors` | 1.2 |
| AC4.1 -- Rate limit log with remaining | `test_ac4_1_create_session_logs_rate_limit_wait` | 1.1 |
| AC4.2 -- Transient retry log | `test_ac4_2_create_session_logs_transient_error_retry` | 1.1 |
| AC4.3 -- Fallback reason log | `test_ac4_3_refresh_session_logs_fallback_reason` | 1.2 |
| AC5.1 -- Singleton not poisoned | `test_ac5_1_singleton_not_poisoned_on_session_failure` | 1.4 |
| AC5.2 -- Retry after failed init | `test_ac5_2_retry_after_failed_init` | 1.4 |
| AC5.3 -- Singleton caching | `test_ac5_3_singleton_caching_after_success` | 1.4 |
| AC6.1 -- Graceful None session handling | `test_ac6_1_add_did_to_list_handles_missing_session` | 1.5 |
| AC7.1 -- Create session has timeout | `test_ac7_1_create_session_has_timeout` | 1.1 |
| AC7.2 -- Refresh session has timeout | `test_ac7_2_refresh_session_has_timeout` | 1.2 |
| AC7.3 -- Timeout treated as transient | `test_ac7_3_create_session_treats_timeout_as_transient` | 1.1 |
| AC8.1 -- lru_cache maxsize=128 | `test_ac8_1_arguments_base_items_uses_lru_cache_maxsize_128` | 1.6 |
