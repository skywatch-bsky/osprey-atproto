# Osprey Documentation

Osprey for AT Protocol is a real-time SML rules engine that evaluates AT Protocol event streams, stores execution results in ClickHouse, and emits labels through Ozone as a Bluesky labeler. The tracked Compose stack runs `kafka`, `at-kafka`, `osprey-worker`, `snowflake-id-worker`, `clickhouse`, `postgresosprey`, `label-consumer`, and `redis` (plus one-shot topic and schema initialization jobs) as a headless pipeline with no web interface.

The rules engine and parts of this documentation structure come from upstream ROOST Osprey, adapted to this fork's asyncio worker and AT Protocol services. The pages in this directory describe only the components shipped in this repository.

## Start here

Choose the guide that matches your task:

- [Concepts](concepts.md) — shared terminology for events, features, entities, rules, effects, labels, and verdicts.
- [Writing Rules](rules/index.md) — SML syntax, [worked examples](rules/examples.md), [ruleset configuration](rules/configuration.md), and [why Osprey uses SML](rules/why-sml.md).
- [Integration Guide](integration/index.md) — [end-to-end data flow](integration/data-flow.md) and [async plugin extensions](integration/integrations.md).
- [Development Guide](DEVELOPMENT.md) — local setup, running the stack, tooling, and the [async runtime](development/async-runtime.md).

For the complete list of pages, including user research personas, verification records, and documentation editing instructions, see [SUMMARY.md on GitHub](https://github.com/skywatch-bsky/osprey-atproto/blob/main/docs/SUMMARY.md).

## Hands-on starting points

- **Boot the public stack:** Follow [Install and run](https://github.com/skywatch-bsky/osprey-atproto/blob/main/README.md#install-and-run) in the root README.
- **Inspect a working ruleset:** Read the capability matrix in [example_rules/README.md](https://github.com/skywatch-bsky/osprey-atproto/blob/main/example_rules/README.md).
- **Verify changes in Docker isolation:** Run `./scripts/smoke_public_boot.sh` when another deployment already uses the default container names and host ports.

You can read the Markdown files in the repository or browse the mdBook site on GitHub Pages. To preview the site locally, run `mdbook serve --open` from the repository root. See [Edit the documentation](docs.md) for setup and build instructions.

For bugs, feature ideas, documentation problems, and security reports, see [Getting help](support.md).
