# Statistical Analysis Sidecars: Methods and Rationale

This document describes the statistical methods behind a subset of the Osprey statistical sidecars — the four listed below. It assumes basic familiarity with probability distributions, hypothesis testing, and information theory. Where epidemiological or graph-theoretic analogies are useful, we use them.

**Scope.** The quote-post overdispersion and quote-post co-sharing sidecars are not described here. The [post-deploy calibration playbook](calibration.md) covers them operationally.

**Navigation.** [PDS signup anomaly](#pds-signup-anomaly-sidecar) · [URL overdispersion](#url-overdispersion-sidecar) · [Account entropy](#account-entropy-sidecar) · [Interpreting results](#interpreting-results) · [URL co-sharing graph](#url-co-sharing-graph-sidecar) · [Cross-sidecar limitations](#cross-sidecar-limitations). For validation queries, tuning levers, and troubleshooting, see the [calibration playbook](calibration.md). For URL co-sharing table schemas and query patterns, see the [MCP-tool briefing](llms-txt/url-cosharing-mcp-tool.md).

**Version note (unreconciled).** This guide has not been verified against the current sidecar implementation, which lives in the `sidecars/` git submodule outside this repository. Two known divergences:

- **Flagging semantics.** This guide describes raw p-value thresholding (URL overdispersion `is_anomaly` default 0.01). The calibration playbook describes Benjamini–Hochberg q-value decisions — the schema carries `volume_q_value`/`density_q_value` columns (`sidecars/clickhouse-init/03-url-overdispersion.sql`) and a `q_value` column for signup (`sidecars/clickhouse-init/02-signup-anomalies.sql`) — while the tracked `docker-compose.yaml` pins the 0.01 thresholds quoted here. Which semantics the deployed sidecars apply was not verified.
- **Account entropy signals.** The [account entropy section](#account-entropy-sidecar) describes two signals with raw-bit thresholds. The deployed schema also carries `cv_flag` and normalized entropy columns (`sidecars/clickhouse-init/04-account-entropy.sql`), and the calibration playbook documents a three-signal decision with normalized thresholds. See the note in that section.

## Overview

The sidecars described in this document address a common problem in social network moderation: distinguishing organic behaviour from coordinated or automated activity using only observable event data (post timestamps, URLs, account identifiers). Each sidecar operates on the same input — the `osprey_execution_results` table of processed AT Protocol events — and produces scored output rows in its own ClickHouse table.

The sidecars described in this document do not make moderation decisions. They produce scores and flags that investigators use as starting points.

| Sidecar | Signal | Method | Output |
|---------|--------|--------|--------|
| `signup_anomaly` | Anomalous PDS signup volume | Poisson p-values + dispersion diagnostics | Per-PDS anomaly scores |
| `url_overdispersion` | Coordinated domain sharing | Poisson + normal-approximation p-values | Per-domain anomaly scores |
| `account_entropy` | Automated posting patterns | Shannon entropy over temporal distributions | Per-account bot-likelihood scores |
| `url_cosharing` | Coordinated URL co-sharing | Pairwise co-sharing graph + Leiden community detection | Per-day account clusters |

---

## PDS Signup Anomaly Sidecar

### The problem

When a PDS host experiences a sudden influx of account registrations, it may indicate coordinated account creation — bot networks provisioning identities, spam operations seeding accounts, or abuse campaigns staging for later activity. The question is: given a PDS host's historical signup rate, is the observed count in this time window statistically surprising?

This is the same epidemiological outbreak detection model used by the URL overdispersion sidecar, applied to a different event type: identity creation instead of content sharing.

### Anomaly detection (Poisson model)

Signup counts per PDS host per time bucket are modelled as a Poisson process. Under organic conditions, new account registrations arrive independently at a roughly constant rate. Coordinated account creation violates this — it produces bursts that exceed the expected rate.

The test statistic is a Poisson survival function:

```
P(X >= observed | lambda = expected_rate)
```

Where `expected_rate` is the host's rolling mean signup count over the preceding N days (default 7). A very small p-value means "this many signups would be extremely unlikely under normal conditions."

This is a one-tailed test — only excess volume is flagged.

**Anomaly flagging.** A host is flagged when:

```
is_anomaly = 1  if  p_value < threshold  AND  observed_count > 0
```

The `observed_count > 0` guard prevents flagging hosts with zero signups regardless of p-value (a degenerate case where the survival function can produce small values).

**Threshold tightening for population baselines.** When a host uses a population fallback baseline (insufficient entity history), the daily threshold is used for both daily and hourly granularities. This is conservative — the blunter baseline warrants a stricter threshold.

### Baseline selection

The sidecar uses a two-tier baseline strategy:

**Entity baseline (preferred).** If a PDS host has at least `cold_start_min_days` (default 3) days of data in the rolling window, its own rolling mean signup count is used as the expected rate. This is the host's own historical norm.

**Population baseline (fallback).** New or rarely-seen PDS hosts lack sufficient entity history. For these, the sidecar falls back to the population median — the median rolling mean across all PDS hosts with sufficient history in the current time bucket. Using the median rather than the mean makes this robust to outlier hosts with very high signup volumes.

**Zero baseline.** If both entity and population baselines are unavailable, the host receives `p_value = 1.0` and `is_anomaly = 0`.

### Dispersion diagnostics

The Poisson model assumes that variance equals the mean. When this assumption is violated (overdispersion), the model may underperform — either missing real anomalies because high variance makes spikes look unsurprising, or false-flagging because the model assumes tighter spread than reality.

The sidecar computes three diagnostic metrics to quantify this assumption:

**1. Rolling variance**

The population variance of signup counts over the rolling window, computed via ClickHouse's `varPop()` window function:

```
Var(X) = (1/N) * Σ(xi - x̄)²
```

This is the raw measure of spread in the host's signup history. Compared directly against the rolling mean, it reveals whether the Poisson equidispersion assumption holds.

**2. Dispersion index (per-entity)**

The ratio of variance to mean, also known as the index of dispersion or variance-to-mean ratio (VMR):

```
D = Var(X) / E[X]
```

Interpretation:
- D ≈ 1: signup pattern is consistent with Poisson (variance equals mean). The model fits.
- D > 1: overdispersed. Signups are burstier or more variable than Poisson predicts. The higher the value, the worse the Poisson fit.
- D < 1: underdispersed. Signups are more regular than random chance — potentially indicating scheduled or automated account creation.

**Mean guard.** The dispersion index is set to NULL when the rolling mean is below 1.0. At very low means, the variance-to-mean ratio is dominated by noise and produces unreliable values.

**NaN guard.** The `varPop()` function returns NaN for single-element windows (cannot compute variance from one observation). These are coerced to NULL via `ifNotFinite()`.

**3. Population dispersion index (median fallback)**

For cold-start hosts without enough history to compute their own dispersion index, the sidecar provides a population-level fallback: the median dispersion index across all entity-qualified hosts in the current time bucket.

```
D_pop = median(D_i)    for all hosts i where D_i is not NULL
                        and baseline_days_available >= cold_start_min_days
```

Using the median rather than a weighted mean makes this robust to outlier hosts. A small number of heavily overdispersed PDS hosts (dispersion indices of 40-300+) would otherwise dominate a mean-based pooled estimate, producing an unreasonably high fallback value.

**Dispersion resolution.** The final `dispersion_index` written to the output table follows the same fallback chain as the baseline:

1. If the host has sufficient history AND a non-NULL entity dispersion index → use entity value
2. Else if the population dispersion index is available → use population value
3. Else → NULL

### Temporal resolution

Each analysis cycle produces results at two granularities:

- **Daily** — `toDate(timestamp)` bucketing. Larger sample sizes, more stable baselines and dispersion estimates.
- **Hourly** — `toStartOfHour(timestamp)` bucketing. Captures burst signup patterns. Window sizes scale accordingly (7-day baseline = 168 hourly windows).

### Reading the output

Each row in `pds_signup_anomalies` represents one PDS host scored in one time bucket.

| Column | What it means |
|--------|--------------|
| `pds_host` | The PDS hostname being evaluated |
| `granularity` | `daily` or `hourly` |
| `observed_count` | Number of new account registrations in this time bucket |
| `expected_lambda` | The baseline signup rate used for the Poisson test. Either entity rolling mean or population median. |
| `p_value` | "How surprised should we be by this signup count?" Poisson survival function against baseline. 0.0 = extremely unusual. 1.0 = normal. |
| `is_anomaly` | 1 if p-value is below threshold AND observed_count > 0 |
| `baseline_source` | `entity` (host's own history, more reliable) or `population` (median across all hosts, blunter) |
| `baseline_days_available` | How many days of history informed the baseline. More = more reliable. |
| `rolling_mean` | The host's raw rolling mean signup count. NULL for hosts without enough window data. |
| `rolling_variance` | The host's rolling variance. Compare against `rolling_mean` to assess Poisson fit. |
| `dispersion_index` | Variance-to-mean ratio after fallback resolution. >1 = overdispersed, ~1 = Poisson, <1 = underdispersed. |
| `sample_dids` | Up to 5 account DIDs that signed up at this host (for quick investigation) |

### Interpreting dispersion diagnostics

The dispersion columns do not affect anomaly scoring. They are diagnostic telemetry — they tell you whether the Poisson model is the right tool for each host, and provide the quantitative evidence needed to justify a model change (e.g., negative binomial) if overdispersion is systematic.

**Quick reference:**

| Dispersion index | Interpretation | Implication for Poisson model |
|-----------------|----------------|-------------------------------|
| 0.0 - 0.5 | Underdispersed — suspiciously regular signups | Model overpredicts variance. May miss truly anomalous regularity. Investigate for scheduled account creation. |
| 0.5 - 1.5 | Near-Poisson — consistent with random arrivals | Model fits well. Anomaly scores are reliable. |
| 1.5 - 5.0 | Mildly overdispersed — some burstiness | Model is adequate but may occasionally underperform. |
| 5.0 - 20.0 | Moderately overdispersed | Model assumptions are strained. Consider negative binomial if this range produces false positives/negatives. |
| 20.0+ | Heavily overdispersed — extreme burst patterns | Poisson model is a poor fit. These hosts likely need a different statistical treatment. |

**When to consider switching to negative binomial.** If a significant proportion of entity-qualified hosts consistently show dispersion indices above 5, and you observe false positives or missed detections in that range, a negative binomial model would better account for the excess variance. The rolling variance and mean collected here provide the parameters needed for that transition:

```
NB variance = μ + μ²/r
r = μ² / (Var(X) - μ)     when Var(X) > μ
```

Until that evidence accumulates, the Poisson model with dispersion diagnostics provides both detection and the data to evaluate its own fitness.

---

## URL Overdispersion Sidecar

### The problem

When a domain is being promoted by a coordinated campaign, its sharing pattern deviates from what independent organic activity would produce. The question is: given a domain's baseline sharing rate, is the observed volume or sharer composition in this time window statistically surprising?

This is structurally identical to outbreak detection in epidemiology. A disease has a background incidence rate; a cluster that significantly exceeds that rate triggers investigation. Here, the "disease" is sharing a particular domain, the "population" is Bluesky users, and the "outbreak" is a coordinated campaign.

### Two independent signals

The sidecar computes two signals for each domain in each time bucket. The two tests are combined as a disjunction — either signal alone can flag a domain as anomalous — because they capture different coordination patterns:

**1. Volume anomaly (Poisson model)**

The count of total shares for a domain in a time bucket is modelled as a Poisson process. Under organic conditions, shares arrive independently at a roughly constant rate (the domain's rolling mean). Coordinated sharing violates this — it produces overdispersion, where the observed count far exceeds the expected rate.

The test statistic is a Poisson survival function:

```
P(X >= observed | lambda = expected_rate)
```

Where `expected_rate` is the domain's rolling mean share count over the preceding N days. A very small p-value means "this many shares would be extremely unlikely under normal conditions."

This is a one-tailed test. We only care about excess volume, not deficit.

**2. Sharer density anomaly (normal approximation)**

Sharer density is the ratio of unique accounts to total shares for a domain:

```
density = unique_sharers / total_shares
```

Organic sharing of popular content tends to involve some accounts sharing multiple times (bookmarking, resharing, discussing). Coordinated campaigns, by contrast, often involve many accounts each sharing once — producing unusually high sharer density.

This ratio is modelled as a binomial proportion (each share is a Bernoulli trial: unique sharer or repeat). The standard error is:

```
SE = sqrt(p_expected * (1 - p_expected) / n)
```

Where `p_expected` is the baseline density and `n` is the number of observations. The z-score `(observed - expected) / SE` is evaluated against a standard normal survival function.

Again, one-tailed: we only care about excess density.

This is a normal approximation to a binomial proportion, and it degrades for buckets with very few shares. Treat density p-values for small buckets as indicative rather than precise.

**Why two signals?** Volume alone catches brute-force campaigns (lots of shares from lots of accounts). Density alone catches subtler campaigns where absolute volume isn't remarkable but the pattern of unique-account-per-share is. A domain flagged by either signal warrants investigation.

### Baseline selection

A meaningful p-value requires a meaningful expected rate. The sidecar uses a two-tier baseline strategy borrowed from epidemiological surveillance:

**Entity baseline (preferred).** If a domain has been observed for at least `cold_start_min_days` (default 3), the rolling mean of its own historical share volume and density over the preceding `baseline_days` window (default 14) is used. This is analogous to using a location's own historical disease incidence rather than a national average.

**Population baseline (fallback).** New or rarely-seen domains lack sufficient entity history. For these, the sidecar falls back to the population median — the median rolling mean across all domains in the current bucket. This is the epidemiological equivalent of using the national average incidence rate when a new jurisdiction starts reporting.

**Zero baseline.** If both entity and population baselines are unavailable (truly novel domain, no population data), the domain receives `p_value = 1.0` and `is_anomaly = 0`. This is conservative by design — we don't flag what we can't contextualize.

### Temporal resolution

Each analysis cycle produces results at two granularities:

- **Daily** — `toDate(timestamp)` bucketing. Captures multi-day campaign patterns, larger sample sizes, more stable baselines.
- **Hourly** — `toStartOfHour(timestamp)` bucketing. Captures burst campaigns that might wash out in daily aggregation. Window sizes scale accordingly (14-day baseline = 336 hourly windows).

### Minimum sharer threshold

Domains with fewer than `min_sharers` (default 3) unique sharers in a bucket are excluded entirely. This prevents statistical noise from rarely-shared domains dominating output and keeps the focus on domains with enough activity to be meaningfully evaluated.

### Watchlist enrichment

An optional comma-separated list of domains can be provided via configuration. Domains on the watchlist receive `on_watchlist = 1` in the output, enabling investigators to filter for pre-identified domains of interest. The watchlist does not affect scoring — it is metadata only.

---

## Account Entropy Sidecar

### The problem

Automated accounts (bots, botnets, coordinated actors using scheduling tools) produce posting patterns with characteristic temporal signatures. A human posts irregularly — more during waking hours, less at night, with variable gaps between posts driven by when they have something to say. A bot posts with mechanical regularity.

The question is: does this account's posting pattern look more like a human or a machine?

### Shannon entropy as a behavioural measure

Shannon entropy, borrowed from information theory, measures the unpredictability (or "surprise") in a probability distribution:

```
H = -Σ p(x) * log2(p(x))    for each bin where p(x) > 0
```

Measured in bits. Key properties:

- **Maximum entropy** = `log2(N)` where N is the number of bins. Achieved when the distribution is perfectly uniform — every bin equally likely.
- **Zero entropy** = all probability mass in one bin. Completely predictable.

For our purposes: high entropy in a temporal distribution means "this account posts uniformly across all time slots" which is a machine signature. Low entropy means "this account concentrates posting in specific time slots" which is more human.

### Two entropy signals

The sidecar computes entropy over two independent temporal dimensions for each account:

**1. Hourly distribution entropy**

Each post is assigned to one of 24 bins (hour 0 through hour 23, UTC). The resulting histogram is the account's hour-of-day posting distribution.

- A human who posts primarily in the evening (their time zone) might have most mass in 3-4 hourly bins. Entropy ≈ 1.5-2.5 bits.
- A bot posting uniformly around the clock has roughly equal mass in all 24 bins. Entropy approaches `log2(24) ≈ 4.585` bits.

**Flag threshold:** `hourly_entropy >= 3.9` (default). HIGH entropy = bot-like.

The threshold of 3.9 bits corresponds to a distribution spread across roughly 15+ hours with near-uniform probability — plausible for a human who's extremely active but increasingly characteristic of automation.

**2. Inter-post interval entropy**

The gaps between consecutive posts are computed from ordered timestamps, then binned into configurable intervals:

| Bin | Range |
|-----|-------|
| 0 | < 1 minute |
| 1 | 1-5 minutes |
| 2 | 5-15 minutes |
| 3 | 15 minutes - 1 hour |
| 4 | 1-4 hours |
| 5 | 4-24 hours |
| 6 | > 24 hours |

A human's inter-post gaps are noisy — scattered across multiple bins reflecting the unpredictable rhythm of organic activity. A bot posting every 60 seconds concentrates all gaps in a single bin.

- A human with varied activity patterns: entropy ≈ 2.0-2.8 bits (7 bins, max = log2(7) ≈ 2.81).
- A bot with regular intervals: entropy ≈ 0.0-1.0 bits.

**Flag threshold:** `interval_entropy <= 1.5` (default). LOW entropy = bot-like.

Note the inverted direction compared to hourly entropy. This is because the signal semantics differ:
- Hourly: uniformity (high entropy) is the anomaly
- Interval: regularity (low entropy) is the anomaly

The sidecar also outputs `mean_interval_seconds` and `stddev_interval_seconds` for each account, providing investigators with additional context beyond the entropy score.

### Conjunction logic

The `is_bot_like` flag is set to 1 **only when both signals independently cross their thresholds:**

```
is_bot_like = (hourly_flag AND interval_flag)
```

> **Version note (unreconciled).** The deployed schema (`sidecars/clickhouse-init/04-account-entropy.sql`) also carries `cv_flag` and normalized entropy columns, and the calibration playbook describes the decision as `hourly_flag AND (interval_flag OR cv_flag)` with normalized thresholds. The tracked `docker-compose.yaml` pins the raw-bit thresholds quoted here (`ACCOUNT_ENTROPY_HOURLY_THRESHOLD=3.9`, `ACCOUNT_ENTROPY_INTERVAL_THRESHOLD=1.5`). The conjunction actually computed by the sidecar was not verified — the implementation is a git submodule, out of scope for this repository.

This conjunction requirement substantially reduces false positives. Each signal alone has characteristic failure modes:

- **Hourly entropy alone** would flag shift workers, insomniacs, and users in unusual time zones who legitimately post across many hours.
- **Interval entropy alone** would flag humans who happen to post in bursts during a specific activity (e.g., live-tweeting an event at regular intervals).

Requiring both signals means the account must post uniformly across hours AND with regular inter-post spacing — a combination that is extremely rare in organic behaviour but characteristic of scheduling tools and automation frameworks.

### Edge cases

**All posts in one hour.** An account that posts 50 times in hour 14 and nowhere else gets `hourly_entropy = 0.0` and `hourly_flag = 0`. This is correct — concentrated posting is the opposite of the uniform-across-hours bot signature, regardless of what the interval signal shows.

**Insufficient posts.** Accounts below `min_posts` (default 10) are excluded entirely. Entropy estimates from small samples are unreliable, and the computational cost of scoring low-activity accounts outweighs the signal value.

---

## Interpreting Results

The sidecars described in this document do not produce definitive verdicts. The outputs are screening tools — they identify accounts and domains that warrant human review.

### URL Overdispersion: Reading the Output

Each row in `url_overdispersion_results` represents one domain scored in one time bucket. Here's what each column tells you:

| Column | What it means |
|--------|--------------|
| `domain` | The URL domain being shared in posts |
| `granularity` | `daily` (all shares today) or `hourly` (shares this hour). Daily has larger sample sizes; hourly catches bursts. |
| `total_shares` | How many times this domain appeared in posts. One post with a link = one share. Same person posting it 5 times = 5 shares. |
| `unique_sharers` | How many distinct accounts shared it |
| `sharer_density` | `unique_sharers / total_shares` — how distributed is the sharing? Near 1.0 = many people each posting once. Near 0.0 = a few accounts posting repeatedly. |
| `volume_p_value` | "How surprised should we be by this share count, given what we normally see?" Poisson test against rolling baseline. 0.0 = extremely unusual volume. 1.0 = normal. |
| `density_p_value` | Same idea, but for the sharer density ratio. "Is the ratio of unique sharers to total shares unusual?" 0.0 = very unusual composition. 1.0 = normal. |
| `is_anomaly` | 1 if EITHER p-value is below threshold (default 0.01). Either signal alone can flag a domain. |
| `baseline_source` | Where the "expected" value came from. `entity` = this domain's own 14-day rolling average (more reliable). `population` = median across all domains (used for new/rare domains, blunter instrument). |
| `on_watchlist` | 1 if the domain is in your configured watchlist. Metadata only — doesn't affect scoring. |
| `sample_dids` | Up to 5 account DIDs that shared this domain (for quick investigation) |
| `sample_urls` | Up to 5 actual URLs shared (for quick investigation) |

Think of `volume_p_value` like disease outbreak detection: if a hospital normally sees 5 flu cases per day and today sees 50, the p-value would be vanishingly small.

#### Worked examples

**Spam pattern — gettr.com**: 532 shares, 3 unique sharers, density 0.006. Three accounts posted gettr links ~177 times each in one day. Volume p-value = 0 (way above entity baseline), density p-value = 1.0 (low density is not anomalous — the density test only flags unusually HIGH density). Flagged on volume alone. This is textbook link spam.

**Coordination pattern — akasitrpg.com**: 564 shares, 272 unique sharers, density 0.482, population baseline. 272 different accounts suddenly sharing a domain with no established history. Both volume AND density p-values = 0 — unusual volume AND unusual sharer composition. This is the coordination pattern the sidecar is designed to catch: many accounts sharing a new domain simultaneously. Could be a campaign; could be organic virality. Needs a human look.

**Viral content — bleedingcool.com**: 184 shares, 90 sharers, density 0.489, entity baseline. Volume p = 0 but density p = 0.38 (within normal range). Flagged on volume alone. The site has a normal sharer composition — it's just having an unusually big day. Probably a story went viral. The entity baseline context is key: this domain has history, the sharing pattern is normal, just the volume spiked.

**Noisy signal — bit.ly** (hourly): 783 shares, 87 sharers, density 0.111. Link shortener, low density (accounts sharing many different bit.ly links). Hourly burst above baseline. This is a known noisy signal for URL shorteners — consider adding shortener domains to an exclusion list or filtering them in downstream analysis.

#### The mental model

| | High volume (unusual) | Normal volume |
|---|---|---|
| **High density** (many unique sharers) | Coordinated campaign | Not flagged |
| **Low density** (few accounts, many posts) | Spam / botnet | Not flagged |

The sidecar flags both patterns. The `baseline_source` tells you how much to trust the expected value, and the raw p-values let you rank severity.

### Account Entropy: Reading the Output

Each row in `account_entropy_results` represents one account scored over its analysis window (default 7 days).

| Column | What it means |
|--------|--------------|
| `user_id` | The account's DID |
| `post_count` | Number of posts in the analysis window |
| `hourly_entropy` | Shannon entropy of hour-of-day posting distribution (0 to ~4.585 bits). Higher = more uniform across hours. |
| `interval_entropy` | Shannon entropy of inter-post gap distribution (0 to ~2.81 bits). Lower = more regular spacing. |
| `hourly_flag` | 1 if `hourly_entropy >= 3.9` (posting uniformly across hours — bot signal) |
| `interval_flag` | 1 if `interval_entropy <= 1.5` (posting at regular intervals — bot signal) |
| `is_bot_like` | 1 only when BOTH `hourly_flag` AND `interval_flag` are set. Conjunction reduces false positives. |
| `mean_interval_seconds` | Average gap between posts. Provides context — a mean of 60s is very different from 3600s. |
| `stddev_interval_seconds` | Standard deviation of gaps. Low stddev relative to mean = metronomic regularity. |
| `sample_rkeys` | Up to 5 post record keys for quick spot-checking |

The `is_bot_like` flag is the headline, but the raw entropy values and interval statistics provide context. An account with `hourly_entropy = 4.5` and `interval_entropy = 0.3` is strongly suggestive of automation — still a screening signal, not a verdict. An account near the thresholds on both dimensions warrants a closer look at the sample posts before drawing conclusions.

---

## URL Co-Sharing Graph Sidecar

### The problem

Coordinated inauthentic behaviour often manifests as groups of accounts sharing the same URLs on the same day. Individually, each account might look normal — posting links, engaging with content. But when a cluster of accounts converges on the same set of URLs in the same time window, the probability that this happened organically drops rapidly. The question is: which groups of accounts are sharing the same content, and are those groups stable across days?

This is a graph clustering problem. Accounts are nodes, shared URLs create edges, and densely-connected subgraphs reveal coordination structures that are invisible when looking at individual accounts in isolation.

### Two-stage pipeline

The system splits the work across two layers, each playing to its strengths:

**Stage 1 — Pair generation (ClickHouse scheduled query)**

A daily scheduled query reads `osprey_execution_results`, explodes `FacetLinkList` (the list of URLs in each post's rich-text facets) via `arrayJoin`, groups by `(url, date)`, filters to URLs shared by at least `min_cosharers` accounts (default 3), and generates all pairwise combinations of accounts that co-shared each URL. The results are written to `url_cosharing_pairs` with edge weights representing the number of URLs each account pair co-shared on that day.

This step is O(n²) in the number of accounts sharing each URL. ClickHouse handles this far more efficiently than Python, and the pairs table is independently valuable for investigation queries.

**Stage 2 — Clustering (Python sidecar)**

The Python sidecar reads yesterday's pairs and builds an undirected weighted graph using igraph. It then runs Leiden community detection, computes per-cluster metrics, tracks how clusters evolve across days, and writes results to ClickHouse.

### Graph construction

The co-sharing graph is an undirected weighted graph where:

- **Nodes** are accounts (identified by DID)
- **Edges** connect two accounts that co-shared at least one URL on the same day
- **Edge weight** is the number of URLs the pair co-shared

Edges with weight below `min_edge_weight` (default 2) are filtered out before graph construction. This eliminates noise from coincidental single-URL overlaps — two accounts sharing one popular link is unremarkable; two accounts sharing two or more of the same links starts to look coordinated.

### Leiden community detection

The sidecar applies the Leiden algorithm via the `leidenalg` library using the Constant Potts Model (CPM) objective function. Leiden is a refinement of the older Louvain method that guarantees connected communities and produces higher-quality partitions.

**CPM resolution parameter.** The `resolution` parameter (default 0.05) controls cluster granularity:

- Higher resolution → more, smaller clusters (finer-grained detection)
- Lower resolution → fewer, larger clusters (coarser grouping)

The resolution is logged per cluster row to support retrospective analysis when tuning. Finding the right resolution is empirical — it depends on the density and structure of coordination in your specific network.

**Minimum cluster size.** Clusters with fewer than `min_cluster_size` members (default 3) are dropped. Two-account clusters are too small to represent meaningful coordination and generate excessive noise.

### Per-cluster metrics

Each detected cluster is annotated with structural and temporal metrics:

| Metric | What it measures |
|--------|-----------------|
| `member_count` | Number of accounts in the cluster |
| `total_edges` | Number of co-sharing relationships within the cluster |
| `total_weight` | Sum of all edge weights (total co-shared URL count across all pairs) |
| `unique_urls` | Number of distinct URLs shared by accounts in this cluster |
| `temporal_spread_hours` | Time span between the earliest and latest post by any cluster member on this day |
| `mean_posting_interval_seconds` | Average gap between consecutive posts (across all members, sorted chronologically) |

**Temporal metrics** are computed from actual post timestamps in `osprey_execution_results`, not from the pairs table. A cluster where all members posted within a 2-hour window with 30-second intervals looks very different from one spread across 18 hours with hour-long gaps — even if both have identical graph structure.

### Cluster evolution tracking

Clusters are not isolated daily snapshots. Coordinated campaigns persist across days, and tracking how clusters evolve is critical for distinguishing a one-day coincidence from an ongoing operation.

**Jaccard similarity.** On each run, the sidecar compares current clusters against the previous day's membership using the Jaccard index:

```
J(A, B) = |A ∩ B| / |A ∪ B|
```

Where A and B are the account membership sets of two clusters. A Jaccard score of 1.0 means identical membership; 0.0 means no overlap.

**Evolution classification.** Each current cluster is classified into one of five event types based on its Jaccard matches against previous clusters:

| Event type | Condition | Meaning |
|-----------|-----------|---------|
| `birth` | No previous cluster exceeds `jaccard_threshold` (default 0.5) | New cluster, first appearance |
| `continuation` | Single previous cluster matches above threshold, 1:1 mapping | Same cluster, persisting across days |
| `merge` | Multiple previous clusters match above threshold | Several groups coalesced into one |
| `split` | One previous cluster matches, but that previous cluster also matches other current clusters | A group fragmented into pieces |
| `death` | Previous cluster has no current match above threshold | Cluster disbanded |

**Stable cluster IDs.** Birth events receive a new ID in `YYYY-MM-DD-NNNN` format (birth date + sequence number). Continuation events inherit the predecessor's ID, allowing a cluster to be tracked across its entire lifespan. Merge and split events receive new IDs with references to their predecessors.

### Reading the output

**`url_cosharing_clusters`** — one row per cluster per day:

| Column | What it means |
|--------|--------------|
| `run_date` | The day this cluster was detected |
| `cluster_id` | Stable identifier. The date prefix is the cluster's birth date, not today's date (unless it's a birth event). |
| `member_count` | How many accounts are in this cluster |
| `total_edges` | How densely connected the cluster is (more edges = tighter coordination) |
| `total_weight` | Total co-shared URLs across all account pairs. Higher = more content overlap. |
| `unique_urls` | How many distinct URLs the cluster is promoting |
| `temporal_spread_hours` | Activity window. A tight spread (e.g., 2 hours) suggests synchronized posting. |
| `mean_posting_interval_seconds` | Average gap between posts. Low values suggest rapid-fire coordinated activity. |
| `sample_dids` | Up to 10 account DIDs for quick investigation |
| `sample_urls` | Up to 10 URLs being shared for quick investigation |
| `resolution_parameter` | The CPM resolution used for this clustering run |
| `evolution_type` | How this cluster relates to yesterday's clusters (birth/continuation/merge/split/death) |
| `predecessor_cluster_ids` | Which previous cluster(s) this evolved from |
| `jaccard_score` | Membership overlap with best-matching predecessor. Higher = more stable. |

**`url_cosharing_membership`** — one row per account per cluster per day (TTL 7 days):

| Column | What it means |
|--------|--------------|
| `run_date` | The day |
| `cluster_id` | Which cluster this account belongs to |
| `did` | The account DID |

This table enables historical membership lookups for evolution tracking and investigation queries ("which clusters has this account appeared in over the past week?").

**`url_cosharing_pairs`** — one row per account pair per day (TTL 7 days):

| Column | What it means |
|--------|--------------|
| `date` | Calendar day |
| `account_a`, `account_b` | The two accounts that co-shared URLs |
| `weight` | Number of URLs they co-shared on this day |
| `shared_urls` | The specific URLs they co-shared |

This table is independently queryable for investigations — you don't need the sidecar to explore co-sharing patterns.

### Interpreting clusters

**Cluster density.** `total_weight / (member_count * (member_count - 1) / 2)` gives the average edge weight — how many URLs each pair in the cluster co-shared on average. Higher density means tighter coordination.

**Temporal signature.** A cluster with `temporal_spread_hours < 4` and `mean_posting_interval_seconds < 60` is posting the same URLs in a tight burst. A cluster with `temporal_spread_hours > 16` but consistent daily continuation is a slower-burn campaign.

**Evolution patterns to watch:**
- **Long-lived continuations** (same cluster_id appearing for 5+ days) with stable Jaccard scores indicate persistent coordinated groups
- **Repeated births at similar sizes** may indicate a rotating campaign that reconstitutes with fresh accounts
- **Merges** can indicate previously independent groups coordinating
- **Splits** may indicate a group fragmenting after detection or shifting tactics

### Limitations

- **URL-only signal.** The sidecar detects co-sharing of links, not coordination via text, images, or other content types. Campaigns that avoid URLs are invisible to this approach.
- **Daily resolution.** Pair generation runs daily. Intra-day campaigns that start and stop within hours will still be detected, but the pairs capture the full day's co-sharing — they don't isolate burst windows.
- **Resolution sensitivity.** CPM resolution is the most impactful parameter. Too low and distinct campaigns merge into one cluster; too high and a single campaign fragments. The default (0.05) is a starting point.
- **Coincidental co-sharing.** Viral content causes many accounts to organically share the same URLs. The `min_edge_weight` filter (requiring at least 2 co-shared URLs) helps, but clusters around viral events still occur. The temporal metrics and evolution tracking provide the context to distinguish coordination from virality.

---

## Cross-Sidecar Limitations

### Limitations

- **Scoring only.** These sidecars flag; they don't label or take action. Integration with Ozone labelling and rule triggers is a separate concern.
- **No content analysis.** The signals are purely temporal and structural. A domain could be anomalous for benign reasons (viral news event). An account could post mechanically for benign reasons (RSS bridge, accessibility tool).
- **Baseline sensitivity.** New domains and new accounts lack entity baselines. Population fallbacks are blunter instruments. Results during cold-start periods should be interpreted with extra caution.
- **Configuration dependence.** Default thresholds are starting points, not gospel. They should be tuned based on observed false positive / false negative rates in your specific deployment.
