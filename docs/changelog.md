# Changelog

All notable changes to Osprey for AT Protocol are documented in this file. Releases
follow [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

Osprey for AT Protocol is a fork of [ROOST's Osprey](https://github.com/roostorg/osprey).
The fork imported upstream `main` on 2026-12-01, after the upstream `1.2.1` release
(2026-10-21). The entries below record the work of this fork since that import; upstream
changes continue in the
[upstream changelog](https://github.com/roostorg/osprey/blob/main/CHANGELOG.md).

## Unreleased

This release changes the worker's default Kafka poll behavior and keeps the worker
running when Kafka rejects an offset commit after a rebalance.

### Kafka input

- Changed the Kafka poll defaults: the worker polls one record per poll batch when
  `OSPREY_KAFKA_MAX_RECORDS` is unset, and `OSPREY_KAFKA_MAX_POLL_INTERVAL_MS`
  (default `300000`) bounds the time between polls. The tracked Compose example forwards
  both settings. The `.env.example` template ships `OSPREY_KAFKA_MAX_RECORDS=500` for
  the example deployment.
- Fixed a worker crash that could follow a Kafka group rebalance: when Kafka rejects
  an offset commit, the worker now keeps running and resumes polling.

## 0.1.0

First public release of the fork: the ROOST Osprey rules engine adapted to the asyncio
worker runtime and AT Protocol services, shipped with the public default deployment, the
example ruleset, and the mdBook documentation site.

### Classifier backends

- Added generic classifier backends for the `ClassifierScore` UDF. Rulesets declare
  classifiers in `config/classifiers.yaml`: local backends run PyTorch/transformers
  checkpoints, and remote backends speak `http`, `systemone`, and OpenAI-compatible
  `llm` chat completions
  ([#10](https://github.com/skywatch-bsky/osprey-atproto/issues/10),
  [#16](https://github.com/skywatch-bsky/osprey-atproto/pull/16))
- Hardened classifier backends: a backend that fails or stops responding no longer
  stalls rule execution, and Osprey rejects invalid classifier definitions when
  loading the ruleset
  ([#16](https://github.com/skywatch-bsky/osprey-atproto/pull/16))

### Label reads

- **Breaking change:** Changed label reads to trust only configured sources and fail
  closed: when no trusted read source is configured, reads return no labels, and the
  emitting labeler is the only fallback read source
  ([#19](https://github.com/skywatch-bsky/osprey-atproto/pull/19))

### Deployment

- Added the public default deployment: tracked `docker-compose.yaml.example` and
  `docker-compose.test.yaml` carry no literal credentials, the worker image installs
  the `osprey-rpc` package, and deployment-specific settings stay in a gitignored
  `docker-compose.override.yaml`
  ([8464b6b](https://github.com/skywatch-bsky/osprey-atproto/commit/8464b6b))
- Upgraded ClickHouse to the 26.8 LTS release
  ([#9](https://github.com/skywatch-bsky/osprey-atproto/issues/9),
  [#13](https://github.com/skywatch-bsky/osprey-atproto/pull/13))
- Changed the Compose example to run 12 worker replicas, with example fixes
  ([e6417a9](https://github.com/skywatch-bsky/osprey-atproto/commit/e6417a9),
  [f29a11c](https://github.com/skywatch-bsky/osprey-atproto/commit/f29a11c),
  [bf36ff5](https://github.com/skywatch-bsky/osprey-atproto/commit/bf36ff5))

### Documentation and support

- Added public issue intake: GitHub issue forms, a `SECURITY.md` reporting route, and
  a support docs page ([52b199e](https://github.com/skywatch-bsky/osprey-atproto/commit/52b199e))
- Added the mdBook documentation site, published to GitHub Pages
  ([754db1e](https://github.com/skywatch-bsky/osprey-atproto/commit/754db1e))
- Reconciled the documentation with the fork's pruned RPC surface and restructured it
  ([#12](https://github.com/skywatch-bsky/osprey-atproto/pull/12),
  [2478e4b](https://github.com/skywatch-bsky/osprey-atproto/commit/2478e4b),
  [754db1e](https://github.com/skywatch-bsky/osprey-atproto/commit/754db1e),
  [57c0107](https://github.com/skywatch-bsky/osprey-atproto/commit/57c0107))

### Release infrastructure and testing

- Added the protobuf codegen freshness guard: a `proto-codegen-fresh` pre-commit hook
  and contract tests assert that the committed `osprey-rpc` bindings byte-match the
  `tools/gen-protos.sh` output and pin the kept proto inventory
  ([#15](https://github.com/skywatch-bsky/osprey-atproto/issues/15),
  [#17](https://github.com/skywatch-bsky/osprey-atproto/pull/17))
- Added `osprey-rpc` packaging with declared runtime dependencies
  (`protobuf>=6.31.1,<7`, `grpcio>=1.75.1,<2`) and an explicit setuptools build backend
  ([#15](https://github.com/skywatch-bsky/osprey-atproto/issues/15))

### Removed features and components

- **Breaking change:** Removed Druid query support: the query AST targets ClickHouse only
  ([#25](https://github.com/skywatch-bsky/osprey-atproto/issues/25),
  [#28](https://github.com/skywatch-bsky/osprey-atproto/pull/28),
  [81b154e](https://github.com/skywatch-bsky/osprey-atproto/commit/81b154e))
- Removed the unused coordinator
  ([#8](https://github.com/skywatch-bsky/osprey-atproto/issues/8),
  [#11](https://github.com/skywatch-bsky/osprey-atproto/pull/11))
- Removed unused compatibility code and exporter wiring: `demo.sh`, the async event
  publisher, the execution visualizer, and the data exporters
  ([a09a89a](https://github.com/skywatch-bsky/osprey-atproto/commit/a09a89a))
- Removed the sidecar ClickHouse init scripts: the statistical sidecars are opt-in and
  install from the [sidecars repository](https://github.com/skywatch-bsky/osprey-sidecars)
