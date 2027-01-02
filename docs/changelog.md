# Changelog

All notable changes to Osprey for AT Protocol are documented in this file. Releases
follow [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

Osprey for AT Protocol is a fork of [ROOST's Osprey](https://github.com/roostorg/osprey).
The fork imported upstream `main` on 2026-12-01, after the upstream `1.2.1` release
(2026-10-21). The entries below record the work of this fork since that import; upstream
changes continue in the
[upstream changelog](https://github.com/roostorg/osprey/blob/main/CHANGELOG.md).

## Unreleased

This release adds whole-label hostname matching for link destinations, changes the
worker's default Kafka poll behavior, and keeps the worker running when Kafka rejects
an offset commit after a rebalance.

### Rules and UDFs

- Added the `ListContainsHost` UDF: whole-label matching of URL destination hosts
  against YAML domain lists, so a listed host matches its subdomains but never
  lookalike hostnames or URL paths and queries
- Added opt-in `input_is_url` and `normalize_defanged` arguments to `ExtractDomains`;
  default text extraction is unchanged
- Added an `app.bsky.actor.link` example rule emitting the `example-link-domain`
  label for destinations on the fictional `example_domains` list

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
- Hardened classifier backends: a backend that fails or stops responding no longer
  stalls rule execution, and Osprey rejects invalid classifier definitions when
  loading the ruleset

### Label reads

- **Breaking change:** Changed label reads to trust only configured sources and fail
  closed: when no trusted read source is configured, reads return no labels, and the
  emitting labeler is the only fallback read source

### Deployment

- Added the public default deployment: tracked `docker-compose.yaml.example` and
  `docker-compose.test.yaml` carry no literal credentials, the worker image installs
  the `osprey-rpc` package, and deployment-specific settings stay in a gitignored
  `docker-compose.override.yaml`
- Upgraded ClickHouse to the 26.8 LTS release

### Release infrastructure and testing

- Added the protobuf codegen freshness guard: a `proto-codegen-fresh` pre-commit hook
  and contract tests assert that the committed `osprey-rpc` bindings byte-match the
  `tools/gen-protos.sh` output and pin the kept proto inventory
- Added `osprey-rpc` packaging with declared runtime dependencies
  (`protobuf>=6.31.1,<7`, `grpcio>=1.75.1,<2`) and an explicit setuptools build backend

### Removed features and components

- **Breaking change:** Removed Druid query support: the query AST targets ClickHouse only
- Removed the unused coordinator
- Removed unused compatibility code and exporter wiring: `demo.sh`, the async event
  publisher, the execution visualizer, and the data exporters
