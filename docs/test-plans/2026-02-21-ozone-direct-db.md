# Human Test Plan: Ozone Direct Database Labels Integration

> Paths in this plan reflect the repository tree at its date. `example_plugins/` has since been renamed to `skywatch_plugins/`.

## Prerequisites

- Docker Compose environment running (`docker-compose.yaml` + `docker-compose.test.yaml`)
- All automated tests passing:
  ```bash
  docker compose -f docker-compose.yaml -f docker-compose.test.yaml --profile test \
    run --rm --remove-orphans test_runner run-tests -v
  ```
- Access to a staging environment with real Ozone database connectivity (for AC4.2 end-to-end)

## Phase 1: Model and Connection Verification

| Step | Action | Expected |
|------|--------|----------|
| 1.1 | Run Phase 1 unit/integration tests: `docker compose -f docker-compose.yaml -f docker-compose.test.yaml --profile test run --rm --remove-orphans test_runner run-tests example_plugins/src/services/tests/test_ozone_label_model.py -v` | All 8 tests pass. Output shows `TestOzoneLabelModelStructure` (5 tests), `TestOzoneLabelModelIsolation` (3 tests), and `TestOzoneLabelModelDatabaseConnection` (1 test) all green. |
| 1.2 | Verify no DDL leakage: inspect test output for any `CREATE TABLE` or `ALTER TABLE` statements against the shared osprey metadata | No DDL statements for the `label` table appear in the shared osprey_db connection logs. |

## Phase 2: Label Service Integration

| Step | Action | Expected |
|------|--------|----------|
| 2.1 | Run Phase 2 integration tests: `docker compose -f docker-compose.yaml -f docker-compose.test.yaml --profile test run --rm --remove-orphans test_runner run-tests example_plugins/src/services/tests/test_ozone_direct_db_labels_service.py -v` | All 14 tests pass: 2 active label tests, 3 negation tests, 3 expiration tests, 2 non-DID tests, 1 exception test, 3 read-modify-write tests, 2 event resolution tests. |
| 2.2 | Review test output for the `test_unparseable_exp_skipped_with_warning` test specifically | The test confirms a warning is logged. Verify the warning message includes the unparseable value `'not-a-date'` for traceability. |

## Phase 3: Provider and Plugin Registration

| Step | Action | Expected |
|------|--------|----------|
| 3.1 | Run Phase 3 unit tests: `docker compose -f docker-compose.yaml -f docker-compose.test.yaml --profile test run --rm --remove-orphans test_runner run-tests example_plugins/src/services/tests/test_ozone_direct_db_labels_provider.py -v` | All 6 tests pass: 2 cache TTL tests (default + parametrized), 1 isinstance test, 1 hook registration test, 2 UDF exclusion tests. |

## Phase 4: Dead Code Removal Verification

| Step | Action | Expected |
|------|--------|----------|
| 4.1 | Run from the project root: `grep -r "HasAtprotoLabel\|set_atproto_label\|has_atproto_label\|_seed_label_cache_if_needed" example_plugins/src/ --include="*.py"` | Zero matches outside of test files. Only matches should be the AC3.3 test assertions in `test_ozone_direct_db_labels_provider.py`. |
| 4.2 | Verify old service file is deleted: `ls example_plugins/src/services/ozone_labels_service.py` | File not found / `No such file or directory`. |
| 4.3 | Run full test suite to verify no regressions: `docker compose -f docker-compose.yaml -f docker-compose.test.yaml --profile test run --rm --remove-orphans test_runner run-tests -v` | All tests pass, including pre-existing tests that may have depended on the old labels service. |

## End-to-End: Staging Deployment Smoke Test

**Purpose:** Validate that the direct-DB labels integration works in a real environment with actual Ozone database connectivity.

| Step | Action | Expected |
|------|--------|----------|
| E2E.1 | Deploy to a staging environment with the updated `docker-compose.yaml`. Replace `ozone-host:5432` placeholder with the real Ozone PostgreSQL address and credentials. | Containers start without errors. |
| E2E.2 | Check `osprey-worker` container logs for `Initialized OzoneDirectDbLabelsService with database: ozone_db`. | Log message confirms the service connected to the ozone_db. |
| E2E.3 | Trigger a rule evaluation against a known-labeled DID (a DID that has active labels in the Ozone `label` table). Check logs or rule output for the `HasLabel` UDF resolving the label. | The rule correctly identifies the DID's labels via the direct postgres read path. |
| E2E.4 | Trigger a rule that calls `read_modify_write_labels_atomically` (e.g., a rule that applies a new label). Verify the label appears in Ozone's admin interface. | The label write goes through the Ozone HTTP API. The Ozone admin panel shows the newly applied label. |
| E2E.5 | Verify the cache TTL is effective: call `HasLabel` for the same DID twice within 300 seconds. Check logs for whether the second call hits the database or the cache. | The second call within the TTL window does not produce a new database query log entry. |

## End-to-End: Label Lifecycle Through Event Log

**Purpose:** Validate the full apply/negate/expire lifecycle against real data.

