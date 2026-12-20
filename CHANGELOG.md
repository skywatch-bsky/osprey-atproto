# Changelog

All notable changes to Osprey will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### 🛠 Breaking changes

- Pruned unused vendored protobuf sources and stale generated bindings: `proto/` now contains only `osprey/rpc/common/v1/{verdicts,execution_result}.proto` and `google/protobuf/timestamp.proto`; `osprey_rpc/src` ships only their bindings ([#15](https://github.com/skywatch-bsky/osprey-atproto/issues/15))
- `osprey-rpc` now declares its runtime dependencies (`protobuf>=6.31.1,<7`, `grpcio>=1.75.1,<2`) and builds with an explicit setuptools backend ([#15](https://github.com/skywatch-bsky/osprey-atproto/issues/15))

### 🎉 New features

- Protobuf codegen freshness guard: a `proto-codegen-fresh` pre-commit hook plus contract tests assert committed bindings byte-match `./gen-protos.sh` output and pin the exact kept proto inventory ([#15](https://github.com/skywatch-bsky/osprey-atproto/issues/15))
    - Add Postgres execution result store ([#171](https://github.com/roostorg/osprey/pull/171) by [@serendipty01](https://github.com/serendipty01))

### 📚 3rd party library updates

- `types-protobuf==4.24.0.1` → `types-protobuf==6.32.1.20260221` (nearest 6.x stub line to the pinned `protobuf==6.31.1`; no 6.31.x stubs exist) ([#15](https://github.com/skywatch-bsky/osprey-atproto/issues/15))

### 🐛 Bug fixes

