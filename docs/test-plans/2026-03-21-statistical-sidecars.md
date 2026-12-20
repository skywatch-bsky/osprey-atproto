# Statistical Analysis Sidecars — Human Test Plan

> Paths in this plan reflect the repository tree at its date. The statistical sidecars have since moved into the `sidecars/` git submodule.

## Prerequisites

- Docker Compose environment running (`docker compose up -d clickhouse`)
- Test data loaded or available via `docker compose --profile test_data up kafka-test-data-producer -d`
- Both sidecar test suites passing:
  - `cd url_overdispersion && uv run pytest -v` (87 passed)
  - `cd account_entropy && uv run pytest -v` (73 passed)

## Phase 1: Docker Build and Startup (AC3.2, AC3.3)

| Step | Action | Expected |
|------|--------|----------|
| 1.1 | Run `docker compose build url-overdispersion` | Build completes with exit code 0, image tagged |
| 1.2 | Run `docker compose build account-entropy` | Build completes with exit code 0, image tagged |
| 1.3 | Run `docker compose up url-overdispersion -d` and watch logs with `docker compose logs -f url-overdispersion` | Container starts, logs show startup message, no import errors or crash |
| 1.4 | Run `docker compose up account-entropy -d` and watch logs with `docker compose logs -f account-entropy` | Container starts, logs show startup message, no import errors or crash |
| 1.5 | Verify both containers stay running for at least 2 cycle intervals: `docker compose ps` after ~30 minutes | Both containers show status "Up", no restart count increments |

## Phase 2: ClickHouse Connectivity and Schema (AC3.4)

| Step | Action | Expected |
|------|--------|----------|
| 2.1 | Stop ClickHouse: `docker compose stop clickhouse`. Wait for next sidecar cycle. Check sidecar logs. | Both sidecars log an error (connection refused or timeout), do NOT exit |
| 2.2 | Restart ClickHouse: `docker compose start clickhouse`. Wait for next cycle. | Both sidecars recover, log successful query execution on the next cycle |
| 2.3 | Connect to ClickHouse and verify output tables exist: `clickhouse-client -q "SHOW TABLES LIKE '%overdispersion%'"` and `"SHOW TABLES LIKE '%entropy%'"` | `url_overdispersion_results` and `account_entropy_results` tables exist |

## Phase 3: End-to-End Data Flow (AC1.1-AC1.9, AC2.1-AC2.8)

| Step | Action | Expected |
|------|--------|----------|
| 3.1 | Generate test data via `docker compose --profile test_data up kafka-test-data-producer -d`. Wait for data to flow through Osprey worker into `osprey_execution_results`. | `SELECT count() FROM osprey_execution_results WHERE Collection = 'app.bsky.feed.post'` returns > 0 rows |
| 3.2 | Wait for url_overdispersion to complete at least one cycle. Query: `SELECT domain, total_shares, volume_p_value, density_p_value, is_anomaly, baseline_source, granularity, sample_dids, sample_urls, on_watchlist FROM url_overdispersion_results LIMIT 10` | Rows present. `volume_p_value` and `density_p_value` in [0, 1]; `is_anomaly` is 0 or 1; `baseline_source` is 'entity' or 'population'; `granularity` is 'daily' or 'hourly'; `sample_dids` and `sample_urls` are non-empty arrays; `on_watchlist` is 0 or 1 |
| 3.3 | Verify both granularities: `SELECT granularity, count() FROM url_overdispersion_results GROUP BY granularity` | Both 'daily' and 'hourly' rows present |
| 3.4 | Verify min_sharers filtering: `SELECT min(unique_sharers) FROM url_overdispersion_results` | Value >= 3 (default `URL_OVERDISPERSION_MIN_SHARERS`) |
| 3.5 | Wait for account_entropy to complete at least one cycle. Query: `SELECT user_id, post_count, hourly_entropy, interval_entropy, hourly_flag, interval_flag, is_bot_like, mean_interval_seconds, stddev_interval_seconds, sample_rkeys FROM account_entropy_results LIMIT 10` | Rows present. Entropy values non-negative; flags are 0 or 1; interval stats non-negative; `sample_rkeys` is non-empty array |
| 3.6 | Verify conjunction logic: `SELECT hourly_flag, interval_flag, is_bot_like, count() FROM account_entropy_results GROUP BY hourly_flag, interval_flag, is_bot_like` | Every row with `is_bot_like=1` has BOTH `hourly_flag=1` AND `interval_flag=1` |
| 3.7 | Verify min_posts filtering: `SELECT min(post_count) FROM account_entropy_results` | Value >= 10 (default `ACCOUNT_ENTROPY_MIN_POSTS`) |

## Phase 4: Configuration Override Verification (AC1.5, AC2.1)

| Step | Action | Expected |
|------|--------|----------|
| 4.1 | Set `URL_OVERDISPERSION_MIN_SHARERS=10` in docker-compose env, restart url-overdispersion | After next cycle, `SELECT min(unique_sharers) FROM url_overdispersion_results` returns >= 10 |
| 4.2 | Set `URL_OVERDISPERSION_WATCHLIST_DOMAINS=example.com,test.org` in docker-compose env, restart url-overdispersion | After next cycle with matching domains, `on_watchlist=1` for those domains |
| 4.3 | Set `ACCOUNT_ENTROPY_WINDOW_DAYS=14` in docker-compose env, restart account-entropy | After next cycle, window_end - window_start = 14 days |

## Traceability

| Acceptance Criterion | Automated Test | Manual Step |
|----------------------|----------------|-------------|
| AC1.1 | `test_queries.py` (collection/operation filters) | 3.1 |
| AC1.2 | `test_analyzer.py` (p-value computation) | 3.2 |
| AC1.3 | `test_analyzer.py` (entity baseline) | 3.2 |
| AC1.4 | `test_analyzer.py` (population fallback) | 3.2 |
| AC1.5 | `test_config.py` (defaults/overrides) | 4.1, 4.2 |
| AC1.6 | `test_queries.py` (HAVING min_sharers) | 3.4 |
| AC1.7 | `test_analyzer.py` (zero baseline) | 3.2 |
| AC1.8 | `test_main.py` (sample evidence) | 3.2 |
| AC1.9 | `test_main.py` (watchlist) | 4.2 |
| AC2.1 | `test_queries.py` (filters/window) | 3.5 |
| AC2.2 | `test_analyzer.py` (hourly entropy) | 3.5 |
| AC2.3 | `test_analyzer.py` (interval entropy) | 3.5 |
| AC2.4 | `test_analyzer.py` (conjunction) | 3.6 |
| AC2.5 | `test_queries.py` (HAVING min_posts) | 3.7 |
| AC2.6 | `test_analyzer.py` (concentrated hours) | 3.5 |
| AC2.7 | `test_main.py` (flags/samples) | 3.5 |
| AC2.8 | `test_main.py` (interval stats) | 3.5 |
| AC3.1 | `test_main.py` (polling loop) | 1.3, 1.4, 1.5 |
| AC3.2 | N/A (human only) | 1.1, 1.3 |
| AC3.3 | N/A (human only) | 1.2, 1.4 |
| AC3.4 | `test_main.py` (exception handling) | 2.1, 2.2 |
| AC3.5 | N/A (meta-criterion) | Run both test suites |
