# Rule Development

Rules tell Osprey what patterns to detect in AT Protocol events and what moderation effects to emit when they match. You write rules in SML ("Some Madeup Language"), Osprey's restricted Python rule language (see [Why SML](why-sml.md) for the safety and validation rationale), and organize them into a ruleset with models, rule files, and YAML configuration.

## Creating rules

SML is a restricted subset of Python. You can write rules that apply to every incoming event or gate them to a specific AT Protocol event family and collection.

On its own, a `Rule(...)` definition only computes a boolean feature. Without a `WhenRules(...)` block referencing the rule, it emits no external effects; Osprey still records its result with the event's execution results in ClickHouse.

`Rule(...)` takes three parts:

- **Name (`RuleName = Rule(...)`)**: identifies the rule and becomes the boolean feature name Osprey records in ClickHouse execution results. Renaming an active rule disconnects new hits from historical query results under the old name.
- **Logic (`when_all=[...]`)**: a list of boolean signals (`List[bool]`): comparisons over features, label checks, UDF calls, or other rules. When all signals resolve, `Rule(...)` evaluates to `True` if every signal is true and `False` otherwise, so `Rule` itself never returns `None`. If evaluating a signal (or a feature interpolated in `description`) fails, for example because a field is absent or a UDF raises, the rule skips execution, the failure spreads to downstream rules that reference it, and Osprey records `None` for the rule's result; see [None values](#none-values).
- **Description (`description=f'...'`)**: a plain-language f-string interpolated with feature values; Osprey records it alongside the rule result and emitted effects.

Here is a real pattern rule from `example_rules/rules/record/post/pattern_rule.sml` (the sections below define the models and UDFs used here):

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

