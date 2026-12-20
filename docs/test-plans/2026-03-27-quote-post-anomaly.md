# Quote Post Anomaly Detection — Human Test Plan

> Paths in this plan reflect the repository tree at its date. The statistical sidecars have since moved into the `sidecars/` git submodule.

## Prerequisites

- Docker Compose stack accessible (`docker compose up -d clickhouse clickhouse-init`)
- ClickHouse client available (e.g., `clickhouse-client` or `docker compose exec clickhouse clickhouse-client`)
- Both sidecar test suites green:
  - `cd quote_overdispersion && uv run pytest` (93 passed)
  - `cd quote_cosharing && uv run pytest` (115 passed)

---

## Phase 1: Materialized View Operational Verification (AC2.7)

| Step | Action | Expected |
|------|--------|----------|
| 1 | `docker compose up clickhouse clickhouse-init -d` and wait for init container to exit | Init container exits with code 0; `06-quote-cosharing.sql` applied |
| 2 | Run: `SELECT name FROM system.tables WHERE name = 'quote_cosharing_pairs_mv'` | Returns one row: `quote_cosharing_pairs_mv` |
| 3 | Run: `SELECT create_table_query FROM system.tables WHERE name = 'quote_cosharing_pairs_mv'` | Query contains `REFRESH EVERY 1 DAY`, the `if(PostEmbedRecordUri != '', PostEmbedRecordUri, PostEmbedRecordWithMediaUri)` coalesce, and `HAVING length(quoters) >= 3` |
| 4 | Insert test data into `osprey_execution_results`: 3 distinct `UserId` values (`user_a`, `user_b`, `user_c`) all quoting the same `PostEmbedRecordUri` (`at://did:plc:target/app.bsky.feed.post/1`) with `__timestamp` = yesterday, `Collection = 'app.bsky.feed.post'`, `OperationKind = 'create'`. Also insert 1 URI quoted by only 2 accounts (below threshold). | Inserts succeed |
| 5 | Trigger refresh: `SYSTEM REFRESH VIEW default.quote_cosharing_pairs_mv` | No error |
| 6 | Query: `SELECT account_a, account_b, weight, shared_uris FROM quote_cosharing_pairs WHERE date = yesterday()` | 3 pairs returned (`user_a/user_b`, `user_a/user_c`, `user_b/user_c`) each with `weight >= 1` and `shared_uris` containing the target URI. No pairs from the 2-account URI. |
| 7 | Insert test data with `PostEmbedRecordWithMediaUri` (not `PostEmbedRecordUri`) for 3 different accounts quoting the same URI, trigger refresh again | Pairs generated from the `PostEmbedRecordWithMediaUri` column, confirming coalesce works for the media variant |

---

## Phase 2: Service Startup and Connectivity (AC3.1)

| Step | Action | Expected |
|------|--------|----------|
| 1 | `docker compose up quote-overdispersion quote-cosharing -d` | Both containers start without immediate exit |
| 2 | Wait 10 seconds, then: `docker compose ps \| grep quote` | Both containers show status `running` (not `restarting` or `exited`) |
| 3 | `docker compose logs quote-overdispersion 2>&1 \| head -30` | Logs show: startup config parameters printed, successful ClickHouse connection, first poll cycle completing (either scoring rows or logging "no rows" for empty data), no tracebacks |
| 4 | `docker compose logs quote-cosharing 2>&1 \| head -30` | Same as step 3: startup parameters, ClickHouse connection, first cycle completion, no tracebacks |
| 5 | `docker inspect --format='{{.RestartCount}}' $(docker compose ps -q quote-overdispersion)` | Returns `0` |
| 6 | `docker inspect --format='{{.RestartCount}}' $(docker compose ps -q quote-cosharing)` | Returns `0` |

---

## Phase 3: Graceful Shutdown (AC3.2)

| Step | Action | Expected |
|------|--------|----------|
| 1 | Ensure both services running: `docker compose up quote-overdispersion quote-cosharing -d` | Both containers in `running` state |
| 2 | Wait for at least one complete poll cycle (check logs for "cycle complete" or similar) | At least one cycle logged |
| 3 | `docker compose stop quote-overdispersion quote-cosharing` | Stop command returns within the default timeout (10s), no `SIGKILL` escalation |
| 4 | `docker compose logs quote-overdispersion 2>&1 \| tail -10` | Final log lines show orderly shutdown (e.g., "shutting down", "received signal"), no stack traces, no `Killed` messages |
| 5 | `docker compose logs quote-cosharing 2>&1 \| tail -10` | Same as step 4 |
| 6 | `docker inspect --format='{{.State.ExitCode}}' $(docker compose ps -a -q quote-overdispersion)` | Returns `0` |
| 7 | `docker inspect --format='{{.State.ExitCode}}' $(docker compose ps -a -q quote-cosharing)` | Returns `0` |

---

## End-to-End: Quote Post Anomaly Detection Pipeline

