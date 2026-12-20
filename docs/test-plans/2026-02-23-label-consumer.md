# Human Test Plan: Label Consumer

> Paths in this plan reflect the repository tree at its date. `example_plugins/` has since been renamed to `skywatch_plugins/`.

**Implementation Plan:** `docs/implementation-plans/2026-02-23-label-consumer/`
**Date Generated:** 2026-02-23

---

## Prerequisites

- Docker Compose environment running (`docker compose up -d postgresosprey`)
- Access to at least two labeler endpoints (e.g., `ozone.skywatch.blue`, `labeler.hailey.at`)
- `psql` access to the Postgres instance
- Go 1.25+ installed (for running the Go consumer outside Docker)
- Python environment with pytest configured

---

## Automated Tests (Run First)

These tests have automated coverage and should be run before manual verification:

```bash
# From osprey-for-atproto root
cd example_plugins && python -m pytest tests/ -v
```

| AC | Status | Notes |
|----|--------|-------|
| label-consumer.AC4.1 | [ ] Pass / [ ] Fail | `test_local_db_labels_service.py` - read_labels returns active labels |
| label-consumer.AC4.2 | [ ] Pass / [ ] Fail | `test_local_db_labels_service.py` - expired labels excluded |
| label-consumer.AC4.3 | [ ] Pass / [ ] Fail | `test_local_db_labels_service.py` - deleted labels excluded |
| label-consumer.AC5.1 | [ ] Pass / [ ] Fail | `test_ozone_label_sink_write_through.py` - write-through persists and is immediately readable |
| label-consumer.AC5.2 | [ ] Pass / [ ] Fail | `test_ozone_label_sink_write_through.py` - write-through uses correct labeler DID as src |
| label-consumer.AC5.3 | [ ] Pass / [ ] Fail | `test_ozone_label_sink_write_through.py` - write-through failure is best-effort, doesn't block Ozone |

---

## Manual Verification

### 1. WebSocket Connection & CBOR Decoding (AC1.1, AC1.2)

**Phase:** 2 | **Priority:** Critical

**Steps:**
1. From the `label-consumer` checkout, run: `go run .`
2. Observe log output for a `connected` message
3. Wait for incoming label events (should appear within seconds)
4. Verify each event log line contains: `seq` (integer), `src` (DID string starting with `did:`), `uri` (AT URI), `val` (label string), `neg` (boolean)
5. Verify no garbled or empty fields appear

**Expected:** Consumer connects, logs decoded label events with all fields populated correctly.

| AC | Status |
|----|--------|
| label-consumer.AC1.1 | [ ] Pass / [ ] Fail |
| label-consumer.AC1.2 | [ ] Pass / [ ] Fail |

---

### 2. Cursor-Based Resume (AC1.3)

**Phase:** 2 | **Priority:** Critical

**Steps:**
1. Insert a known cursor: `INSERT INTO label_consumer_cursors (host, cursor_value) VALUES ('ozone.skywatch.blue', 100) ON CONFLICT (host) DO UPDATE SET cursor_value = 100;`
2. Restart the consumer
3. Verify log shows `connected, cursor=100` (or similar cursor reference)
4. Verify labels arrive from sequence 100 onward
5. Clean up: let the consumer naturally advance the cursor, or delete the test row

**Expected:** Consumer resumes from the stored cursor position.

| AC | Status |
|----|--------|
| label-consumer.AC1.3 | [ ] Pass / [ ] Fail |

---

### 3. Crash-and-Restart on Disconnect (AC1.4)

**Phase:** 2 | **Priority:** High

**Steps:**
1. Start the consumer
2. Simulate a network interruption (e.g., disconnect network, or kill the labeler process if running locally)
3. Observe that the consumer logs an error and exits with non-zero exit code
4. With `restart: unless-stopped` in docker-compose, verify the container restarts automatically

**Expected:** Consumer crashes on connection loss; container orchestrator restarts it.

| AC | Status |
|----|--------|
| label-consumer.AC1.4 | [ ] Pass / [ ] Fail |

---

### 4. Info Frame Handling (AC1.5)

**Phase:** 2 | **Priority:** Medium

