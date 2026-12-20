# URL Co-Sharing Graph Sidecar — Human Test Plan

> Paths in this plan reflect the repository tree at its date. The statistical sidecars have since moved into the `sidecars/` git submodule.

## Prerequisites
- Docker and Docker Compose installed
- `uv` installed
- Repository cloned and on the `url-cosharing` branch
- `cd url_cosharing && uv run pytest` passes (112 tests, 0 failures)
- ClickHouse accessible via `docker compose up clickhouse -d`

## Phase 1: ClickHouse DDL Execution

| Step | Action | Expected |
|------|--------|----------|
| 1.1 | Run `docker compose up clickhouse -d` and wait for health check to pass | ClickHouse container starts, logs show "Ready for connections" |
| 1.2 | Run `docker compose run --rm clickhouse-init` | All SQL files in `clickhouse-init/` execute without errors, including `05-url-cosharing.sql` |
| 1.3 | Connect to ClickHouse: `docker exec -it clickhouse clickhouse-client` and run `SHOW TABLES` | Tables `url_cosharing_pairs`, `url_cosharing_clusters`, `url_cosharing_membership` are listed |
| 1.4 | Run `SHOW CREATE TABLE url_cosharing_pairs` | DDL displayed; columns include `date`, `account_a`, `account_b`, `weight`, `shared_urls` |
| 1.5 | Run `SHOW CREATE TABLE url_cosharing_clusters` | DDL includes all 14 columns: `run_date`, `cluster_id`, `member_count`, `total_edges`, `total_weight`, `unique_urls`, `temporal_spread_hours`, `mean_posting_interval_seconds`, `sample_dids`, `sample_urls`, `resolution_parameter`, `evolution_type`, `predecessor_cluster_ids`, `jaccard_score` |
| 1.6 | Run `SHOW CREATE TABLE url_cosharing_membership` | DDL includes columns: `run_date`, `cluster_id`, `did`; TTL clause present |
| 1.7 | Re-run `docker compose run --rm clickhouse-init` a second time | All statements succeed idempotently (IF NOT EXISTS semantics) |

## Phase 2: Materialized View Pair Generation

| Step | Action | Expected |
|------|--------|----------|
| 2.1 | Insert synthetic test data into `osprey_execution_results` with at least 3 accounts sharing 2+ common URLs on yesterday's date | Insert completes without errors |
| 2.2 | Wait for materialized view refresh (or trigger manually: `SYSTEM REFRESH VIEW url_cosharing_pairs_mv`) | Refresh completes |
| 2.3 | Query `SELECT * FROM url_cosharing_pairs WHERE date = yesterday()` | Rows appear with correct account pairs, weight reflecting number of shared URLs, and `shared_urls` array populated |
| 2.4 | Verify pair symmetry: for accounts A and B, only one row exists (not both A-B and B-A) | Each pair appears exactly once with `account_a < account_b` ordering |
| 2.5 | Insert data for a URL shared by only 1 account | That URL does not contribute to any pair weight |

## Phase 3: Docker Build

| Step | Action | Expected |
|------|--------|----------|
| 3.1 | Run `docker build -t url-cosharing url_cosharing/` | Image builds successfully; igraph and leidenalg C extensions compile without errors |
| 3.2 | Run `docker run --rm url-cosharing python -c "import igraph; import leidenalg; print('OK')"` | Prints "OK" confirming both libraries import correctly |
| 3.3 | Run `docker compose config --quiet` | Exits with code 0, no errors. `url-cosharing` service defined |

## Phase 4: Full-Stack Sidecar Startup

| Step | Action | Expected |
|------|--------|----------|
| 4.1 | Run `docker compose up url-cosharing -d` | Container starts without immediate crash |
| 4.2 | Run `docker compose logs url-cosharing` within 30 seconds | Logs show config summary (resolution, min_edge_weight, min_cluster_size, etc.) and first cycle attempt |
| 4.3 | Observe first cycle output | If test data from Phase 2 is present, logs show pair count, cluster count, and rows written. If no data, logs show graceful no-op |
| 4.4 | Send SIGTERM: `docker compose stop url-cosharing` | Container shuts down cleanly with exit code 0, logs show graceful shutdown message |