**Purpose:** Validate that a quote-post URI appearing anomalously in `osprey_execution_results` flows through the overdispersion sidecar, gets flagged, and the `quoted_author_did` field is correctly populated.

| Step | Action | Expected |
|------|--------|----------|
| 1 | Seed `osprey_execution_results` with 14 days of baseline data: one URI (`at://did:plc:target/app.bsky.feed.post/abc`) receiving ~5 quote-posts per day from distinct accounts | Data present in ClickHouse |
| 2 | Insert a spike for today: same URI receiving 50 quote-posts from 40 distinct accounts | Data present |
| 3 | Start `quote-overdispersion`: `docker compose up quote-overdispersion -d` | Container starts, first cycle runs |
| 4 | Wait for one cycle, then query: `SELECT * FROM quote_overdispersion_results WHERE quoted_uri = 'at://did:plc:target/app.bsky.feed.post/abc' ORDER BY run_timestamp DESC LIMIT 1` | Row exists with `is_anomaly = 1`, `volume_p_value < 0.01`, `quoted_author_did = 'did:plc:target'`, `baseline_source = 'entity'` |

---

## End-to-End: Co-Sharing Cluster Detection Pipeline

**Purpose:** Validate that coordinated quote-posting behaviour gets detected as clusters, with correct evolution tracking.

| Step | Action | Expected |
|------|--------|----------|
| 1 | Seed `quote_cosharing_pairs` (or trigger the MV) with data producing a clear 5-member clique (all pairwise weights >= 2) for yesterday's date | Pairs present in `quote_cosharing_pairs` |
| 2 | Start `quote-cosharing`: `docker compose up quote-cosharing -d` | Container starts, first cycle runs |
| 3 | Wait for one cycle, then query: `SELECT * FROM quote_cosharing_clusters WHERE run_date = yesterday()` | One cluster row with `member_count = 5`, `evolution_type = 'birth'`, `temporal_spread_hours > 0` |
| 4 | Query: `SELECT * FROM quote_cosharing_membership WHERE run_date = yesterday()` | 5 rows, one per cluster member, all with the same `cluster_id` |
| 5 | Re-run the sidecar (stop + start), wait for another cycle | Same cluster results; `quote_cosharing_clusters` and `quote_cosharing_membership` contain no duplicates (idempotent delete-before-insert) |

---

## Traceability

| Acceptance Criterion | Automated Test | Manual Step |
|----------------------|----------------|-------------|
| AC1.1 Volume anomaly | `test_analyzer.py::TestScoreRow::test_ac1_1_volume_anomaly_sets_flag` | E2E Pipeline step 4 |
| AC1.2 Density anomaly | `test_analyzer.py::TestScoreRow::test_ac1_2_density_anomaly_sets_flag` | -- |
| AC1.3 Entity baseline | `test_analyzer.py::TestDetermineBaseline::test_ac1_3_*` | E2E Pipeline step 4 (`baseline_source='entity'`) |
| AC1.4 Population fallback | `test_analyzer.py::TestDetermineBaseline::test_ac1_4_*` (x2) | -- |
| AC1.5 Cold start | `test_analyzer.py::TestDetermineBaseline::test_ac1_5_*` + `TestScoreRow::test_ac1_5_*` | -- |
| AC1.6 Extracted DID | `test_analyzer.py::TestExtractQuotedAuthorDid` + `test_db.py::test_ac1_6_*` + `test_main.py::test_ac1_6_*` | E2E Pipeline step 4 (`quoted_author_did`) |
| AC1.7 Malformed URI | `test_analyzer.py::TestExtractQuotedAuthorDid::test_malformed_*` + `test_db.py::test_ac1_7_*` + `test_main.py::test_ac1_7_*` | -- |
| AC1.8 Coalesced URIs | `test_queries.py::test_ac1_8_*` (x4, daily+hourly) | -- |
| AC2.1 Edge weight | `test_analyzer.py::TestBuildGraph` (x7 tests) | -- |
| AC2.2 Cluster size | `test_analyzer.py::TestClusterGraph::test_cluster_graph_filters_small_clusters` | E2E Cluster step 3 |
| AC2.3 Temporal metrics | `test_analyzer.py::TestComputeTemporalMetrics` (x4 tests) | E2E Cluster step 3 (`temporal_spread_hours`) |
| AC2.4 Evolution types | `test_analyzer.py::TestComputeEvolution` (birth, continuation, merge, split, death) | E2E Cluster step 3 (`evolution_type`) |
| AC2.5 Birth classification | `test_analyzer.py::TestComputeEvolution::test_evolution_birth_*` + `test_evolution_first_run_all_births` | E2E Cluster step 3 |
| AC2.6 Idempotent re-run | `test_db.py::test_delete_run_date_issues_alter_table_delete` | E2E Cluster step 5 |
| AC2.7 MV pairs | Static SQL verification (file content) | Phase 1 steps 1-7 |
| AC3.1 Service startup | -- | Phase 2 steps 1-6 |
| AC3.2 Graceful shutdown | -- | Phase 3 steps 1-7 |
