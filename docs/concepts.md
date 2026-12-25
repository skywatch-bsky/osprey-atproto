# Concepts

Osprey reads a stream of AT Protocol events, evaluates each event against your SML rules in real time, and writes the results to storage and downstream moderation sinks. This page defines the core terms in the order data moves through the engine, since each concept builds on the previous one. Examples below come from the public ruleset in `example_rules/`.

## Events (and actions)

Every AT Protocol firehose activity forwarded into Osprey — creating a post, following an account, updating a profile, or an identity or account status change — arrives as an **event**. Each event carries an action name and a JSON payload containing the record data and account metadata.

> [!NOTE]
> Osprey's rules engine and execution records historically call each incoming event an **action**. Rules read the event type through `GetActionName()` (stored as `ActionName` in `example_rules/models/base.sml`), which yields `identity` or `account` for identity and account-status events, and the record's collection NSID (such as `app.bsky.feed.post`) for record events; the operation type (`create`, `update`, or `delete`) is a separate field (`OperationKind`, usually checked via `IsCreate`/`IsUpdate`/`IsDelete`). One event in produces one action execution.

## Features

A **feature** is a named value that rules extract or compute from an event, such as `PostText`, `AccountAgeSeconds`, or `PostLanguage`. Every feature is recorded on the event's execution result so you can query it later, unless its name starts with an underscore (like `_UserIdResolved` in `example_rules/models/record/base.sml`, which keeps it private to the rule file that defined it) or its value is a constant (like `ExamplecoinPattern` in `example_rules/models/example_patterns.sml`, unless explicitly annotated with `ExtractLiteral`).

For a Bluesky post, `example_rules/models/record/post.sml` extracts `PostText` from `$.operation.record.text` and derives `PostTextCleaned`, `PostTextUrls`, and `PostTextDomains`.

## Entities

An **entity** is a typed feature that uniquely identifies something across events. Declaring a feature with an entity type tells Osprey which values refer to the same subject over time, which makes [labels](#labels) and cross-event tracking possible.

In `example_rules/`, `UserId` identifies an account by its DID (`$.did`), `Handle` identifies its handle (`$.eventMetadata.handle`), and `AtUri` identifies a specific record (`at://<did>/<path>`). Because `UserId` is typed as an entity, a velocity rule can count posts from the same account across separate events and attach a label to that account.

## Rules

A **rule** is a named condition over features written in Osprey's rule language, SML. The engine evaluates active rules against every matching event as it arrives. When `Rule` runs, it returns `True` if all signals in `when_all` are true and `False` otherwise. Matching rules can trigger [effects](#effects).

A missing optional feature can still satisfy a condition: `Field == None` is true when `Field` is `None`. If a failure propagates to a signal in `when_all` or to a feature used in the rule’s `description`, the engine skips `Rule` and records `None` as the rule’s result in the extracted features. See [None values](rules/index.md#none-values) for how failures propagate.

Two live rules from `example_rules/` show the pattern:

- `FrenchPostRule` (`example_rules/rules/record/post/lang_detect_rule.sml`) matches when a post creation has non-empty `PostText` and `SkywatchDetectLanguage` returns `'fr'`.
- `ExamplePostFloodRule` (`example_rules/rules/record/post/velocity_rule.sml`) matches when `IncrementWindow` counts a fifth post from the same `UserId` within 10 minutes and the account does not already carry the `example-bulk-following` label.

Rules live in a ruleset directory selected by `OSPREY_RULES_PATH` (defaulting to `./example_rules/`). See [Writing Rules](rules/index.md) for rule syntax and layout.

## Effects

An **effect** is what a matched rule does beyond evaluating to `True` — for example, emitting a moderation label through Ozone via `AtprotoLabel`. The engine records every fired effect on the event's execution result alongside the features and rules that triggered it, so you can audit why Osprey acted.

When `FrenchPostRule` matches, `WhenRules` fires `AtprotoLabel` to apply `example-french` to the post's `AtUri`. When `ExamplePostFloodRule` matches, it applies `example-post-flood` to the author's `UserId` with a 24-hour expiration.

## Labels

A **label** is a persistent tag attached to an entity across events. Rules add or negate labels through effects and check existing labels with `HasLabel`, allowing earlier decisions to gate later rules. For example, `ExamplePostFloodRule` checks `not HasExampleBulkFollowingLabel` (a shared guard from `example_rules/models/label_guards.sml`) to demonstrate an earlier decision gating a later rule.

Each label defines a name, the entity types it applies to (`valid_for`), and a connotation (`positive`, `negative`, or `neutral`). You must declare every label in the ruleset's `config/labels.yaml` (such as `example_rules/config/labels.yaml`) before rules reference it. For how the worker resolves trusted label sources and caches label reads, see [Writing Rules](rules/index.md).

## Verdicts

A **verdict** is a named decision string that a rule attaches to an event's execution result. Because this fork consumes events asynchronously from Kafka and exposes no synchronous caller API, verdicts are not returned directly to a waiting caller; instead, they are recorded on the execution result for downstream consumers and SQL queries.

## Results, and where they surface

Every processed event produces an execution result containing the extracted features, matched rules, and fired effects. In this fork, results surface through three paths:

- **ClickHouse (`osprey_execution_results`):** The async ClickHouse sink persists execution results for SQL querying, auditing, and offline analysis. Optional statistical sidecars read from this same table.
- **Ozone moderation sinks:** Label effects emitted by `AtprotoLabel` are sent to Ozone and written through to the local PostgreSQL `labels` table (with Redis cache invalidation) so subsequent rules see them.
- **Kafka output topic (optional):** When enabled, the worker publishes execution results to the configured Kafka output topic (`osprey.execution_results`) for downstream stream consumers.

See [Data Flow](integration/data-flow.md) for the pipeline topology and environment configuration.

## Where to go from here

Follow the [root README](https://github.com/skywatch-bsky/osprey-atproto/blob/main/README.md#install-and-run) to boot the stack or run the isolated smoke script (`./scripts/smoke_public_boot.sh`) against `example_rules/`. Read [Writing Rules](rules/index.md) to author SML rules, or [Data Flow](integration/data-flow.md) to trace how events and results move through the system.
