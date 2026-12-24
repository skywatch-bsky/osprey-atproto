# Changelog

All notable changes to Osprey for AT Protocol are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this
project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

Osprey for AT Protocol is a fork of [ROOST's Osprey](https://github.com/roostorg/osprey).
The fork imported upstream `main` on 2026-12-01, after the upstream `1.2.1` release
(2026-10-21). The entries below record the work of this fork since that import; upstream
changes continue in the
[upstream changelog](https://github.com/roostorg/osprey/blob/main/CHANGELOG.md).

## [Unreleased]

### Changed

- The async worker's Kafka input polls one record per batch by default, and two
  validated operator controls — `OSPREY_KAFKA_MAX_POLL_INTERVAL_MS` (default
  `300000`) and `OSPREY_KAFKA_MAX_RECORDS` (default `1`) — are forwarded to the
  Kafka consumer and wired through the tracked Compose example and
  `.env.example`

### Fixed

- The async worker keeps running when Kafka rejects a post-batch offset commit
  after a group rebalance: the rejection is logged and the poll loop continues
  instead of crashing the worker (OSP-18)

## [0.1.0] - 2026-12-23

First public release of the fork: the ROOST Osprey rules engine adapted to the asyncio
worker runtime and AT Protocol services, shipped with the public default deployment, the
example ruleset, and the mdBook documentation site.

### Added

- Generic classifier backends for the `ClassifierScore` UDF. Rulesets declare classifiers
  in `config/classifiers.yaml`: local backends run PyTorch/transformers checkpoints, and
  remote backends speak `http`, `systemone`, and OpenAI-compatible `llm` chat completions
  ([#10](https://github.com/skywatch-bsky/osprey-atproto/issues/10),
  [#16](https://github.com/skywatch-bsky/osprey-atproto/pull/16))
- Protobuf codegen freshness guard: a `proto-codegen-fresh` pre-commit hook and contract
  tests assert the committed `osprey-rpc` bindings byte-match the `./gen-protos.sh` output
  and pin the kept proto inventory
  ([#15](https://github.com/skywatch-bsky/osprey-atproto/issues/15),
  [#17](https://github.com/skywatch-bsky/osprey-atproto/pull/17))
- `osprey-rpc` packaging: declared runtime dependencies (`protobuf>=6.31.1,<7`,
  `grpcio>=1.75.1,<2`) and an explicit setuptools build backend
  ([#15](https://github.com/skywatch-bsky/osprey-atproto/issues/15))
- Public issue intake: GitHub issue forms, a `SECURITY.md` reporting route, a support docs
  page, and a bridge that mirrors community feedback into the Jira OSPFB project
  ([52b199e](https://github.com/skywatch-bsky/osprey-atproto/commit/52b199e))
- Public-release contract tests covering the compose-secret boundary, tracked Compose
  input validation, the example-rules fixtures, protobuf codegen freshness and inventory,
  `osprey-rpc` packaging, and dependency pin alignment
  ([de61133](https://github.com/skywatch-bsky/osprey-atproto/commit/de61133))
- mdBook documentation site published to GitHub Pages
  ([754db1e](https://github.com/skywatch-bsky/osprey-atproto/commit/754db1e))
- Public default deployment: tracked `docker-compose.yaml.example` and
  `docker-compose.test.yaml` carry no literal credentials, the worker image installs
  `osprey-rpc` from its src layout, and operator topology stays in a gitignored override
  ([8464b6b](https://github.com/skywatch-bsky/osprey-atproto/commit/8464b6b))

### Changed

- ClickHouse upgraded to the 26.8 LTS
  ([#9](https://github.com/skywatch-bsky/osprey-atproto/issues/9),
  [#13](https://github.com/skywatch-bsky/osprey-atproto/pull/13))
- Label read trust resolves its fallback source from configuration and fails closed; the
  emitting labeler is the only fallback read source
  ([#19](https://github.com/skywatch-bsky/osprey-atproto/pull/19))
- Classifier backends hardened: bounded deadlines with circuit-breaker recovery, transport
  lifecycle and concurrency fixes, rejection of explicit empty score kinds, and narrower
  configuration and backend value validation
  ([#16](https://github.com/skywatch-bsky/osprey-atproto/pull/16))
- Compose example: worker replicas raised to 12, plus example fixes
  ([e6417a9](https://github.com/skywatch-bsky/osprey-atproto/commit/e6417a9),
  [f29a11c](https://github.com/skywatch-bsky/osprey-atproto/commit/f29a11c),
  [bf36ff5](https://github.com/skywatch-bsky/osprey-atproto/commit/bf36ff5))
- Documentation reconciled with the fork's pruned RPC surface, restructured in a prose
  pass, rebuilt as an mdBook site, and re-pointed at the coding agent setup guide
  ([#12](https://github.com/skywatch-bsky/osprey-atproto/pull/12),
  [2478e4b](https://github.com/skywatch-bsky/osprey-atproto/commit/2478e4b),
  [754db1e](https://github.com/skywatch-bsky/osprey-atproto/commit/754db1e),
  [57c0107](https://github.com/skywatch-bsky/osprey-atproto/commit/57c0107))
- Tooling housekeeping: tightened Ruff rule selection (`UP`, `RUF`, `SIM`, `TCH`, `PERF`),
  `ty check` clean on `main`, comment-truth sweep with single-source `LabelConnotation`
  and FCIS headers, redundant-comment sweeps, hardened runtime checks, and formatting
  ([2abd9b0](https://github.com/skywatch-bsky/osprey-atproto/commit/2abd9b0),
  [b1c3234](https://github.com/skywatch-bsky/osprey-atproto/commit/b1c3234),
  [#30](https://github.com/skywatch-bsky/osprey-atproto/pull/30),
  [667e58e](https://github.com/skywatch-bsky/osprey-atproto/commit/667e58e))

### Fixed

- Multi-DID label reads from environment arrays restored: `LABEL_VALUE_SOURCE_DIDS` stays
  aligned with `labelers.yaml`
  ([#18](https://github.com/skywatch-bsky/osprey-atproto/pull/18))
- Comment normalization in the Jira feedback bridge
  ([0758d6e](https://github.com/skywatch-bsky/osprey-atproto/commit/0758d6e))
- The proto codegen checker cleans up its generation temp directory
  ([4ac05de](https://github.com/skywatch-bsky/osprey-atproto/commit/4ac05de))

### Removed

- The unused coordinator and the private rules submodule
  ([#8](https://github.com/skywatch-bsky/osprey-atproto/issues/8),
  [#11](https://github.com/skywatch-bsky/osprey-atproto/pull/11))
- Druid query support; the query AST is ClickHouse-only
  ([#25](https://github.com/skywatch-bsky/osprey-atproto/issues/25),
  [#28](https://github.com/skywatch-bsky/osprey-atproto/pull/28),
  [81b154e](https://github.com/skywatch-bsky/osprey-atproto/commit/81b154e))
- Unused compatibility code and exporter wiring: `demo.sh`, the async event publisher, the
  execution visualizer, and data exporters
  ([a09a89a](https://github.com/skywatch-bsky/osprey-atproto/commit/a09a89a))
- Unused dependency pins
  ([#29](https://github.com/skywatch-bsky/osprey-atproto/pull/29))
- Sidecar ClickHouse init scripts; the statistical sidecars are opt-in and installed from
  the [sidecars repository](https://github.com/skywatch-bsky/osprey-sidecars)
- Gitleaks scanning from GitHub Actions and release verification
  ([0ee943f](https://github.com/skywatch-bsky/osprey-atproto/commit/0ee943f))
- IDE artifacts, the original sidecar submodule definition, the recorded lingua benchmark
  history, and the doc-content tests tied to it
  ([c879351](https://github.com/skywatch-bsky/osprey-atproto/commit/c879351),
  [83e88c7](https://github.com/skywatch-bsky/osprey-atproto/commit/83e88c7))
- The changelog draft carried over from the fork import; this document replaces it
  ([3034f79](https://github.com/skywatch-bsky/osprey-atproto/commit/3034f79))
