# Dispersion Diagnostic — Human Test Plan

> Paths in this plan reflect the repository tree at its date. The statistical sidecars have since moved into the `sidecars/` git submodule.

## Prerequisites

- ClickHouse running with `pds_signup_anomalies` table (schema from `clickhouse-init/02-signup-anomalies.sql`)
- `osprey_execution_results` table populated with identity events (use `docker compose --profile test_data up kafka-test-data-producer -d`)
- `cd signup_anomaly && uv run pytest` passing (95/95)
- `docker compose up signup-anomaly` running or ready to start

## Phase 1: Schema Verification

| Step | Action | Expected |
|------|--------|----------|
| 1.1 | Connect to ClickHouse CLI: `clickhouse-client --host localhost --password clickhouse` | Connected |
| 1.2 | Run `DESCRIBE TABLE pds_signup_anomalies` | Table includes `rolling_variance Nullable(Float64)` and `dispersion_index Nullable(Float64)` columns |
| 1.3 | Run `SELECT rolling_variance, dispersion_index FROM pds_signup_anomalies LIMIT 0` | Query succeeds (columns exist and are queryable) |

## Phase 2: SQL Query Correctness

| Step | Action | Expected |
|------|--------|----------|
| 2.1 | Generate daily SQL: `from signup_anomaly.config import AnalysisConfig; from signup_anomaly.queries import daily_aggregation_query; print(daily_aggregation_query(AnalysisConfig(...)))` | Printed SQL contains `varPop(signup_count) OVER`, `CASE WHEN avg(signup_count) OVER ... >= 1.0`, `ELSE NULL`, and `AS dispersion_index` |
| 2.2 | Copy the printed daily SQL and execute it directly in ClickHouse CLI against real data | Query executes without syntax errors; results include `rolling_variance`, `dispersion_index`, and `population_dispersion_index` columns |
| 2.3 | Repeat steps 2.1-2.2 for `hourly_aggregation_query` | Same structure with hourly window sizes (`baseline_days * 24`); query executes successfully |
| 2.4 | In the daily query results, find a PDS with `baseline_days_available >= 3` and `rolling_mean >= 1.0` | `dispersion_index` is non-NULL and equals approximately `rolling_variance / rolling_mean` |
| 2.5 | In the daily query results, find a PDS with `rolling_mean < 1.0` (low-volume host) | `dispersion_index` is NULL while `rolling_variance` may still have a value |
| 2.6 | In the daily query results, find a PDS with `baseline_days_available < 3` (new host) | `rolling_variance` is NULL (insufficient window), `dispersion_index` is NULL |

## Phase 3: Population Dispersion Fallback