**Steps:**
1. Start the consumer from cursor=0 (backfill mode) to trigger `#info` messages like `OutdatedCursor`
2. Observe that `#info` messages are logged but do not crash the consumer
3. Verify subsequent `#labels` messages continue to be processed

**Expected:** Info frames are logged and skipped; processing continues.

| AC | Status |
|----|--------|
| label-consumer.AC1.5 | [ ] Pass / [ ] Fail |

---

### 5. Label Persistence (AC2.1, AC2.2)

**Phase:** 3 | **Priority:** Critical

**Steps:**
1. Run the consumer against a live labeler for 10+ seconds
2. Query: `SELECT count(*) FROM labels;` — verify rows exist
3. Query: `SELECT * FROM labels LIMIT 10;` — verify `src`, `uri`, `val` are populated
4. Check consumer logs for any `neg=true` events
5. If a negation is observed, verify the corresponding `(src, uri, val)` row no longer exists in the table

**Expected:** Labels are persisted with correct fields; negations delete rows.

| AC | Status |
|----|--------|
| label-consumer.AC2.1 | [ ] Pass / [ ] Fail |
| label-consumer.AC2.2 | [ ] Pass / [ ] Fail |

---

### 6. Cursor Atomicity & Idempotent Upsert (AC2.3, AC2.4)

**Phase:** 3 | **Priority:** High

**Steps:**
1. Run the consumer, note the cursor value: `SELECT * FROM label_consumer_cursors;`
2. Stop the consumer
3. Note current label count: `SELECT count(*) FROM labels;`
4. Restart the consumer — it should resume from the stored cursor
5. Verify cursor advances monotonically (query cursors table again)
6. Verify no duplicate rows (label count should only increase for new labels, not re-processed ones)
7. Check logs for absence of unique constraint violation errors

**Expected:** Cursor advances monotonically; restarts are idempotent.

| AC | Status |
|----|--------|
| label-consumer.AC2.3 | [ ] Pass / [ ] Fail |
| label-consumer.AC2.4 | [ ] Pass / [ ] Fail |

---

### 7. Multi-Labeler Support (AC3.1, AC3.2)

**Phase:** 4 | **Priority:** High

**Steps:**
1. Set env: `LABEL_CONSUMER_LABELERS='["ozone.skywatch.blue","labeler.hailey.at"]'`
2. Run the consumer
3. Verify logs show `connected` messages for **both** hosts
4. Query: `SELECT * FROM label_consumer_cursors;` — verify two rows with independent cursor values
5. Verify both cursors advance independently
6. (Code review) Confirm `main.go` loops over `cfg.Labelers` with no host-specific logic — adding a third labeler requires only a config change

**Expected:** Each labeler gets its own goroutine and cursor; config-driven, no code changes needed.

| AC | Status |
|----|--------|
| label-consumer.AC3.1 | [ ] Pass / [ ] Fail |
| label-consumer.AC3.2 | [ ] Pass / [ ] Fail |

---

### 8. Docker Deployment (AC6.1)

**Phase:** 7 | **Priority:** Medium

**Steps:**
1. Run: `docker compose up -d postgresosprey label-consumer`
2. Verify: `docker compose ps label-consumer` shows container running
3. Check logs: `docker compose logs label-consumer --tail 20`
4. Verify startup messages include `schema ready` and `connected` for each configured labeler

**Expected:** Container starts and connects successfully via docker-compose.

| AC | Status |
|----|--------|
| label-consumer.AC6.1 | [ ] Pass / [ ] Fail |

---

### 9. No Ozone DB Dependency (AC6.2)

**Phase:** 7 | **Priority:** Medium

**Steps:**
1. Inspect `docker-compose.yaml` — verify worker's `POSTGRES_HOSTS` contains only `osprey_db` (no `ozone_db`)
2. Run: `grep -r 'ozone_db' docker-compose.yaml .env* example_plugins/src/`
3. Verify no references to `ozone_db` remain in runtime config
4. (Optional) Check worker logs for absence of Ozone DB connection attempts

**Expected:** No references to `ozone_db` in runtime configuration.

| AC | Status |
|----|--------|
| label-consumer.AC6.2 | [ ] Pass / [ ] Fail |

---

## Summary

| Category | Count |
|----------|-------|
| Automated (pytest) | 6 |
| Manual verification | 12 |
| **Total ACs** | **18** |
