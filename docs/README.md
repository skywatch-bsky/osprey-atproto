# What is Osprey?

Osprey evaluates AT Protocol events against rules you write, in real time. Each event runs through your ruleset once. Osprey records the outcome of every event in ClickHouse and applies moderation labels through Ozone as a Bluesky labeler. You install the stack with Docker Compose. There is no web interface: labels and queryable execution results are Osprey's output.

## Get started

1. **[Install Osprey](getting-started/installation.md)** provisions the stack: Docker Compose configuration, environment settings, and the databases Osprey needs.
2. **[Quick Start](getting-started/quick-start.md)** takes the stack from first boot to labeled test events using the example ruleset that ships with the default installation.

## How Osprey works

- **[Concepts](concepts.md)** defines the vocabulary the rest of the manual uses: events, features, entities, rules, effects, labels, verdicts, and results.
- **[Data flow](integration/data-flow.md)** traces an event from Kafka through rule evaluation to storage and label emission.
- **[Rule Development](rules/index.md)** documents SML, the rule language, with [worked examples](rules/examples.md), [ruleset configuration](rules/configuration.md), and [why SML](rules/why-sml.md).
- **[Integrations](integration/integrations.md)** shows how to extend Osprey with plugins: UDFs, services, and output sinks.

## Development

To change Osprey's own code, start with the [development workflow](development/workflow.md) and the [tools overview](development/tools.md).

## Changelog

[The changelog](changelog.md) lists what each release changed.

## Licensing

Osprey is available under the Apache License 2.0; see [Licensing](licensing.md) for the terms.