## End-to-End: Coordinated Account Detection

1. Start full stack: `docker compose up -d`
2. Insert synthetic "spam ring" data into `osprey_execution_results`: 5 accounts (did:plc:spam1 through did:plc:spam5) all sharing the same 3 URLs on yesterday's date, plus 3 unrelated accounts sharing 0 common URLs
3. Trigger materialized view refresh: `SYSTEM REFRESH VIEW url_cosharing_pairs_mv`
4. Verify pairs: `SELECT * FROM url_cosharing_pairs WHERE date = yesterday()` — expect 10 pair rows (5 choose 2) with weight >= 3
5. Wait for sidecar cycle (check `docker compose logs url-cosharing` for "cycle complete")
6. Query clusters: `SELECT * FROM url_cosharing_clusters WHERE run_date = today() ORDER BY member_count DESC` — expect 1 cluster with member_count=5, evolution_type='birth', unique_urls=3
7. Query membership: `SELECT * FROM url_cosharing_membership WHERE run_date = today()` — expect 5 rows (one per spam account), all with the same cluster_id
8. Verify the 3 unrelated accounts do NOT appear in any cluster
9. Wait for next cycle (or restart sidecar)
10. Query clusters again — expect same cluster with evolution_type='continuation' and jaccard_score=1.0, inheriting the previous cluster_id

## End-to-End: Cluster Death Detection

1. After the previous E2E scenario, delete or age out the spam ring data so pairs no longer appear for today
2. Wait for the next sidecar cycle
3. Query `url_cosharing_clusters` for the latest run_date — expect a death event with the previous cluster's ID and evolution_type='death'

## Traceability

| Acceptance Criterion | Automated Test | Manual Step |
|----------------------|----------------|-------------|
| AC1.1 (edge weight threshold) | `test_build_graph_with_qualifying_pairs` | — |
| AC1.2 (Leiden two cliques) | `test_cluster_graph_two_cliques` | — |
| AC1.3 (per-cluster metrics) | `test_cluster_result_metrics`, `test_compute_temporal_metrics_with_timestamps` | — |
| AC1.4 (low weight exclusion) | `test_build_graph_filters_low_weight_pairs` | — |
| AC1.5 (min cluster size filter) | `test_cluster_graph_filters_small_clusters` | — |
| AC1.6 (empty input) | `test_build_graph_empty_pairs`, `test_cluster_graph_empty_graph` | — |
| AC1.7 (single clique not fragmented) | `test_cluster_graph_single_clique` | — |
| AC2.1 (continuation) | `test_evolution_continuation` | — |
| AC2.2 (birth) | `test_evolution_birth_single_cluster` | — |
| AC2.3 (merge) | `test_evolution_merge` | — |
| AC2.4 (split) | `test_evolution_split` | — |
| AC2.5 (death) | `test_evolution_death` | — |
| AC2.6 (ID format) | `test_evolution_id_format` | — |
| AC2.7 (first run all births) | `test_evolution_first_run_all_births` | — |
| AC3.1 (env var config) | `test_from_env_overrides` | — |
| AC3.2 (default fallbacks) | `test_from_env_defaults` | — |
| AC3.3 (table name config) | `test_from_env_overrides` + query tests with custom table names | — |
| AC4.4 (lineage chain) | `test_evolution_continuation_lineage` | — |
| DDL execution | — | Phase 1, Steps 1.1-1.7 |
| MV pair generation | — | Phase 2, Steps 2.1-2.5 |
| Docker image build | — | Phase 3, Steps 3.1-3.3 |
| Sidecar startup | — | Phase 4, Steps 4.1-4.4 |
| Full pipeline E2E | — | End-to-End: Coordinated Account Detection |
| Cluster death E2E | — | End-to-End: Cluster Death Detection |