A ruleset separates feature extraction (`models/`) from rule logic (`rules/`), with `main.sml` at the root as the single entry point. The public ruleset in [`example_rules/`](https://github.com/skywatch-bsky/osprey-atproto/blob/main/example_rules/README.md) uses this layout; [Examples](examples.md) walks through the public ruleset file by file:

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
│       ├── link.sml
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
        └── ... (follow/, profile/, like/, link/, repost/, block/, list/, listitem/, starterpack/, grain/)
```

`main.sml` imports shared models and requires `rules/index.sml`. Each subdirectory keeps an `index.sml` that conditionally loads child rule files with `Require(..., require_if=...)`. Dispatching by event family (`record`, `identity`, `account`) and then by AT Protocol collection (`app.bsky.feed.post`, `app.bsky.actor.profile`, and so on) ensures post rules only execute on post events where post fields exist.

## Models

A model extracts features from the incoming event's JSON payload using `JsonData` and `EntityJson` (or constructs composite entities with `Entity`). `required=False` tells Osprey the path may be absent or `null`: without the flag, a missing path fails the feature. Annotate the feature `Optional[T]` to get an actual `None` value when the path is absent; a non-optional annotation instead turns absence into a failed feature (see [None values](#none-values)). Set `coerce_type=True` to convert mismatched JSON types to the annotated SML type.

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

- `models/base.sml`: envelope-level entities (`UserId`, `Handle`, `PdsHost`), action metadata, and shared time constants.
- `models/record/base.sml`: fields shared by all repository record commits (`IsCreate`, `IsUpdate`, `IsDelete`, `Collection`, `Path`, `Cid`, and the constructed `AtUri` entity).
- `models/record/<collection>.sml`: fields specific to one AT Protocol collection (post, profile, follow, like, repost, block, list, listitem, starterpack, grain).
- `models/identity.sml`: fields present only on `#identity` events (`$.identity.handle`).
- `models/<topic>_patterns.sml`: bare regex and pattern constants shared across rule files (for example, `example_rules/models/example_patterns.sml` defines `ExamplecoinPattern`, used by the opening rule above).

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

`WhenRules()` binds rules to effects: when any rule listed in `rules_any` evaluates to `True`, Osprey records and schedules every effect in `then`. Place `WhenRules()` after the rules it references.

Moderation rules primarily emit AT Protocol effect UDFs: `AtprotoLabel` (with `entity`, `cid`, `label`, `comment`, `expiration_in_hours`, `neg` to remove a label instead of adding it, and `apply_if`) and `AtprotoList` (`did`, `list_uri`, `apply_if`), alongside the standard effects `LabelAdd`, `LabelRemove`, and `DeclareVerdict`. Here is a real pair of `WhenRules()` blocks from `example_rules/rules/record/follow/velocity_rule.sml`:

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

If you want Osprey to record a rule's boolean result in ClickHouse without emitting any external moderation action, leave the rule out of `WhenRules()`. `example_rules/rules/account/index.sml` demonstrates this `SIGNAL-ONLY` idiom with `AccountStatusSignalRule`.

After rule evaluation, output sinks persist execution results and deliver effects. See [Data Flow](../integration/data-flow.md) and [Integrations](../integration/integrations.md) for how sinks are wired.

## User Defined Functions (UDFs)

The functions you call in SML, such as `Rule`, `JsonData`, `RegexMatch`, and `ClassifierScore`, are UDFs: Python functions Osprey exposes to rules. The core UDFs ship with the engine and fall into these groups:

- **Rule structure**: `Rule` declares a rule, `WhenRules` binds rules to effects, and `Import`/`Require` wire ruleset files together.
- **Feature extraction**: `JsonData`, `EntityJson`, `Entity`, and `ResolveOptional` build features from the event payload, and `GetActionName` returns the action name of the event being processed.
- **Text, list, and time helpers**: `RegexMatch`, `ListLength`, `ListRead`, `ListSort`, `TimeDelta`, and `TimeSince`.
- **Hashing and experiments**: `HashMd5`, `HashSha1`, `HashSha256`, `HashSha512`, `Experiment`, and `ExperimentWhen`.
- **Lookups**: `HasLabel` checks the labels Osprey has stored for an entity, and `MXLookup` checks a domain's DNS mail-exchange records.
- **Effects**: `LabelAdd`, `LabelRemove`, and `DeclareVerdict` record moderation outcomes for output sinks to deliver.

On top of those, the AT Protocol UDF families you will use most often are:

- **Classifiers (`ClassifierScore`)**: scores text through a classifier declared in `config/classifiers.yaml` (`local`, `http`, `systemone`, or `llm` backends). Returns `Optional[float]` and fails open to `None` when a classifier is unconfigured, its checkpoint is missing, the backend is overloaded, or the backend errors. See [`skywatch_plugins/docs/classifiers.md`](https://github.com/skywatch-bsky/osprey-atproto/blob/main/skywatch_plugins/docs/classifiers.md).
- **Language detection (`SkywatchDetectLanguage`)**: identifies the language of text and returns an ISO language code or `None`. Detection runs inside Osprey with no separate model setup; `OSPREY_LANG_MIN_CONFIDENCE` sets the minimum confidence. See [`skywatch_plugins/docs/language-detection.md`](https://github.com/skywatch-bsky/osprey-atproto/blob/main/skywatch_plugins/docs/language-detection.md).
- **Velocity and cache counters (`IncrementWindow`, `GetWindowCount`, `CacheGetStr`/`CacheGetInt`/`CacheGetFloat`, `CacheSetStr`/`CacheSetInt`/`CacheSetFloat`)**: sliding-window counters and key-value helpers that live in Redis, part of the Compose stack. When Redis is unreachable, window counters return `0`.
- **AT Protocol and text helpers**: `CleanString`, `Tokenize`, `ExtractUrls`, `ExtractDomains`, `ExtractListDomains`, `RootDomain`, `MentionsFromFacets`, `LinksFromFacets`, `TagsFromFacets`, `DidFromUri`, `TidTimestampSeconds`, `TidCreatedAtDriftSeconds`, and effect UDFs `AtprotoLabel`, `AtprotoList`, and `AtprotoTag`.

Run `uv run osprey-cli push-rules <rules_path> --dry-run` to check every UDF name and argument signature in your ruleset against the functions Osprey provides.

### List-backed matching

Osprey provides list-matching UDFs: `ListContains`, `ListContainsCount`, `SimpleListContains`, `RegexListContains`, `CensorizedListContains`, and `ListContainsHost`. A separate UDF, `ConcatStringLists`, combines lists into one value that the matching UDFs accept as their `phrases` argument.

File-backed list UDFs (`ListContains`, `ListContainsCount`, `RegexListContains`, `CensorizedListContains`, and `ListContainsHost`) read `lists/<name>.yaml` from the ruleset directory selected by `OSPREY_RULES_PATH` (default `./example_rules/`). For example, `ListContains(list='example_domains', phrases=PostTextDomains)` reads `lists/example_domains.yaml`. Osprey joins `lists/<name>.yaml` directly onto the value of `OSPREY_RULES_PATH`; a path without a trailing slash cannot resolve list files. Give `OSPREY_RULES_PATH` a trailing slash (for example `./my_rules/`). Each list file is a plain YAML sequence of strings:

```yaml
# example_rules/lists/example_domains.yaml (lines 1-3)
- promo.example.invalid
- airdrop.example.invalid
- giveaway.example.invalid
```

Key matching semantics:

- `ListContains` and `ListContainsCount` default to `case_sensitive=False` and `word_boundaries=True`. `ListContains` returns a matching entry string or `None`; when multiple entries match, Osprey does not guarantee which one it returns. `ListContainsCount` counts matching entry-and-phrase pairs.
- `RegexListContains` treats each YAML entry as a case-insensitive regular expression by default and tries entries in file order. It skips invalid patterns with a warning and returns the first matching pattern string or `None`.
- `CensorizedListContains` normalizes obfuscated spellings (`plurals=False`, `word_boundaries`, `must_be_censorized=False` by default).
- `SimpleListContains` takes an inline SML list and a `cache_name` instead of reading a file.
- A missing, empty, or non-list YAML file yields an empty collection instead of failing evaluation.

List files are a ruleset file convention that the list UDFs read directly. They are not registered ruleset configuration sections: they do not participate in `config/` discovery, schema validation, or deep merging, and they do not affect the ruleset configuration hash. See [Ruleset Configuration](configuration.md).

#### Host matching with `ListContainsHost`

`ListContainsHost` matches bare DNS hostnames against a YAML list by complete labels. A listed `joyjak.st` matches `sub.joyjak.st` and never `notjoyjak.st` or `joyjak.st.evil.invalid`, because `notjoyjak.st` contains the entry as text and `joyjak.st.evil.invalid` carries extra labels the list does not name. The UDF returns the matched entry string or `None`; when several entries match one host, it returns the most specific (longest) entry.

Phrases and list entries must be bare hostnames: a valid ASCII DNS name of at least two labels (punycode labels work; Osprey rejects Unicode hostnames and IP addresses such as `1.2.3.4`). Osprey normalizes ASCII case and one trailing root dot, and skips invalid or non-string entries individually: one malformed entry never disables the valid entries beside it. The optional `match_subdomains` argument defaults to `True`; set it to `False` to require exact equality between phrase and entry.

Matching a URL destination safely requires whole-URL extraction. Give `ExtractDomains` the `input_is_url=True` argument so it parses the entire input as one destination and returns only its hostname. A username that looks like a listed host stays a username, a port never becomes part of the host, and whole-URL mode retains `www.` so subdomain matching can still apply. Text outside the hostname (path, query, fragment) cannot produce a match. With `input_is_url=False`, `ExtractDomains` keeps its legacy behavior: it scans free text for URL-shaped substrings, which cannot tell a destination from quoted text.

`normalize_defanged=True` rewrites the defang forms `hxxp://`/`hxxps://` and literal `[.]`/`(.)` before extraction. In whole-URL mode the scheme rewrite happens only at the start and the dot rewrite only inside the authority, so a defanged hostname encoded in the path or query stays non-matching. Normalization is off by default.

The public ruleset composes `ListContainsHost` with whole-URL extraction and defang normalization for the `app.bsky.actor.link` record:

```sml
# example_rules/rules/record/link/host_rule.sml (lines 9-15)
LinkDomains: List[str] = ExtractDomains(s=LinkUrl, input_is_url=True, normalize_defanged=True)

LinkHostMatch: Optional[str] = ListContainsHost(
  list='example_domains',
  phrases=LinkDomains,
  match_subdomains=True,
)
```

If you feed legacy free-text `ExtractDomains` output into `ListContainsHost`, the UDF still evaluates only bare-hostname phrases; the extraction itself scans text, so use whole-URL mode for destination decisions. The security properties of this composition apply to `ListContainsHost` with `input_is_url=True`, not to legacy free-text extraction in general.

## Labels

Labels store persistent state on entities across events. Create entity features with `EntityJson` or `Entity` (for example `UserId` and `AtUri` in `models/base.sml` and `models/record/base.sml`); custom Python UDFs can also return entities by declaring `EntityT` as their return type. Declare every label a rule references in `config/labels.yaml`; see [Ruleset Configuration](configuration.md#labels).

### Read-source trust semantics

`HasLabel` reads the labels Osprey has stored for an entity. In the Compose stack, the `label-consumer` service ingests labels from the labelers configured in `labelers.yaml` into the label store Osprey reads.

Osprey resolves which labeler DIDs it trusts for `HasLabel` reads in this order:

1. **`LABEL_VALUE_SOURCE_DIDS`**: a JSON array of valid DIDs (for example `["did:plc:..."]`). This variable configures read-source trust only, not emission identity; keep it aligned with `labelers.yaml`.
2. **`OSPREY_BLUESKY_LABELER_DID`**: if `LABEL_VALUE_SOURCE_DIDS` is unset, empty, or invalid, Osprey falls back to trusting a valid `OSPREY_BLUESKY_LABELER_DID`.
3. **No trusted sources**: if neither yields a valid DID, Osprey logs a warning and trusts no label sources, so every `HasLabel` call returns `False`.

When evaluating `HasLabel`:

- `HasLabel(entity=..., label='...')` with `labeler=None` (the default) matches a label issued by any trusted source.
- `HasLabel(entity=..., label='...', labeler='did:plc:...')` restricts the check to that specific trusted source.
- A `labeler=` DID outside the trusted source list returns `False` and logs a warning.

For migration steps when updating trusted labeler DIDs, see [Migrate trusted label sources](https://github.com/skywatch-bsky/osprey-atproto/blob/main/README.md#migrate-trusted-label-sources).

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

Osprey distinguishes between an actual `None` value and a **failed feature**, even though Osprey records both as `None` in extracted features:

- **Actual `None` values** come from `Optional[T]` features, such as a `JsonData(..., required=False)` feature annotated `Optional[T]` or a fail-open UDF like an unconfigured `ClassifierScore`. Static type checking rejects ordering comparisons (`<`, `<=`, `>`, `>=`) on `Optional[T]` unless you narrow with `!= None` / `== None` inside `and`/`or` or unwrap with `ResolveOptional`. When an ordering comparison executes with an actual `None` operand (for example, inside `OptField != None and OptField > 1`), the comparison evaluates to `False`.
- **Failed features** occur when a non-optional `JsonData` or `EntityJson` feature with `required=False` finds no value or JSON `null`, when `ResolveOptional` has no `default_value` and receives `None`, or when a UDF raises at runtime. Each operator handles failed operands differently:
  - `==` and `!=` map failed operands on either side to `None`, so `FailedField != None` evaluates to `False` and `FailedField == None` evaluates to `True`.
  - `in` and `not in` map a failed left operand to `None`.
  - `<`, `<=`, `>`, and `>=` do not accept failed operands; they propagate the failure instead of returning `False`.
  - `and` and `or` treat failed operands as `None` (falsy), so `or` can still evaluate to `True` if another branch is true.
- **Rule results**: `Rule(...)` takes `when_all: List[bool]` and always evaluates `all(when_all)` to `True` or `False`, so a rule result is never `None`. Osprey records `None` for a rule's feature only when evaluating a signal in `when_all` (or a feature interpolated in `description`) fails; the rule then skips execution, and downstream rules that reference the failed rule skip too. In `WhenRules(rules_any=[...])`, Osprey omits failed rules from matching, records them in `rules_failed` on the audit entry, and does not block other matching rules in `rules_any`.

```python
# Illustrative pseudocode (not a file in example_rules/)
# Optional[int]: missing path returns an actual None value
OptField: Optional[int] = JsonData(path='$.nonexistent', required=False)

# Evaluates to False (both `!=` and narrowed `>` handle actual None as False)
OptRule = Rule(
    when_all=[OptField != None and OptField > 1],
    description='OptField is greater than 1',
)

# Non-optional int with required=False: missing path fails the feature
# and records None in extracted features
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

When you have an `Optional[T]` value and need a concrete fallback, such as comparing an `Optional[float]` classifier score against a numeric threshold, unwrap it with `ResolveOptional` and guard on `!= None`, as `example_rules/rules/record/post/hate_score_rule.sml` does:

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

`Import(rules=[...])` brings features and rules defined in other files into the current file's scope, typically shared models. `Require(rule=..., require_if=...)` controls whether another SML file runs at all for the current event.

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