| Step | Action | Expected |
|------|--------|----------|
| LC.1 | Use Ozone admin to apply a label (e.g., "test-label") to a test DID. | Label appears in the `label` table with `neg=NULL`. |
| LC.2 | Trigger a rule evaluation for that DID. | `read_labels` returns `test-label` with `LabelStatus.ADDED`. |
| LC.3 | Use Ozone admin to negate the label on the same DID. | A new row appears in the `label` table with `neg=true` and a higher `id`. |
| LC.4 | Trigger a rule evaluation for that DID (after cache TTL expires or with TTL=0). | `read_labels` does NOT return `test-label` (negation resolved correctly). |

## Human Verification Required

| Criterion | Why Manual | Steps |
|-----------|------------|-------|
| AC4.2 - Docker Compose YAML correctness | Placeholder credentials (`FoolishOzonePassword`, `ozone-host`) must be replaced with real values. Automated tests can't verify network reachability or `pg_hba.conf` on the Ozone server. | 1. Open `docker-compose.yaml`. 2. Verify `POSTGRES_HOSTS` for `osprey-worker` (line 104) and `osprey-ui-api` (line 175) both include `ozone_db` connection strings. 3. Verify `OSPREY_LABELS_CACHE_TTL_SECONDS=300` is present for `osprey-worker` (line 105). 4. Open `docker-compose.test.yaml`. 5. Verify `POSTGRES_HOSTS` for `test_runner` (line 91) includes `ozone_db`. 6. In staging, replace placeholder credentials and confirm the worker can connect to the real Ozone database. |
| AC4.1 - No dead code | While grep covers string matches, a reviewer should check for dynamic imports or string-based lookups (e.g., `importlib.import_module`, `getattr`) that might reference the removed symbols. | 1. Search the codebase for `import_module`, `getattr`, or `__import__` calls that reference `ozone_labels_service`, `HasAtprotoLabel`, or the other removed symbols. 2. Confirm zero results. |
| AC1.2 - No DDL on Ozone DB | The test verifies metadata isolation, but a human should confirm that in production the `init_from_config('ozone_db')` call does not attempt schema creation on the real Ozone database. | 1. Connect to the real Ozone database during staging deployment. 2. Check PostgreSQL statement logs for any `CREATE TABLE`, `ALTER TABLE`, or `DROP TABLE` statements from the osprey connection. 3. Confirm zero DDL statements. |

## Traceability

| Acceptance Criterion | Automated Test | Manual Step |
|----------------------|----------------|-------------|
| AC1.1 - Model maps all columns | `test_ozone_label_model.py::TestOzoneLabelModelStructure` (5 tests) | Phase 1, Step 1.1 |
| AC1.2 - Connection without DDL | `test_ozone_label_model.py::TestOzoneLabelModelIsolation` (3 tests) + `TestOzoneLabelModelDatabaseConnection` (1 test) | Phase 1, Step 1.2; Human Verification AC1.2 |
| AC2.1 - Active labels with ADDED | `test_ozone_direct_db_labels_service.py::TestReadLabelsActiveLabels` (2 tests) | Phase 2, Step 2.1 |
| AC2.2 - Negated labels excluded | `test_ozone_direct_db_labels_service.py::TestReadLabelsNegation` (3 tests) + `TestMostRecentEventResolution` (2 tests) | Phase 2, Step 2.1; E2E LC.3-LC.4 |
| AC2.3 - Expired labels excluded | `test_ozone_direct_db_labels_service.py::TestReadLabelsExpiration` (3 tests) | Phase 2, Steps 2.1-2.2 |
| AC2.4 - Non-DID returns empty | `test_ozone_direct_db_labels_service.py::TestReadLabelsNonDID` (2 tests) | Phase 2, Step 2.1 |
| AC2.5 - DB failure propagates | `test_ozone_direct_db_labels_service.py::TestReadLabelsException` (1 test) | Phase 2, Step 2.1 |
| AC2 (supplementary) - read_modify_write | `test_ozone_direct_db_labels_service.py::TestReadModifyWriteLabelsAtomically` (3 tests) | E2E, Step E2E.4 |
| AC3.1 - cache_ttl config | `test_ozone_direct_db_labels_provider.py::TestOzoneDirectDbLabelsProviderCacheTTL` (2 tests, parametrized) | E2E, Step E2E.5 |
| AC3.2 - Hook returns provider | `test_ozone_direct_db_labels_provider.py::TestPluginRegistrationHook` (1 test) | Phase 3, Step 3.1 |
| AC3.3 - HasAtprotoLabel not in UDFs | `test_ozone_direct_db_labels_provider.py::TestRegisterUDFsDoesNotHaveAtprotoLabel` (2 tests) | Phase 4, Step 4.1 |
| AC4.1 - No dead code | Grep verification (semi-auto) | Phase 4, Steps 4.1-4.2; Human Verification AC4.1 |
| AC4.2 - Docker Compose config | Grep verification (semi-auto) | Phase 4, Step 4.3; Human Verification AC4.2; E2E Steps E2E.1-E2E.2 |
