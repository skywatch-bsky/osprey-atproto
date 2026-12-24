# Integration Guide

Osprey plugs into your platform rather than replacing it: your systems publish events to Kafka, the asyncio worker evaluates them against SML rules, and output sinks deliver execution results and moderation actions downstream. This guide covers that boundary.

- [Data Flow](data-flow.md): how AT Protocol events enter the worker through Kafka, how execution results reach ClickHouse and Kafka, and how Ozone moderation effects and PostgreSQL/Redis label reads move through the stack.
- [Integrations & Plugins](integrations.md): how to extend the asyncio worker through the `osprey_async_plugin` entry-point group — writing UDFs, effect UDFs, async output sinks, UDF helpers, and ML integrations, using [`skywatch_plugins/`](https://github.com/skywatch-bsky/osprey-atproto/blob/main/skywatch_plugins/README.md) as the working reference.
- [Async Runtime](async-runtime.md): the deployed worker runtime — startup sequence, Kafka consumer threading and acknowledgement, per-event execution and concurrency, native async UDF timeouts, the label read path with its Redis cache, and output sink fan-out contracts.

To install and run the stack locally, start with the [repository README](https://github.com/skywatch-bsky/osprey-atproto/blob/main/README.md). To modify Osprey itself or review the contributor workflow, see the [Development Guide](../DEVELOPMENT.md).
