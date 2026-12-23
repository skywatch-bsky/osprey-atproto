# Writing Rules

Rules tell Osprey what patterns to detect in AT Protocol events and what moderation effects to emit when they match. This page covers SML ("Some Madeup Language"), Osprey's restricted Python rule language: defining features with models, writing rules, wiring rules to effects, calling UDFs, and using labels.

See also:

- [Examples](examples.md) for a file-by-file walkthrough of `example_rules/`
- [Ruleset Configuration](configuration.md) for YAML settings loaded alongside SML rules
- [Why SML?](why-sml.md) for the safety and validation rationale behind SML

![An event flows into the Osprey worker, where SML rules call UDFs to produce an execution result and effects for downstream output sinks](../images/rules_architecture.png)

## Creating rules

SML is a restricted subset of Python. You can write rules that apply to every incoming event or gate them to a specific AT Protocol event family and collection.

On its own, a `Rule(...)` definition only computes a boolean feature. Without a `WhenRules(...)` block referencing it, a rule emits no external effects; its result is still recorded on the execution result in ClickHouse.

`Rule(...)` takes three parts:

- **Name (`RuleName = Rule(...)`)** — identifies the rule and becomes the boolean feature name recorded in ClickHouse execution results. Renaming an active rule disconnects new hits from historical query results under the old name.
- **Logic (`when_all=[...]`)** — a list of boolean signals (`List[bool]`): comparisons over features, label checks, UDF calls, or other rules. When all signals resolve, `Rule(...)` evaluates to `True` if every signal is true and `False` otherwise—`Rule` itself never returns `None`. If evaluating a signal (or a feature interpolated in `description`) fails—for example, a missing non-optional `required=False` field or a raising UDF—the rule skips execution, propagates failure to downstream rules, and records `None` in extracted features; see [None values](#none-values).
- **Description (`description=f'...'`)** — a plain-language f-string interpolated with feature values and recorded alongside the rule result and emitted effects.

Here is a real pattern rule from `example_rules/rules/record/post/pattern_rule.sml` (the models and UDFs used here are defined in the sections below):

<!-- fmt: off -->

```python
# example_rules/rules/record/post/pattern_rule.sml (lines 11-26)
PostSpamPatternMatchedRule = Rule(
  when_all=[
    IsCreate,
    PostText != '',
    RegexMatch(
      target=PostText,
      pattern=ExamplecoinPattern,
      case_insensitive=True,
    ) or ListContains(
      list='example_domains',
      phrases=PostTextDomains,
    ) != None,
    not HasExampleBulkFollowingLabel,
  ],
  description=f'Example spam pattern matched in post by {Handle}: "{PostText}"',
)
```

## Rule structuring

A ruleset separates feature extraction (`models/`) from rule logic (`rules/`), with `main.sml` at the root as the single entry point. The public ruleset in [`example_rules/`](https://github.com/skywatch-bsky/osprey-atproto/blob/main/example_rules/README.md) uses this layout:

```text
example_rules/
├── main.sml
├── config/
│   ├── classifiers.yaml
│   └── labels.yaml
├── lists/
│   ├── example_domains.yaml
│   ├── example_impersonation_terms.yaml
│   └── example_spam_terms.yaml
├── models/
│   ├── base.sml
│   ├── example_patterns.sml
│   ├── identity.sml
│   ├── label_guards.sml
│   └── record/
│       ├── base.sml
│       ├── block.sml
│       ├── follow.sml
│       ├── grain.sml
│       ├── like.sml
│       ├── list.sml
│       ├── listitem.sml
│       ├── post.sml
│       ├── profile.sml
│       ├── repost.sml
│       └── starterpack.sml
└── rules/
    ├── index.sml
    ├── account/
    │   └── index.sml
    ├── identity/
    │   ├── index.sml
    │   └── impersonation_handle.sml
    └── record/
        ├── index.sml
        ├── post/
        │   ├── index.sml
        │   ├── pattern_rule.sml
        │   ├── lang_detect_rule.sml
        │   ├── velocity_rule.sml
        │   ├── hate_score_rule.sml
        │   ├── shield_rule.sml
        │   └── jev_classifier_rule.sml
        └── ... (follow/, profile/, like/, repost/, block/, list/, listitem/, starterpack/, grain/)
```

`main.sml` imports shared models and requires `rules/index.sml`. Each subdirectory keeps an `index.sml` that conditionally loads child rule files using `Require(..., require_if=...)`. Dispatching by event family (`record`, `identity`, `account`) and then by AT Protocol collection (`app.bsky.feed.post`, `app.bsky.actor.profile`, and so on) ensures post rules only execute on post events where post fields exist.

## Models

A model extracts features from the incoming event's JSON payload using `JsonData` and `EntityJson` (or constructs composite entities with `Entity`). Setting `required=False` suppresses `MissingJsonPath` errors on absent or `null` paths (recording `None` in extracted features; annotate `Optional[T]` to produce an actual `None` value instead of a propagated node failure), and `coerce_type=True` converts mismatched JSON types to the annotated SML type.

Shared features present across event families belong in `models/base.sml`. For example, `example_rules/models/base.sml` extracts the actor DID, handle, PDS host, account age, and operation kind:

```python
# example_rules/models/base.sml (lines 1-48)
ActionName=GetActionName()

UserId: Entity[str] = EntityJson(
  type='UserId',
  path='$.did',
  required=False,
)

Handle: Entity[str] = EntityJson(
  type='Handle',
  path='$.eventMetadata.handle',
  required=False,
)

PdsHost: Entity[str] = EntityJson(
  type='PdsHost',
  path='$.eventMetadata.pdsHost',
  required=False,
)

DisplayName: str = JsonData(
  path='$.eventMetadata.profile.displayName',
  required=False,
  coerce_type=True,
)

Description: str = JsonData(
  path='$.eventMetadata.profile.description',
  required=False,
  coerce_type=True,
)

AccountAgeSeconds: Optional[int] = JsonData(
  path='$.eventMetadata.accountAge',
  required=False,
)

AccountAgeSecondsUnwrapped: int = ResolveOptional(
  optional_value=AccountAgeSeconds,
  default_value=999999999,
)

OperationKind: Optional[str] = JsonData(
  path='$.operation.action',
  required=False,
)

IsOperation = OperationKind != None
```

Because SML forbids redefining the same name in two files, organize models in a hierarchy:

- `models/base.sml` — envelope-level entities (`UserId`, `Handle`, `PdsHost`), action metadata, and shared time constants.
- `models/record/base.sml` — fields shared by all repository record commits (`IsCreate`, `IsUpdate`, `IsDelete`, `Collection`, `Path`, `Cid`, and the constructed `AtUri` entity).
- `models/record/<collection>.sml` — fields specific to one AT Protocol collection (post, profile, follow, like, repost, block, list, listitem, starterpack, grain).
- `models/identity.sml` — fields present only on `#identity` events (`$.identity.handle`).
- `models/<topic>_patterns.sml` — bare regex and pattern constants shared across rule files (for example, `example_rules/models/example_patterns.sml` defines `ExamplecoinPattern`, used by the opening rule above).

For example, `example_rules/models/record/post.sml` builds post-specific features on top of `models/base.sml`:

```python
# example_rules/models/record/post.sml (lines 1-15)
Import(
  rules=['models/base.sml'],
)

PostText: str = JsonData(
  path='$.operation.record.text',
  required=False,
  coerce_type=True,
)

PostTextCleaned: str = CleanString(s=PostText)

PostTextUrls: List[str] = ExtractUrls(s=PostText)

PostTextDomains: List[str] = ExtractListDomains(list=PostTextUrls)
```

## Effects with WhenRules

`WhenRules()` binds rules to effects: when any rule listed in `rules_any` evaluates to `True`, the worker records and schedules every effect in `then`. Place `WhenRules()` after the rules it references.

In this fork, moderation rules primarily emit SkyWatch's AT Protocol effect UDFs—`AtprotoLabel` (supporting `entity`, `cid`, `label`, `comment`, `expiration_in_hours`, `neg` to remove a label instead of adding it, and `apply_if`) and `AtprotoList` (`did`, `list_uri`, `apply_if`)—alongside engine stdlib effects `LabelAdd`, `LabelRemove`, and `DeclareVerdict`. Here is a real pair of `WhenRules()` blocks from `example_rules/rules/record/follow/velocity_rule.sml`:

```python
# example_rules/rules/record/follow/velocity_rule.sml (lines 24-46)
WhenRules(
  rules_any=[ExampleBulkFollowRule],
  then=[
    AtprotoLabel(
      entity=UserId,
      label='example-bulk-following',
      comment=f'Example bulk following: {Handle} followed 5 accounts in 5 minutes',
      expiration_in_hours=24,
      apply_if=NotHasExampleBulkFollowingLabelRule,
    ),
  ],
)

WhenRules(
  rules_any=[ExampleBulkFollowRule],
  then=[
    AtprotoList(
      did=UserId,
      list_uri='at://did:plc:e4elbtctnfqocyfcml6h2lf7/app.bsky.graph.list/example-watchlist',
      apply_if=NotHasExampleBulkFollowingLabelRule,
    ),
  ],
)
```

If you want a rule's boolean result recorded in ClickHouse without emitting any external moderation action, leave it out of `WhenRules()`. `example_rules/rules/account/index.sml` demonstrates this `SIGNAL-ONLY` idiom with `AccountStatusSignalRule`.

After rule evaluation, output sinks persist execution results and deliver effects. See [Data Flow](../integration/data-flow.md) and [Integrations & Plugins](../integration/integrations.md) for how sinks are wired.

## User Defined Functions (UDFs)

Almost every function called in SML—`Rule`, `JsonData`, `EntityJson`, `RegexMatch`, `ClassifierScore`—is a Python UDF exposed to the engine. The deployed async runtime combines three registration sources:

1. **Engine stdlib** (`osprey_worker/src/osprey/worker/_stdlibplugin/udf_register.py`) — core language and helper UDFs including `Rule`, `WhenRules`, `Import`, `Require`, `JsonData`, `EntityJson`, `Entity`, `ResolveOptional`, `GetActionName`, `RegexMatch`, `ListLength`, `ListRead`, `ListSort`, `TimeDelta`, `TimeSince`, `HashMd5`/`HashSha1`/`HashSha256`/`HashSha512`, `Experiment`/`ExperimentWhen`, `LabelAdd`, `LabelRemove`, and `DeclareVerdict`.
2. **Async stdlib overrides** (`osprey_worker/src/osprey/async_worker/stdlib_udfs/_async_stdlib_plugin.py`) — native async replacements for `HasLabel` and `MXLookup` that shadow the sync stdlib versions by class name.
3. **SkyWatch plugins** (`skywatch_plugins/src/register_async_plugins.py` and `skywatch_plugins/src/udfs/`) — AT Protocol and moderation UDFs registered for this fork.

Those three source files are the authoritative callable list for this deployment. Running `uv run osprey-cli push-rules <rules_path> --dry-run` validates every UDF name and argument signature against the registered set.

The plugin UDF families you will encounter most often in AT Protocol rulesets are:

- **Classifiers (`ClassifierScore`)** — scores text through a classifier declared in `config/classifiers.yaml` (`local`, `http`, `systemone`, or `llm` backends). Returns `Optional[float]` and fails open to `None` when a classifier is unconfigured, unstaged, overloaded, or errors. See [`skywatch_plugins/docs/classifiers.md`](https://github.com/skywatch-bsky/osprey-atproto/blob/main/skywatch_plugins/docs/classifiers.md).
- **Language detection (`SkywatchDetectLanguage`)** — in-process language identification backed by `lingua-language-detector` (models ship inside the wheel; minimum confidence controlled by `OSPREY_LANG_MIN_CONFIDENCE`). Returns an ISO language code or `None`. See [`skywatch_plugins/docs/language-detection.md`](https://github.com/skywatch-bsky/osprey-atproto/blob/main/skywatch_plugins/docs/language-detection.md).
- **Velocity and cache counters (`IncrementWindow`, `GetWindowCount`, `CacheGetStr`/`CacheGetInt`/`CacheGetFloat`, `CacheSetStr`/`CacheSetInt`/`CacheSetFloat`)** — sliding-window counters and key-value helpers backed by Redis. Without Redis reachable, window counters return `0`.
- **AT Protocol and text helpers** — `CleanString`, `Tokenize`, `ExtractUrls`, `ExtractDomains`, `ExtractListDomains`, `RootDomain`, `MentionsFromFacets`, `LinksFromFacets`, `TagsFromFacets`, `DidFromUri`, `TidTimestampSeconds`, `TidCreatedAtDriftSeconds`, and effect UDFs `AtprotoLabel`, `AtprotoList`, and `AtprotoTag`.

### List-backed matching

SkyWatch registers list-matching UDFs (`ListContains`, `ListContainsCount`, `SimpleListContains`, `RegexListContains`, `CensorizedListContains`, and `ConcatStringLists`) in `skywatch_plugins/src/udfs/list.py`.

File-backed list UDFs (`ListContains`, `ListContainsCount`, `RegexListContains`, and `CensorizedListContains`) read `lists/<name>.yaml` under `OSPREY_RULES_PATH` (default `./example_rules/`) through `ListCache`. For example, `ListContains(list='example_domains', phrases=PostTextDomains)` reads `lists/example_domains.yaml`. When falling back to disk, `ListCache` concatenates `OSPREY_RULES_PATH` directly with `lists/<name>.yaml`, so custom `OSPREY_RULES_PATH` values need a trailing slash. Each list file is a plain YAML sequence of strings:

```yaml
# example_rules/lists/example_domains.yaml (lines 1-3)
- promo.example.invalid
- airdrop.example.invalid
- giveaway.example.invalid
```

Key matching semantics:

- `ListContains` and `ListContainsCount` default to `case_sensitive=False` and `word_boundaries=True`. `ListContains` caches entries in a `set[str]` and returns a matching entry string or `None` (which entry is returned is not deterministic when multiple entries match); `ListContainsCount` counts matching entry-and-phrase pairs.
- `RegexListContains` compiles each YAML entry in file order (case-insensitive by default), skips invalid patterns with a warning, and returns the first matching pattern string or `None`.
- `CensorizedListContains` normalizes obfuscated spellings (`plurals=False`, `word_boundaries`, `must_be_censorized=False`).
- `SimpleListContains` takes an inline SML list and a `cache_name` instead of reading a file.
- Missing, empty, or non-list YAML files fail open to an empty collection rather than failing evaluation.

List files are a ruleset file convention read directly by the list UDFs—they are **not** registered ruleset configuration sections, do not participate in `config/` deep-merging or schema validation, and do not affect the ruleset configuration hash.

## Labels

Labels store persistent state on entities across events. Create entity features with `EntityJson` or `Entity` (for example `UserId` and `AtUri` in `models/base.sml` and `models/record/base.sml`); custom Python UDFs can also return entities by declaring `EntityT` as their return type. Every label referenced by a rule must be declared in `config/labels.yaml`; see [Ruleset Configuration](configuration.md#labels).

### Read-source trust semantics

In the deployed async runtime, `HasLabel` reads from PostgreSQL through `AsyncLocalDbLabelsService` (backed by a shared Redis read cache), where `label-consumer` ingests labels from the labelers configured in `labelers.yaml`.

The worker resolves which labeler DIDs it trusts for `HasLabel` reads in strict order:

1. **`LABEL_VALUE_SOURCE_DIDS`** — a JSON array of valid DIDs (for example `["did:plc:..."]`). This variable configures **read-source trust only**, not emission identity; keep it aligned with `labelers.yaml`.
2. **`OSPREY_BLUESKY_LABELER_DID`** — if `LABEL_VALUE_SOURCE_DIDS` is unset, empty, or invalid, the worker falls back to trusting a valid `OSPREY_BLUESKY_LABELER_DID`.
3. **Fail closed to no trusted sources** — if neither yields a valid DID, the worker logs a warning and trusts no label sources, so every `HasLabel` call returns `False`.

When evaluating `HasLabel`:

- `HasLabel(entity=..., label='...')` with `labeler=None` (the default) matches a label issued by **any** trusted source.
- `HasLabel(entity=..., label='...', labeler='did:plc:...')` restricts the check to that specific trusted source.
- Passing a `labeler=` DID that is not in the trusted source list returns `False` and logs a warning.

For operator migration steps when updating trusted labeler DIDs, see [Migrate trusted label sources](https://github.com/skywatch-bsky/osprey-atproto/blob/main/README.md#migrate-trusted-label-sources).

### Label guards with `apply_if`

To avoid emitting duplicate labels on repeated events, define `HasLabel` checks and guard rules in a shared model file and pass them to `apply_if=`. Here is the full `example_rules/models/label_guards.sml`:

```python
# example_rules/models/label_guards.sml (lines 1-25)
Import(
  rules=[
    'models/base.sml',
  ],
)

HasExampleBulkFollowingLabel = HasLabel(entity=UserId, label='example-bulk-following')

HasExampleImpersonationLabel = HasLabel(entity=UserId, label='example-impersonation')

HasSkywatchIssuedExampleImpersonation = HasLabel(
  entity=UserId,
  label='example-impersonation',
  labeler='did:plc:e4elbtctnfqocyfcml6h2lf7',
)

NotHasExampleBulkFollowingLabelRule = Rule(
  when_all=[not HasExampleBulkFollowingLabel],
  description=f'User {UserId} does not have example-bulk-following label',
)

NotHasExampleImpersonationLabelRule = Rule(
  when_all=[not HasExampleImpersonationLabel],
  description=f'User {UserId} does not have example-impersonation label',
)
```

## Notable gotchas

### None values

Osprey distinguishes between an actual `None` value and a **failed node**, even though both are recorded as `None` in extracted features:

- **Actual `None` values** come from `Optional[T]` features—such as `JsonData(..., required=False)` annotated `Optional[T]` or a fail-open UDF like an unconfigured `ClassifierScore`. Static type checking rejects ordering comparisons (`<`, `<=`, `>`, `>=`) on `Optional[T]` unless you narrow with `!= None` / `== None` inside `and`/`or` or unwrap with `ResolveOptional`. When an ordering comparison executes with an actual `None` operand (for example, inside `OptField != None and OptField > 1`), it evaluates to `False`.
- **Failed nodes** occur when a non-optional `JsonData` or `EntityJson` with `required=False` finds no value or JSON `null` (raising `ExpectedUdfException`), when `ResolveOptional` has no `default_value` and receives `None`, or when a UDF raises at runtime. Downstream behavior depends on the operator:
  - `==` and `!=` map failed operands on either side to `None`, so `FailedField != None` evaluates to `False` and `FailedField == None` evaluates to `True`.
  - `in` and `not in` map a failed left operand to `None`.
  - `<`, `<=`, `>`, and `>=` do **not** accept failed operands—they propagate the failure instead of returning `False`.
  - `and` and `or` treat failed operands as `None` (falsy), so `or` can still evaluate to `True` if another branch is true.
- **Rule results**: `Rule(...)` takes `when_all: List[bool]` and always evaluates `all(when_all)` to `True` or `False`—`Rule.execute` never returns `None`. A rule's extracted feature is recorded as `None` only when evaluating a signal in `when_all` (or a feature interpolated in `description`) **fails**, causing `Rule` to skip execution and propagate failure to downstream rules that reference it. (In `WhenRules(rules_any=[...])`, failed rules are omitted from matching and recorded in `rules_failed` on the audit entry without blocking other matching rules in `rules_any`.)

```python
# Illustrative pseudocode (not a file in example_rules/)
# Optional[int]: missing path returns an actual None value
OptField: Optional[int] = JsonData(path='$.nonexistent', required=False)

# Evaluates to False (both `!=` and narrowed `>` handle actual None as False)
OptRule = Rule(
    when_all=[OptField != None and OptField > 1],
    description='OptField is greater than 1',
)

# Non-optional int with required=False: missing path fails silently
# (ExpectedUdfException) and records None in extracted features
MissingField: int = JsonData(path='$.nonexistent', required=False)

# Skips Rule execution and records None in extracted features:
# `>` propagates the failure from MissingField
ThresholdRule = Rule(
    when_all=[MissingField > 1],
    description='MissingField is greater than 1',
)

# Also skips execution and records None because ThresholdRule failed
DownstreamRule = Rule(
    when_all=[ThresholdRule],
    description='ThresholdRule matched',
)
```

When you have an `Optional[T]` value and need a concrete fallback—such as comparing an `Optional[float]` classifier score against a numeric threshold—unwrap it with `ResolveOptional` and guard on `!= None`, as `example_rules/rules/record/post/hate_score_rule.sml` does:

```python
# example_rules/rules/record/post/hate_score_rule.sml (lines 15-28)
ExampleHateScoreUnwrapped: float = ResolveOptional(
  optional_value=ExampleHateScore,
  default_value=0.0,
)

HateScoredPostRule = Rule(
  when_all=[
    IsCreate,
    PostText != '',
    ExampleHateScore != None,
    ExampleHateScoreUnwrapped > 0.9,
  ],
  description=f'Post by {Handle} scored {ExampleHateScoreUnwrapped} by the example hate-speech classifier',
)
```

### `Import` vs `Require`

`Import(rules=[...])` brings features and rules defined in other files into the current file's scope—typically shared models. `Require(rule=..., require_if=...)` controls whether another SML file runs at all for the current event.

Use `require_if=` (and `when_all=` gates on UDFs like `ClassifierScore` or `SkywatchDetectLanguage`) to skip expensive or inapplicable rule files before they execute. Here is how `example_rules/rules/record/index.sml` dispatches post and profile rules only on create/update commits for those collections:

```python
# example_rules/rules/record/index.sml (lines 8-16)
Require(
  rule='rules/record/post/index.sml',
  require_if=(IsCreate or IsUpdate) and Collection == 'app.bsky.feed.post',
)

Require(
  rule='rules/record/profile/index.sml',
  require_if=(IsCreate or IsUpdate) and Collection == 'app.bsky.actor.profile',
)
```

<!-- fmt: on -->

---

Continue to [Examples](examples.md) for a complete walkthrough of `example_rules/`.
