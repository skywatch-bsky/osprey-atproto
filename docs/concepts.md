# Concepts

Osprey reads a stream of AT Protocol events, evaluates each event against your SML rules in real time, and writes the results to storage and downstream moderation sinks. The terms below follow an event's path through Osprey. Examples come from the public ruleset in `example_rules/`, which the default installation runs. To see these concepts on a running stack, [install Osprey](getting-started/installation.md) and follow the [quick start](getting-started/quick-start.md).

## Events and actions

Every AT Protocol firehose activity that reaches Osprey arrives as an **event**: creating a post, following an account, updating a profile, or an identity or account status change. Each event carries an action name and a JSON payload containing the record data and account metadata.

> [!NOTE]
> The rules engine and execution records call each incoming event an **action**. In the example ruleset, `example_rules/models/base.sml` defines `ActionName = GetActionName()`. `ActionName` is `identity` or `account` for identity and account-status events, and the record's collection NSID (such as `app.bsky.feed.post`) for record events. The operation type (`create`, `update`, or `delete`) is a separate field, `OperationKind`, which rules usually check through the `IsCreate`, `IsUpdate`, and `IsDelete` helpers in `example_rules/models/record/base.sml`. One event produces one action execution.

## Features

A **feature** is a named value that rules extract or compute from an event, such as `PostText`, `AccountAgeSeconds`, or `PostLanguage`. Osprey records every feature on the event's execution result so you can query it later. Names in two shapes stay off that result. A name starting with an underscore remains private to the rule file that defines it, like `_UserIdResolved` in `example_rules/models/record/base.sml`. Osprey does not record a constant value such as `ExamplecoinPattern` in `example_rules/models/example_patterns.sml` unless you annotate it with `ExtractLiteral`.

For a Bluesky post, `example_rules/models/record/post.sml` extracts `PostText` from `$.operation.record.text` and derives `PostTextCleaned`, `PostTextUrls`, and `PostTextDomains`.

## Entities

An **entity** is a typed feature that uniquely identifies something across events. Declaring a feature with an entity type tells Osprey which values refer to the same subject over time, which makes [labels](#labels) and cross-event tracking possible.

In `example_rules/`, `UserId` identifies an account by its DID (`$.did`), `Handle` identifies its handle (`$.eventMetadata.handle`), and `AtUri` identifies a specific record (`at://<did>/<path>`). Because `UserId` is typed as an entity, a velocity rule can count posts from the same account across separate events and attach a label to that account.

## Rules

A **rule** is a named condition over features. You write rules in Osprey's rule language, SML. Osprey evaluates active rules against every matching event as it arrives. A `Rule` returns `True` when every signal in its `when_all` list is true and `False` otherwise. Matching rules can trigger [effects](#effects).

A missing optional feature can still satisfy a condition: `Field == None` is true when `Field` is `None`. When a failure propagates into a signal in `when_all`, or into a feature the rule's `description` interpolates, Osprey skips the `Rule` and records `None` as the rule's result in the extracted features.

Two rules from `example_rules/` show the pattern:

- `FrenchPostRule` (`example_rules/rules/record/post/lang_detect_rule.sml`) matches a post creation with non-empty `PostText` when `SkywatchDetectLanguage` returns `'fr'`.
- `ExamplePostFloodRule` (`example_rules/rules/record/post/velocity_rule.sml`) matches when `IncrementWindow` counts a fifth post from the same `UserId` within 10 minutes and the account does not already carry the `example-bulk-following` label.

Rules live in a ruleset directory. Osprey resolves the ruleset from `OSPREY_RULES_PATH`, which defaults to `./example_rules/`. See [Rule Development](rules/index.md) for rule syntax, ruleset layout, and how failures propagate.

## Effects

An **effect** is what a matched rule does beyond evaluating to `True`. Rules fire effects through `WhenRules`; `AtprotoLabel`, for example, emits a moderation label through Ozone. Osprey records every fired effect on the event's execution result alongside the features and rules that triggered it, so you can audit why Osprey acted.

When `FrenchPostRule` matches, `WhenRules` fires `AtprotoLabel` to apply `example-french` to the post's `AtUri`. `ExamplePostFloodRule` applies `example-post-flood` to the author's `UserId` with a 24-hour expiration.

## Labels

A **label** is a persistent tag that Osprey keeps on an entity across events. Rules add or negate labels through effects and check existing labels with `HasLabel`, so earlier decisions can gate later rules. For example, `ExamplePostFloodRule` checks `not HasExampleBulkFollowingLabel`, a shared guard from `example_rules/models/label_guards.sml`.

Each label declares a name, the entity types it applies to (`valid_for`), and a connotation (`positive`, `negative`, or `neutral`). You declare every label in the ruleset's `config/labels.yaml` (such as `example_rules/config/labels.yaml`) before any rule references it. `HasLabel` trusts only configured label sources; see [Rule Development](rules/index.md) for the source resolution order and [Async Runtime](integration/async-runtime.md) for cache behavior.

## Verdicts

A **verdict** is a named decision string that a rule attaches to an event's execution result. Rules declare verdicts with `DeclareVerdict`. Osprey consumes events asynchronously from Kafka and exposes no synchronous caller API, so no caller waits on a verdict. Osprey records verdicts on the execution result for downstream consumers and SQL queries.

## Execution results

Every processed event produces an execution result containing the extracted features, matched rules, and fired effects. Execution results surface through three paths:

- **ClickHouse (`osprey_execution_results`):** Osprey persists execution results in ClickHouse for SQL querying, auditing, and offline analysis. The statistical sidecars read from this same table.
- **Ozone moderation sinks:** Osprey sends label effects to Ozone and writes them through to the local PostgreSQL `labels` table (with Redis cache invalidation), so later rules see them.
- **Kafka output topic (optional):** Osprey can publish execution results to a configured Kafka topic for downstream stream consumers. The public Compose stack uses `osprey.execution_results`.

See [Data Flow](integration/data-flow.md) for the pipeline topology and environment configuration.