| Step | Action | Expected |
|------|--------|----------|
| 3.1 | In the daily query results, check the `population_dispersion_index` column | All rows in a given run share the same `population_dispersion_index` value (it's a pooled aggregate) |
| 3.2 | Verify `population_dispersion_index` is computed from entities with sufficient history only | The pooled formula uses `baseline_days_available >= cold_start_min_days` filter; manually compute `SUM(variance * n) / SUM(mean * n)` for eligible entities and compare |

## Phase 4: End-to-End Pipeline

| Step | Action | Expected |
|------|--------|----------|
| 4.1 | Start the sidecar: `docker compose up signup-anomaly` | Sidecar starts, logs show "Running cycle..." |
| 4.2 | Wait for one full cycle to complete | Logs show daily and hourly scoring completed, results inserted |
| 4.3 | Query ClickHouse: `SELECT pds_host, rolling_variance, dispersion_index, is_anomaly, p_value FROM pds_signup_anomalies ORDER BY run_timestamp DESC LIMIT 20` | Results present with `rolling_variance` and `dispersion_index` populated for hosts with sufficient history; NULL for cold-start hosts |
| 4.4 | Query for a known high-volume PDS: `SELECT * FROM pds_signup_anomalies WHERE pds_host = '<known_host>' ORDER BY run_timestamp DESC LIMIT 5` | `rolling_variance` and `dispersion_index` are non-NULL; `is_anomaly` and `p_value` unchanged from pre-dispersion behaviour |
| 4.5 | Query for a known new/low-volume PDS | `dispersion_index` is NULL or uses population fallback value |

## End-to-End: Scoring Invariance

Confirm that adding dispersion columns has zero effect on existing anomaly detection scoring.

| Step | Action | Expected |
|------|--------|----------|
| E2E.1 | Before deploying the dispersion changes, record `is_anomaly`, `p_value`, `expected_lambda`, `baseline_source` for 5-10 PDS hosts from the most recent cycle | Baseline values captured |
| E2E.2 | Deploy the dispersion changes and run a cycle against the same time window | `is_anomaly`, `p_value`, `expected_lambda`, `baseline_source` are identical for all hosts compared to E2E.1 |
| E2E.3 | Verify `rolling_variance` and `dispersion_index` are the only new non-NULL columns in the output | No other column values changed |

## End-to-End: Dispersion as Diagnostic Signal

Validate that dispersion_index > 1 correlates with overdispersed signup patterns.

| Step | Action | Expected |
|------|--------|----------|
| D.1 | Query: `SELECT pds_host, dispersion_index, rolling_mean, rolling_variance FROM pds_signup_anomalies WHERE dispersion_index IS NOT NULL AND granularity = 'daily' ORDER BY dispersion_index DESC LIMIT 10` | Hosts with highest dispersion_index have `rolling_variance >> rolling_mean` (bursty signup patterns) |
| D.2 | For a host with `dispersion_index` close to 1.0, inspect the underlying daily signup counts | Counts should be relatively stable (Poisson-like) |
| D.3 | For a host with `dispersion_index >> 1.0`, inspect the underlying daily signup counts | Counts should show high variability (bursts or droughts) |

## Traceability

| Acceptance Criterion | Automated Test | Manual Step |
|----------------------|----------------|-------------|
| AC1.1 | `test_queries.py::TestDailyAggregationQuery::test_includes_variance_window_function` | 2.1, 2.2 |
| AC1.2 | `test_queries.py::TestHourlyAggregationQuery::test_includes_variance_window_function` | 2.3 |
| AC1.3 | `test_queries.py::*::test_includes_dispersion_index_mean_guard` | 2.4 |
| AC1.4 | `test_queries.py::*::test_includes_dispersion_index_mean_guard` | 2.5 |
| AC1.5 | `test_queries.py::*::test_includes_dispersion_index_mean_guard` | 2.6 |
| AC2.1 | `test_queries.py::*::test_includes_population_dispersion_pooled_formula` | 3.1, 3.2 |
| AC2.2 | `test_analyzer.py::TestDetermineDispersion::test_uses_population_*` | 4.5 |
| AC2.3 | `test_analyzer.py::TestDetermineDispersion::test_returns_none_*` | 4.5 |
| AC3.1 | `test_db.py::test_create_scored_result_with_dispersion_fields` + `test_main.py::test_dispersion_values_flow_through_pipeline` | 4.3, 4.4 |
| AC3.2 | Same as AC3.1 | 4.3, 4.4 |
| AC3.3 | `test_db.py::test_create_aggregated_row_with_dispersion_fields` + `test_main.py::test_all_dispersion_none` | 4.5 |
| AC4.1 | `test_analyzer.py::TestScoreRow::test_ac4_1_compute_p_value_unchanged_with_dispersion_fields` | E2E.1-E2E.3 |
| AC4.2 | `test_analyzer.py::TestScoreRow::test_ac4_2_is_anomaly_unchanged_with_dispersion_fields` + `test_main.py::test_ac5_1_existing_scoring_unaffected_by_dispersion_fields` | E2E.1-E2E.3 |
| AC5.1 | All 95 tests passing | E2E.2 |
| AC5.2 | `test_main.py::test_dispersion_*`, `test_cold_start_*`, `test_mean_guard_*`, `test_all_dispersion_none` | 4.3-4.5, D.1-D.3 |
