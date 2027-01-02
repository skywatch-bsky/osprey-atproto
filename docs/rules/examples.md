# Examples

The default public ruleset in [`example_rules/`](https://github.com/skywatch-bsky/osprey-atproto/blob/main/example_rules/README.md) demonstrates every rule-language capability, wired and reachable from `main.sml`. Every SML and YAML snippet on this page comes verbatim from `example_rules/`. For a one-line summary of every capability and file, see the capability matrix in [`example_rules/README.md`](https://github.com/skywatch-bsky/osprey-atproto/blob/main/example_rules/README.md); for how YAML files in `config/` are discovered, merged, and validated, see [Ruleset Configuration](configuration.md).

**Fiction and live-rule disclosure:** the pattern and list content in `example_rules/` is fictional (`example.invalid` domains and invented terms that cannot match real traffic), **except for two rule families that are live by design**: the language-detection rule labels unambiguous French posts, and the velocity rules fire on real event bursts. Run `example_rules/` with placeholder Ozone credentials (or through `./scripts/smoke_public_boot.sh`, which dead-ends emission at a local address); with live emission credentials configured, those rules would emit `example-*` labels on real traffic.

## Layout and dispatch chain

Evaluation starts at `example_rules/main.sml`, which imports the shared base model and hands off to `rules/index.sml`:

<!-- fmt: off -->

```python
# example_rules/main.sml (lines 1-3)
Import(rules=['models/base.sml'])

Require(rule='rules/index.sml')
```

`example_rules/rules/index.sml` separates AT Protocol firehose events into three top-level families: repository record commits (`IsOperation`), `#identity` updates, and `#account` status events:

```python
# example_rules/rules/index.sml (lines 1-20)
Import(
  rules=[
    'models/base.sml',
  ],
)

Require(
  rule='rules/record/index.sml',
  require_if=IsOperation,
)

Require(
  rule='rules/identity/index.sml',
  require_if=ActionName == 'identity',
)

Require(
  rule='rules/account/index.sml',
  require_if=ActionName == 'account',
)
```

For record commits, `example_rules/rules/record/index.sml` dispatches by operation kind (`IsCreate`, `IsUpdate`) and AT Protocol `Collection`:

```python
# example_rules/rules/record/index.sml (lines 1-26)
Import(
  rules=[
    'models/base.sml',
    'models/record/base.sml',
  ],
)

Require(
  rule='rules/record/post/index.sml',
  require_if=(IsCreate or IsUpdate) and Collection == 'app.bsky.feed.post',
)

Require(
  rule='rules/record/profile/index.sml',
  require_if=(IsCreate or IsUpdate) and Collection == 'app.bsky.actor.profile',
)

Require(
  rule='rules/record/follow/index.sml',
  require_if=(IsCreate or IsUpdate) and Collection == 'app.bsky.graph.follow',
)

Require(
  rule='rules/record/repost/index.sml',
  require_if=IsCreate and Collection == 'app.bsky.feed.repost',
)
```

The remaining `Require` blocks in `example_rules/rules/record/index.sml` dispatch `like`, `block`, `list`, `listitem`, `starterpack`, `link` (`app.bsky.actor.link`), and `social.grain.actor.profile` (`grain`) collections the same way.

## Models

Models extract AT Protocol payload fields once so rules can import them without redefining names:

- `example_rules/models/base.sml` extracts envelope entities (`UserId` from `$.did`, `Handle` from `$.eventMetadata.handle`, `PdsHost` from `$.eventMetadata.pdsHost`), profile metadata, `OperationKind` (`$.operation.action`), `AccountEventStatus` (`$.account.status`), and time constants (`Second`, `Minute`, `FiveMinute`, `TenMinute`, `ThirtyMinute`, `Hour`, `Day`, `Week`).
- `example_rules/models/record/base.sml` adds fields common to all record operations and constructs the `AtUri` entity from `UserId` and `Path`:

```python
# example_rules/models/record/base.sml (lines 7-27)
IsCreate = OperationKind == 'create'
IsUpdate = OperationKind == 'update'
IsDelete = OperationKind == 'delete'

Collection: str = JsonData(
  path='$.operation.collection',
)

Path: str = JsonData(
  path='$.operation.path',
)

_UserIdResolved: str = ResolveOptional(optional_value=UserId)
AtUri: Entity[str] = Entity(
  type='AtUri',
  id=f'at://{_UserIdResolved}/{Path}',
)

Cid: str = JsonData(
  path='$.operation.cid',
)
```

- `example_rules/models/identity.sml` extracts `$.identity.handle` for `#identity` events, where record fields are absent:

```python
# example_rules/models/identity.sml (lines 4-8)
IdentityEventHandle: str = JsonData(
  path='$.identity.handle',
  required=False,
  coerce_type=True,
)
```

- `example_rules/models/record/*.sml` extracts collection-specific fields (for example `PostText`, `PostTextCleaned`, `PostTextUrls`, and `PostTextDomains` in `example_rules/models/record/post.sml`, and `LinkUrl` from `$.operation.record.url` in `example_rules/models/record/link.sml`).
- `example_rules/models/example_patterns.sml` holds shared regex constants imported across rule files:

```python
# example_rules/models/example_patterns.sml (lines 6-8)
ExamplecoinPattern = r'examplecoin[-\s]?(airdrop|giveaway)'

ExampleImpersonationHandlePattern = r'^(official|support|admin)\.example\.invalid$'
```

- `example_rules/models/label_guards.sml` defines shared `HasLabel` lookups and `NotHas*Rule` guards (see [Labels as state](#labels-as-state) below).

## Capability walkthrough

### Plain pattern rules

`example_rules/rules/record/post/pattern_rule.sml` composes four guards inside `when_all`: operation kind (`IsCreate`), non-empty text, a disjunction (`or`) combining inline `RegexMatch(..., case_insensitive=True)` with `ListContains(...) != None`, and a negated label check (`not HasExampleBulkFollowingLabel`):

```python
# example_rules/rules/record/post/pattern_rule.sml (lines 1-39)
Import(
  rules=[
    'models/base.sml',
    'models/example_patterns.sml',
    'models/label_guards.sml',
    'models/record/base.sml',
    'models/record/post.sml',
  ],
)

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

WhenRules(
  rules_any=[PostSpamPatternMatchedRule],
  then=[
    AtprotoLabel(
      entity=AtUri,
      cid=Cid,
      label='example-spam',
      comment=f'Example spam pattern matched in post by {Handle}\n\nAtUri: {AtUri}\n\nPost: "{PostText}"',
      expiration_in_hours=168,
    ),
  ],
)
```

### Velocity and counting

`example_rules/rules/record/follow/velocity_rule.sml` uses `IncrementWindow` with a kebab-case f-string key scoped to `UserId` and a `5 * Minute` window from `models/base.sml`. Window counters live in Redis, part of the Compose stack. If Redis is unreachable, counting cannot work, so the counters fail open and return `0`. When `ExampleBulkFollowRule` matches, two `WhenRules` blocks emit an `AtprotoLabel` and an `AtprotoList` effect, both with `apply_if=NotHasExampleBulkFollowingLabelRule`, which suppresses the effects while the account already carries the label:

```python
# example_rules/rules/record/follow/velocity_rule.sml (lines 10-46)
ExampleFollowCount5m = IncrementWindow(
  key=f'example-follow-ct-5m-{UserId}',
  window_seconds=5 * Minute,
  when_all=[IsCreate],
)

ExampleBulkFollowRule = Rule(
  when_all=[
    ExampleFollowCount5m == 5,
    not HasExampleBulkFollowingLabel,
  ],
  description=f'Example bulk following: {Handle} followed 5 accounts in 5 minutes',
)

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

The other velocity rules (`post/velocity_rule.sml`, `repost/velocity_rule.sml`, `like/burst_rule.sml`, `block/mass_block_rule.sml`, and `listitem/velocity_rule.sml`) follow the same `IncrementWindow` pattern with collection-specific keys and thresholds.

### List-backed matching

`ListContains` (see `pattern_rule.sml` above) matches entries from a YAML list with word boundaries by default, while `CensorizedListContains` normalizes obfuscated spellings and optionally matches plurals. `example_rules/rules/record/list/name_rule.sml` checks `ListNameCleaned` against `lists/example_spam_terms.yaml`:

```python
# example_rules/rules/record/list/name_rule.sml (lines 9-33)
SpamTermListNameRule = Rule(
  when_all=[
    IsCreate or IsUpdate,
    ListName != '',
    CensorizedListContains(
      list='example_spam_terms',
      plurals=True,
      phrases=[ListNameCleaned],
    ) != None,
  ],
  description=f'Spam term in list name created by {Handle}: "{ListName}"',
)

WhenRules(
  rules_any=[SpamTermListNameRule],
  then=[
    AtprotoLabel(
      entity=AtUri,
      cid=Cid,
      label='example-list-name-match',
      comment=f'Spam term found in list name by {Handle}: "{ListName}"',
      expiration_in_hours=168,
    ),
  ],
)
```

The list UDFs read the YAML files under `lists/` directly; they are plain YAML sequences, not registered ruleset configuration sections (see [List-backed matching](index.md#list-backed-matching)):

```yaml
# example_rules/lists/example_domains.yaml (lines 1-3)
- promo.example.invalid
- airdrop.example.invalid
- giveaway.example.invalid
```

`example_rules/rules/record/link/host_rule.sml` adds whole-label hostname matching for `app.bsky.actor.link` records. The rule parses the record's `url` field as one entire destination, so only the destination host can match:

```python
# example_rules/rules/record/link/host_rule.sml (lines 9-42)
LinkDomains: List[str] = ExtractDomains(s=LinkUrl, input_is_url=True, normalize_defanged=True)

LinkHostMatch: Optional[str] = ListContainsHost(
  list='example_domains',
  phrases=LinkDomains,
  match_subdomains=True,
)

LinkHostMatchedHost: str = ResolveOptional(
  optional_value=LinkHostMatch,
  default_value='',
)

ActorLinkHostMatchedRule = Rule(
  when_all=[
    IsCreate or IsUpdate,
    LinkUrl != '',
    LinkHostMatchedHost != '',
  ],
  description=f'Actor-link destination host {LinkHostMatchedHost} is on the example host list by {Handle}',
)

WhenRules(
  rules_any=[ActorLinkHostMatchedRule],
  then=[
    AtprotoLabel(
      entity=AtUri,
      cid=Cid,
      label='example-link-domain',
      comment=f"Actor-link destination host {LinkHostMatchedHost} is on the example host list\n\nAtUri: {AtUri}\n\nUrl: {LinkUrl}",
      expiration_in_hours=168,
    ),
  ],
)
```

With this composition, Osprey labels an actor-link record whose destination is a listed host or one of the host's subdomains; `notairdrop.example.invalid`, `airdrop.example.invalid.evil.invalid`, and destinations that hide the listed host in a path or query produce no label. See [Host matching with ListContainsHost](index.md#host-matching-with-listcontainshost) for the matching and extraction contract.

### `ClassifierScore` variants

`ClassifierScore` invokes classifiers declared in `example_rules/config/classifiers.yaml` (see [Classifiers](configuration.md#classifiers) and [`skywatch_plugins/docs/classifiers.md`](https://github.com/skywatch-bsky/osprey-atproto/blob/main/skywatch_plugins/docs/classifiers.md)). All four classifier rules in `example_rules/` stay inert until you activate their backend, and each gates the call with `when_all=[IsCreate, ...]` so irrelevant events skip inference:

- **Local checkpoints:** `example_rules/rules/record/post/hate_score_rule.sml` (`example-hate`) and `example_rules/rules/record/starterpack/spam_title_rule.sml` (`example-spam-title`) remain inert until you stage their checkpoints under `models/<classifier-id>/` (see [`models/README.md`](https://github.com/skywatch-bsky/osprey-atproto/blob/main/models/README.md)).
- **Remote backends:** `example_rules/rules/record/post/shield_rule.sml` (`llm` backend, `example-shield-intolerance`) and `example_rules/rules/record/post/jev_classifier_rule.sml` (`systemone` backend, `example-jev-intolerance`) remain inert until you set `base_url` in `config/classifiers.yaml`, supplying any required key through the environment variable named by `api_key_env`.

Because `ClassifierScore` returns `Optional[float]` and fails open to `None`, each rule unwraps the score with `ResolveOptional` and guards on `!= None` before comparing against a threshold:

```python
# example_rules/rules/record/post/hate_score_rule.sml (lines 9-28)
ExampleHateScore: Optional[float] = ClassifierScore(
  classifier_id='example-hate',
  text=PostTextCleaned,
  when_all=[IsCreate, PostText != ''],
)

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

Remote classifier rules use the same SML call shape; only the `classifier_id` and its `config/classifiers.yaml` entry differ:

```python
# example_rules/rules/record/post/shield_rule.sml (lines 9-28)
ExampleShieldIntoleranceScore: Optional[float] = ClassifierScore(
  classifier_id='example-shield-intolerance',
  text=PostText,
  when_all=[IsCreate, PostText != ''],
)

ExampleShieldIntoleranceScoreUnwrapped: float = ResolveOptional(
  optional_value=ExampleShieldIntoleranceScore,
  default_value=0.0,
)

ShieldFlaggedPostRule = Rule(
  when_all=[
    IsCreate,
    PostText != '',
    ExampleShieldIntoleranceScore != None,
    ExampleShieldIntoleranceScoreUnwrapped > 0.85,
  ],
  description=f'Post by {Handle} flagged by the example safety classifier (score={ExampleShieldIntoleranceScoreUnwrapped})',
)
```

### Language detection (`SkywatchDetectLanguage`)

`example_rules/rules/record/post/lang_detect_rule.sml` is **active by default**: language detection runs inside Osprey with no extra setup (`OSPREY_LANG_MIN_CONFIDENCE` sets the minimum confidence; see [`skywatch_plugins/docs/language-detection.md`](https://github.com/skywatch-bsky/osprey-atproto/blob/main/skywatch_plugins/docs/language-detection.md)). This rule is one of the two live-by-design rule families:

```python
# example_rules/rules/record/post/lang_detect_rule.sml (lines 1-36)
Import(
  rules=[
    'models/base.sml',
    'models/record/base.sml',
    'models/record/post.sml',
  ],
)

PostLanguage: Optional[str] = SkywatchDetectLanguage(
  text=PostText,
  when_all=[IsCreate, PostText != ''],
)

PostLanguageIsFrench = PostLanguage == 'fr'

FrenchPostRule = Rule(
  when_all=[
    IsCreate,
    PostText != '',
    PostLanguageIsFrench,
  ],
  description=f'Post by {Handle} detected as French: "{PostText}"',
)

WhenRules(
  rules_any=[FrenchPostRule],
  then=[
    AtprotoLabel(
      entity=AtUri,
      cid=Cid,
      label='example-french',
      comment=f'Post by {Handle} detected as French (language detection is active by default)',
      expiration_in_hours=None,
    ),
  ],
)
```

### Identity events and `SIGNAL-ONLY` rules

Non-record events do not carry `$.operation.*` fields, so `rules/index.sml` routes them to separate directories with their own models.

`example_rules/rules/identity/impersonation_handle.sml` runs only on `ActionName == 'identity'` events and reads `IdentityEventHandle` from `models/identity.sml`:

```python
# example_rules/rules/identity/impersonation_handle.sml (lines 10-32)
ImpersonationHandleRule = Rule(
  when_all=[
    RegexMatch(
      target=IdentityEventHandle,
      pattern=ExampleImpersonationHandlePattern,
      case_insensitive=True,
    ),
  ],
  description=f'Impersonation-style handle registered: {IdentityEventHandle} ({UserId})',
)

WhenRules(
  rules_any=[ImpersonationHandleRule],
  then=[
    AtprotoLabel(
      entity=UserId,
      label='example-impersonation',
      comment=f'Handle {IdentityEventHandle} matches the example impersonation pattern',
      expiration_in_hours=None,
      apply_if=NotHasExampleImpersonationLabelRule,
    ),
  ],
)
```

`example_rules/rules/account/index.sml` demonstrates the `SIGNAL-ONLY` idiom: `AccountStatusSignalRule` evaluates `AccountEventStatus != None`, so Osprey records takedown and suspension events in ClickHouse. The ruleset deliberately leaves the rule out of `WhenRules`, so Osprey emits no label effect:

```python
# example_rules/rules/account/index.sml (lines 8-13)
AccountStatusSignalRule = Rule(
  when_all=[
    AccountEventStatus != None,
  ],
  description=f'Account status event for {UserId}',
)
```

## Labels as state

Rules cannot inspect previous events directly, so labels carry state across events and across event types. `example_rules/models/label_guards.sml` defines both an any-trusted-source check (`HasExampleImpersonationLabel`) and a source-restricted check (`HasSkywatchIssuedExampleImpersonation` with `labeler=`):

```python
# example_rules/models/label_guards.sml (lines 7-25)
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

`example_rules/rules/record/profile/display_name_rule.sml` consumes that label on a completely different event type (`app.bsky.actor.profile`): once an account carries the `example-impersonation` label from the specific trusted source named in the guard, updating its display name with an impersonation term triggers `example-profile-list-match`:

```python
# example_rules/rules/record/profile/display_name_rule.sml (lines 10-33)
ImpersonationTermProfileRule = Rule(
  when_all=[
    IsCreate or IsUpdate,
    HasSkywatchIssuedExampleImpersonation,
    CensorizedListContains(
      list='example_impersonation_terms',
      plurals=True,
      phrases=[ProfileDisplayNameCleaned],
    ) != None,
  ],
  description=f'Impersonation term in display name of {Handle}: "{ProfileDisplayName}"',
)

WhenRules(
  rules_any=[ImpersonationTermProfileRule],
  then=[
    AtprotoLabel(
      entity=UserId,
      label='example-profile-list-match',
      comment=f'Impersonation term in display name of {Handle} (profile update), gated on a skywatch.blue-issued example-impersonation label',
      expiration_in_hours=168,
    ),
  ],
)
```

The ruleset declares every label these rules emit or check in `example_rules/config/labels.yaml`. Here is an excerpt:

```yaml
# example_rules/config/labels.yaml (lines 1-9)
labels:
  example-bulk-following:
    valid_for: [UserId]
    connotation: negative
    description: Example label emitted by the follow velocity rule when an account follows 5 accounts in 5 minutes.
  example-french:
    valid_for: [AtUri]
    connotation: neutral
    description: Example label emitted by the language-detection rule on unambiguous French posts (detection is active by default).
```

For the full `HasLabel` trusted-source resolution order (`LABEL_VALUE_SOURCE_DIDS`, then `OSPREY_BLUESKY_LABELER_DID`, then no trusted sources), see [Labels](index.md#labels). For how `config/labels.yaml` is validated, see [Ruleset Configuration](configuration.md#labels).

## Multi-file organization

Each collection directory keeps an `index.sml` that imports only the models its rules need and requires each rule file in that collection. `example_rules/rules/record/post/index.sml` wires all six post rule files together:

```python
# example_rules/rules/record/post/index.sml (lines 1-14)
Import(
  rules=[
    'models/base.sml',
    'models/record/base.sml',
    'models/record/post.sml',
  ],
)

Require(rule='rules/record/post/pattern_rule.sml')
Require(rule='rules/record/post/velocity_rule.sml')
Require(rule='rules/record/post/lang_detect_rule.sml')
Require(rule='rules/record/post/hate_score_rule.sml')
Require(rule='rules/record/post/shield_rule.sml')
Require(rule='rules/record/post/jev_classifier_rule.sml')
```

<!-- fmt: on -->

Because `rules/record/index.sml` gates `rules/record/post/index.sml` on `(IsCreate or IsUpdate) and Collection == 'app.bsky.feed.post'`, none of these six files execute on follows, likes, or identity updates.

## Validating a ruleset

Validate syntax, static types, UDF signatures, and `config/` schemas from the repository root without pushing or booting the stack:

```bash
uv run osprey-cli push-rules example_rules --dry-run
```

The contract suite in `tests/test_example_rules.py` runs the same validation alongside reachability and coverage checks:

```bash
uv run pytest tests/test_example_rules.py
```

To verify end-to-end execution against the AT Protocol fixture set in `example_data/atproto_fixtures.py` in full Docker isolation, run:

```bash
./scripts/smoke_public_boot.sh
```

## Using your own ruleset

The tracked `docker-compose.yaml.example` mounts `./example_rules` and sets `OSPREY_RULES_PATH=./example_rules/`. To run a custom ruleset without editing tracked compose files, create a local gitignored `docker-compose.override.yaml` that bind-mounts your rules directory into the worker container and points `OSPREY_RULES_PATH` at that path.

Your ruleset needs the same minimum structure as `example_rules/`: a `main.sml` entry point, model files for the events you consume, and a `config/labels.yaml` declaring every label your rules emit or check. See [Ruleset Configuration](configuration.md) for the configuration file rules, or [Integrations](../integration/integrations.md) when your rules need a custom Python UDF.
