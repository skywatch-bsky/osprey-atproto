# URL Co-Sharing Graph — Skill & MCP Tool Briefing

> llms.txt for a Claude agent implementing a skill and MCP tool to query the URL co-sharing cluster data.
> Paths in this briefing reflect the repository tree when it was written. The sidecar implementation now lives in the `sidecars/url_cosharing/` git submodule.

**Status of this document.** This is a handoff briefing, not user documentation. The MCP tool surface and skill design below are proposals — no implementation or review is recorded here. The sidecar was not consulted for this briefing, and the deployed schema is defined in `sidecars/clickhouse-init/05-url-cosharing.sql` (sidecars repo). Companion documents: [statistical-sidecars.md](../statistical-sidecars.md) (methods) and [calibration.md](../calibration.md) (operations and tuning).

**Key facts for query design.** The pipeline runs daily and writes results for the completed day, so the most recent data is `today() - 1`. `url_cosharing_pairs` and `url_cosharing_membership` have a 7-day TTL; `url_cosharing_clusters` is retained indefinitely. Pairs exist only for URLs shared by at least the minimum-cosharers threshold (3 in the schema's `HAVING` clause and the documented default), so pair-level queries cannot see below that floor.

## What This System Does

The URL co-sharing sidecar detects coordinated inauthentic behaviour on Bluesky by finding clusters of accounts that repeatedly share the same URLs on the same day. It builds a weighted graph (nodes = accounts, edge weight = number of co-shared URLs), runs Leiden community detection, and tracks how clusters evolve day-to-day.

The pipeline runs daily and writes results to three ClickHouse tables. Your job is to build an MCP tool and investigation skill that lets analysts query these tables during investigations.

## ClickHouse Tables

All tables live in the `default` database.

### `url_cosharing_pairs`

Daily account pairs that co-shared URLs. Populated by a ClickHouse scheduled materialized view. TTL 7 days.

| Column | Type | Description |
|---|---|---|
| `date` | Date | Calendar day |
| `account_a` | String | DID (lexicographically smaller) |
| `account_b` | String | DID (lexicographically larger) |
| `weight` | UInt32 | Count of URLs this pair co-shared on this date |
| `shared_urls` | Array(String) | The actual URLs they co-shared |

**ORDER BY:** `(date, account_a, account_b)`

Key detail: pairs are always stored with `account_a < account_b` (enforced by the materialized view's `WHERE s1.did < s2.did`). When querying for a specific DID, you must check both `account_a` and `account_b`.

### `url_cosharing_clusters`

Cluster-level results with metrics and evolution classification. Populated by the Python sidecar. No TTL — retained indefinitely.

| Column | Type | Description |
|---|---|---|
| `run_date` | Date | Date the clustering ran |
| `cluster_id` | String | Stable ID in `YYYY-MM-DD-NNNN` format (date = birth date) |
| `member_count` | UInt32 | Number of accounts in the cluster |
| `total_edges` | UInt32 | Number of co-sharing edges within the cluster |
| `total_weight` | UInt32 | Sum of edge weights (total co-shared URL instances) |
| `unique_urls` | UInt32 | Count of distinct URLs shared within the cluster |
| `temporal_spread_hours` | Float64 | Hours between earliest and latest post by any cluster member that day |
| `mean_posting_interval_seconds` | Float64 | Average seconds between consecutive posts across all cluster members |
| `sample_dids` | Array(String) | First 10 member DIDs (for quick inspection) |
| `sample_urls` | Array(String) | First 10 URLs shared by the cluster |
| `resolution_parameter` | Float64 | CPM resolution used for this clustering run |
| `evolution_type` | Enum8 | One of: `birth`, `death`, `continuation`, `merge`, `split` |
| `predecessor_cluster_ids` | Array(String) | IDs of previous clusters this evolved from |
| `jaccard_score` | Float64 | Jaccard similarity to best-matching predecessor |

**ORDER BY:** `(run_date, cluster_id)`

### `url_cosharing_membership`

Daily membership snapshots — which DIDs belong to which cluster on which day. TTL 7 days.

| Column | Type | Description |
|---|---|---|
| `run_date` | Date | Date of the snapshot |
| `cluster_id` | String | Cluster ID |
| `did` | String | Account DID |

**ORDER BY:** `(run_date, cluster_id, did)`

## Evolution Types

The sidecar classifies how each cluster relates to the previous day's clusters using Jaccard similarity (|A ∩ B| / |A ∪ B|) on membership sets:

| Type | Meaning | `predecessor_cluster_ids` | `jaccard_score` |
|---|---|---|---|
| `birth` | No previous cluster matches above threshold | Empty | 0.0 |
| `continuation` | Matches exactly one previous cluster, which also maps to only this current cluster | The predecessor ID (inherited as `cluster_id`) | Jaccard with predecessor |
| `merge` | Matches multiple previous clusters | All matching predecessor IDs | Best Jaccard |
| `split` | Matches one previous cluster, but that previous cluster maps to multiple current clusters | The single predecessor ID | Jaccard with predecessor |
| `death` | Previous cluster with no current match | Self | 0.0 |

Cluster IDs are stable: a `continuation` inherits its predecessor's ID. A `birth`, `merge`, or `split` gets a new ID in `YYYY-MM-DD-NNNN` format.

## Useful Query Patterns

### Find clusters a DID belongs to

```sql
SELECT m.cluster_id, m.run_date, c.member_count, c.evolution_type,
       c.unique_urls, c.temporal_spread_hours, c.sample_urls
FROM url_cosharing_membership m
JOIN url_cosharing_clusters c
  ON m.cluster_id = c.cluster_id AND m.run_date = c.run_date
WHERE m.did = '{did}'
ORDER BY m.run_date DESC
```

### Find all members of a cluster

```sql
SELECT did
FROM url_cosharing_membership
WHERE cluster_id = '{cluster_id}'
  AND run_date = '{date}'
ORDER BY did
```

### Get co-sharing pairs for a specific DID

```sql
SELECT date, account_a, account_b, weight, shared_urls
FROM url_cosharing_pairs
WHERE (account_a = '{did}' OR account_b = '{did}')
  AND date = '{date}'
ORDER BY weight DESC
```

### Track cluster evolution over time

```sql
SELECT run_date, cluster_id, member_count, evolution_type,
       predecessor_cluster_ids, jaccard_score
FROM url_cosharing_clusters
WHERE cluster_id = '{cluster_id}'
   OR has(predecessor_cluster_ids, '{cluster_id}')
ORDER BY run_date
```

### Find the most recent day's largest clusters

The pipeline writes results for the completed day, so the most recent data is `today() - 1`.

```sql
SELECT cluster_id, member_count, total_weight, unique_urls,
       temporal_spread_hours, evolution_type, sample_dids, sample_urls
FROM url_cosharing_clusters
WHERE run_date = today() - 1
ORDER BY member_count DESC
LIMIT 20
```

### Find clusters sharing a specific URL

```sql
SELECT DISTINCT c.run_date, c.cluster_id, c.member_count, c.evolution_type
FROM url_cosharing_clusters c
WHERE c.run_date >= today() - 7
  AND hasAny(c.sample_urls, ['{url}'])
ORDER BY c.run_date DESC
```

Note: `sample_urls` only contains the first 10 URLs per cluster. For exhaustive URL search, join through `url_cosharing_pairs`:

```sql
SELECT DISTINCT m.cluster_id, m.run_date
FROM url_cosharing_pairs p
JOIN url_cosharing_membership m
  ON p.date = m.run_date
  AND (p.account_a = m.did OR p.account_b = m.did)
WHERE has(p.shared_urls, '{url}')
  AND p.date >= today() - 7
```

This search is bounded by the pairs pipeline: URLs below the minimum-cosharers floor never generate pairs, and the 7-day TTL limits the window. Validate the join's result shape on your deployment before relying on it as exhaustive.

## MCP Tool Design Guidance

### Recommended Tool Surface

**`cosharing_clusters`** — Primary investigation entry point. Accepts optional filters:
- `did` — Find clusters containing this account
- `cluster_id` — Look up a specific cluster
- `date` — Filter to a specific date (default: yesterday)
- `min_members` — Minimum cluster size
- `limit` — Result cap (default: 20)

Returns: cluster metadata, metrics, evolution info, sample members and URLs.

**`cosharing_pairs`** — Drill into raw co-sharing pairs:
- `did` — Required. The account to look up pairs for.
- `date` — Filter to a specific date (default: yesterday)
- `min_weight` — Minimum co-share count
- `limit` — Result cap (default: 50)

Returns: paired accounts, weights, shared URLs.

**`cosharing_evolution`** — Track a cluster's history:
- `cluster_id` — Required. The cluster to trace.

Returns: timeline of evolution events, membership changes, predecessor/successor relationships.

### Query Safety

- Bind every user-controlled value (`did`, `url`, `date`, `cluster_id`) as a query parameter instead of interpolating strings. Sanitisation is a fallback, not the primary defense.
- DID sanitisation by stripping is destructive: `re.sub(r'[^a-z0-9:.]', '', did)` (the pattern the sidecar uses) can turn malformed input into a different-looking string. Validate the expected DID shape first, and reject inputs that do not match, before stripping.
- Table names are fixed constants, not user input.
- Set ClickHouse `max_execution_time` (120s) on all queries, and enforce the `limit` result caps at the tool boundary.
- `url_cosharing_pairs` and `url_cosharing_membership` have 7-day TTL — queries beyond that window will return no results. `url_cosharing_clusters` has no TTL.

### Response Formatting

When presenting cluster data to investigators:
- Lead with `cluster_id`, `member_count`, `evolution_type` as the cluster identity line
- Show `temporal_spread_hours` and `mean_posting_interval_seconds` together — tight temporal spread with regular intervals is a strong coordination signal
- `unique_urls` relative to `member_count` indicates content diversity — low diversity = likely coordinated
- For evolution: highlight `merge` and `split` events as they indicate network restructuring
- `sample_dids` and `sample_urls` are for quick triage — always note that they're samples, not exhaustive

## Skill Design Guidance

The skill should guide an investigator through the co-sharing data as part of a broader AT Protocol investigation. Key workflows:

1. **"Is this account part of a co-sharing cluster?"** — Start from a DID, check membership, show cluster context
2. **"What clusters are active today?"** — Overview of current clusters ranked by size or suspiciousness
3. **"Trace this cluster's history"** — Follow evolution events, show how membership changed
4. **"What URLs are being pushed?"** — From a cluster, enumerate the shared URLs for content analysis
5. **"Cross-reference with other signals"** — Cluster members can be fed into other MCP tools (e.g., `clickhouse_query` for rule hits, `ozone_label` for existing labels)

## Sidecar Configuration Reference

These environment variables control the sidecar's behaviour. Useful context for understanding thresholds when interpreting results:

| Variable | Default | Description |
|---|---|---|
| `URL_COSHARING_INTERVAL_SECONDS` | 3600 | Polling interval |
| `URL_COSHARING_RESOLUTION` | 0.05 | Leiden CPM resolution (lower = fewer, larger clusters) |
| `URL_COSHARING_MIN_EDGE_WEIGHT` | 2 | Minimum co-shares per pair to include in graph |
| `URL_COSHARING_MIN_CLUSTER_SIZE` | 3 | Minimum members to emit a cluster |
| `URL_COSHARING_MIN_COSHARERS` | 3 | Minimum accounts sharing a URL before it qualifies |
| `URL_COSHARING_JACCARD_THRESHOLD` | 0.5 | Minimum Jaccard for evolution matching |
| `URL_COSHARING_EVOLUTION_WINDOW_DAYS` | 7 | Lookback days for historical membership |

## Source Code Location

**These paths are historical.** They reflect the repository tree when this briefing was written. The sidecar now lives in the `sidecars/url_cosharing/` git submodule, and `docs/design-plans/` no longer exists in this repository. The list below is retained as a record of the layout the briefing assumed:

- `url_cosharing/src/url_cosharing/config.py` — configuration dataclasses
- `url_cosharing/src/url_cosharing/queries.py` — SQL query generators
- `url_cosharing/src/url_cosharing/analyzer.py` — core logic (graph, clustering, evolution)
- `url_cosharing/src/url_cosharing/db.py` — ClickHouse client wrapper
- `url_cosharing/src/url_cosharing/main.py` — orchestration loop
- `url_cosharing/tests/test_analyzer.py` — test suite
- `sidecars/clickhouse-init/05-url-cosharing.sql` — schema DDL and scheduled materialized view (moved to the sidecars repo)
- `docs/design-plans/2026-03-22-url-cosharing.md` — full design document

## Existing MCP Infrastructure

An existing MCP server (`skywatch-mcp`) was recorded with tools including `clickhouse_query`, `clickhouse_schema`, `content_similarity`, `domain_check`, `ip_lookup`, `ozone_label`, `url_expand`, and `whois_lookup`. It is not part of this repository, and its current location and availability were not verified. The co-sharing tools should follow the same patterns and conventions used by these existing tools. Check the MCP server source for registration patterns before implementing.
