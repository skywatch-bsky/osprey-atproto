# PDS Signup Anomaly Detection — Human Test Plan

> Paths in this plan reflect the repository tree at its date. The statistical sidecars have since moved into the `sidecars/` git submodule.

## Prerequisites
- Docker Compose stack running: `docker compose up` from project root
- All automated tests passing: `cd signup_anomaly && uv run pytest` (63 tests)
- ClickHouse accessible at localhost:8123
- `clickhouse-init/02-signup-anomalies.sql` migration has run (happens automatically on compose up)
- `osprey_execution_results` table contains identity events (use `docker compose --profile test_data up kafka-test-data-producer -d` to seed)

## Phase 1: Data Exclusion Verification (AC3.1, AC3.2)

| Step | Action | Expected |
|------|--------|----------|
| 1 | Insert test identity events into `osprey_execution_results` with PdsHost values: `pds.example.bsky.network`, `some.bsky.network`, `bridgy-fed.appspot.com`, `mostr.pub`, `legitimate-pds.example.com` | Insert succeeds |
| 2 | Run one analysis cycle: `docker compose up signup-anomaly` and wait for one cycle to complete (check logs for "cycle complete") | Cycle completes without errors |
| 3 | Query: `SELECT DISTINCT pds_host FROM pds_signup_anomalies` | `legitimate-pds.example.com` present. None of: `pds.example.bsky.network`, `some.bsky.network`, `bridgy-fed.appspot.com`, `mostr.pub` |

## Phase 2: End-to-End Pipeline (AC4.1)

| Step | Action | Expected |
|------|--------|----------|
| 1 | Seed `osprey_execution_results` with identity events: ~50 events/day for 7 days from `stable-pds.example.com`, then 200 events on the current day. Also seed ~50 events/day for 7 days from `normal-pds.example.com` with 52 events on the current day. | Insert succeeds |
| 2 | Run one analysis cycle via `docker compose up signup-anomaly` | Cycle completes, logs show rows fetched and results inserted |
| 3 | Query: `SELECT * FROM pds_signup_anomalies WHERE pds_host = 'stable-pds.example.com' AND granularity = 'daily' ORDER BY run_timestamp DESC LIMIT 1` | Row exists with: is_anomaly=1, p_value < 0.01, expected_lambda approximately 50, baseline_source='entity', all columns non-null |
| 4 | Query: `SELECT * FROM pds_signup_anomalies WHERE pds_host = 'normal-pds.example.com' AND granularity = 'daily' ORDER BY run_timestamp DESC LIMIT 1` | Row exists with: is_anomaly=0, p_value > 0.05, all columns non-null |
| 5 | Query: `SELECT toTypeName(granularity), toTypeName(baseline_source), toTypeName(run_timestamp), toTypeName(sample_dids) FROM pds_signup_anomalies LIMIT 1` | granularity is Enum8, baseline_source is Enum8, run_timestamp is DateTime64, sample_dids is Array(String) |

## Phase 3: Granularity Enum Verification (AC5.3)

| Step | Action | Expected |
|------|--------|----------|
| 1 | After at least one full cycle has run, query: `SELECT DISTINCT granularity FROM pds_signup_anomalies` | Both `'daily'` and `'hourly'` values present |
| 2 | Query: `SELECT granularity, count(*) FROM pds_signup_anomalies GROUP BY granularity` | Non-zero counts for both daily and hourly |

## Phase 4: MCP Tool Integration (AC4.2)

| Step | Action | Expected |
|------|--------|----------|
| 1 | Ensure both `skywatch-osprey` (this PR) and the `claude-skills` MCP validation PR are deployed | Both services running |
| 2 | In a Claude investigation session, invoke the `clickhouse_query` MCP tool with: `SELECT * FROM pds_signup_anomalies LIMIT 5` | Results return successfully with all columns |
| 3 | Try: `SELECT pds_host, observed_count, p_value FROM pds_signup_anomalies WHERE is_anomaly = 1 ORDER BY p_value ASC LIMIT 10` | Query succeeds, returns anomalous PDS hosts ordered by statistical significance |

## End-to-End: Cold Start Scenario

| Step | Action | Expected |
|------|--------|----------|
| 1 | Insert 1 identity event for a never-before-seen PDS: `brand-new-pds.example.com` | Insert succeeds |
| 2 | Run one analysis cycle | Cycle completes without errors or division-by-zero crashes |
| 3 | Query: `SELECT baseline_source, expected_lambda, p_value, is_anomaly FROM pds_signup_anomalies WHERE pds_host = 'brand-new-pds.example.com' LIMIT 1` | baseline_source='population', expected_lambda equals the population median (or 0 if no other PDS data exists), p_value is a valid float, is_anomaly is 0 or 1 (not null) |

## End-to-End: Dual Threshold Behaviour

| Step | Action | Expected |
|------|--------|----------|
| 1 | Seed a PDS with 7 days of ~50 signups/day history, then a spike of ~65 on the current day (p-value should land between 0.01 and 0.05) | Insert succeeds |
| 2 | Run one analysis cycle | Cycle completes |
| 3 | Query daily result for seeded host | is_anomaly=0 (p > 0.01, not significant at daily threshold) |
| 4 | Query hourly result for same period | is_anomaly=1 (p < 0.05, significant at hourly threshold) |

## Traceability

| Acceptance Criterion | Automated Test | Manual Step |
|----------------------|----------------|-------------|
| AC1.1 - Spike detection | `test_analyzer.py::test_ac1_1_high_observed_count_flagged_as_anomaly` | Phase 2, Step 3 |
| AC1.2 - Normal activity | `test_analyzer.py::test_ac1_2_count_near_mean_not_flagged` | Phase 2, Step 4 |
| AC1.3 - Zero lambda safety | `test_analyzer.py::test_ac1_3_lambda_zero_no_crash` | Cold Start, Step 2-3 |
| AC1.4 - Zero observed not flagged | `test_analyzer.py::test_ac1_4_zero_count_never_anomalous` | — (fully covered by unit test) |
| AC2.1 - Population baseline fallback | `test_analyzer.py::test_ac2_1_cold_start_uses_population_baseline` | Cold Start, Step 3 |
| AC2.2 - Entity baseline with history | `test_analyzer.py::test_ac2_2_sufficient_history_uses_entity_baseline` | Phase 2, Step 3 |
| AC3.1 - bsky.network exclusion | `test_queries.py::test_excludes_bsky_network` | Phase 1, Steps 1-3 |
| AC3.2 - Bridge host exclusion | `test_queries.py::test_excludes_bridgy_fed` + `test_excludes_mostr_pub` | Phase 1, Steps 1-3 |
| AC4.1 - Full pipeline output | `test_main.py::test_ac4_1_writes_all_results_with_columns_populated` | Phase 2, Steps 1-5 |
| AC4.2 - MCP SQL validation | `sql-validation.test.ts` (cross-repo) | Phase 4, Steps 1-3 |
| AC5.1 - Daily threshold (0.01) | `test_main.py::test_ac5_1_daily_threshold_correctly_applied` | Dual Threshold, Step 3 |
| AC5.2 - Hourly threshold (0.05) | `test_main.py::test_ac5_2_hourly_threshold_correctly_applied` | Dual Threshold, Step 4 |
| AC5.3 - Granularity enum values | `test_main.py::test_ac5_3_granularity_enum_in_output` | Phase 3, Steps 1-2 |
