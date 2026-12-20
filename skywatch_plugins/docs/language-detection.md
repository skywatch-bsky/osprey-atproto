# Language detection in SML rules (`SkywatchDetectLanguage`)

`SkywatchDetectLanguage` classifies text with lingua (75 languages, FST
models embedded in the wheel, fully offline) and returns the lowercase
[ISO 639-1](https://en.wikipedia.org/wiki/ISO_639-1) code of the detected
language — `'en'`, `'fr'`, `'de'`, … (ISO 639-3 when a language has no
two-letter code). Its purpose is to let SML rules gate **English-only
lexicon rules** (slurs, hate speech) on *detected* language instead of the
client-declared `langs` field, which is absent on embed cards and
unreliable in general.

Motivating case: the French COP31 news post
`at://did:plc:uhsv3u2ewlchgh3uzzy3bjp2/app.bsky.feed.post/4blhmldch5ais` was
labeled `contains-slur` by `ContainsSlurEmbedPostRule` because the embed
card title "La « pire de toutes les COP » touche à sa fin sans accord et
avec un **retard** historique" contains "retard" (French for "delay") — an
English slur-list hit on a rule with no language gate at all.

Cost profile (dev-host measurements; `models/README.md` holds the full
tables and the heartbeat methodology, and is the authoritative record —
the figures below are the same snapshot): warm detection p50 ~0.9–1.7 ms /
p99 ~2–3 ms per call, genuinely-cold first-encounter max ~12–16 ms, one-time
lazy build ~0.1 s; identical texts are served from an in-process LRU memo
(4096 entries) without re-running the classifier, and a false `when_all`
gate skips inference entirely. Inputs are truncated to their first 8192
characters (detection is ngram-frequency-based — a prefix carries the
signal), bounding guard and inference cost on hostile record sizes.
Observed event-loop stalls through the single-worker thread bridge stay
under ~23 ms against a 50 ms budget.

## SML usage pattern

The model variables below (`PostTextCleaned`, `ProfileDescriptionCleaned`,
`IsCreate`, `Handle`, `AtUri`, `Cid`, …) come from ruleset model files. The
public exemplar defines them under `example_rules/models/` (for example
`record/post.sml` and `record/profile.sml`); see `example_rules/README.md`
for the ruleset layout.

The recipes below follow the ruleset model-file conventions shared by
`example_rules/` (the public exemplar) and operator rulesets: PascalCase,
no `_` prefix in shared model files (the `_` prefix is
file-local). Detection is deterministic, so these variables behave like any
other derived model field. **Every fenced `sml` block on this page is
extracted and compiled against the real engine by
`skywatch_plugins/tests/udfs/test_lang_detect.py::TestGuideExamplesCompile`** — they cannot
drift from what actually validates. Blocks tagged `sml-partial` are
illustrative edits that reference ruleset-internal variables and are not
compiled.

Post text:

```sml
PostTextLanguage = SkywatchDetectLanguage(
  text=PostTextCleaned,
  when_all=[IsCreate, PostText != ''],
)
PostTextLanguageUnwrapped: str = ResolveOptional(
  optional_value=PostTextLanguage,
  default_value='',
)
PostIsDetectedEnglish: bool = PostTextLanguageUnwrapped == 'en'
```

`SkywatchDetectLanguage` returns `Optional[str]`: a code on a confident
detection, `None` on any skip or failure (fail-open). **Unwrap with
`ResolveOptional` before comparing** — the UDF argument is a plain `str`
(`Optional` sources like `PostExternalTitle` must be unwrapped first), and
comparisons on the raw result must account for `None`.

Embed cards (title and description are classified separately — gate each
arm you want to gate):

```sml
PostExternalTitleUnwrapped: str = ResolveOptional(
  optional_value=PostExternalTitle,
  default_value='',
)
PostExternalTitleLanguage = SkywatchDetectLanguage(
  text=PostExternalTitleUnwrapped,
  when_all=[IsCreate, PostHasExternal, PostExternalTitleUnwrapped != ''],
)
PostExternalTitleLanguageUnwrapped: str = ResolveOptional(
  optional_value=PostExternalTitleLanguage,
  default_value='',
)
PostExternalTitleIsDetectedEnglish: bool = PostExternalTitleLanguageUnwrapped == 'en'

PostExternalDescriptionUnwrapped: str = ResolveOptional(
  optional_value=PostExternalDescription,
  default_value='',
)
PostExternalDescriptionLanguage = SkywatchDetectLanguage(
  text=PostExternalDescriptionUnwrapped,
  when_all=[IsCreate, PostHasExternal, PostExternalDescriptionUnwrapped != ''],
)
PostExternalDescriptionLanguageUnwrapped: str = ResolveOptional(
  optional_value=PostExternalDescriptionLanguage,
  default_value='',
)
PostExternalDescriptionIsDetectedEnglish: bool = PostExternalDescriptionLanguageUnwrapped == 'en'
```

Profiles:

```sml
ProfileDescriptionLanguage = SkywatchDetectLanguage(
  text=ProfileDescriptionCleaned,
  when_all=[IsCreate, ProfileDescription != ''],
)
ProfileDescriptionLanguageUnwrapped: str = ResolveOptional(
  optional_value=ProfileDescriptionLanguage,
  default_value='',
)
ProfileDescriptionIsDetectedEnglish: bool = ProfileDescriptionLanguageUnwrapped == 'en'
```

Wiring the gates into rules (signal-only example; both tags are swatch
signals, not labels):

```sml
PostTextLanguageKnown: bool = PostTextLanguage != None
PostIsDetectedNotEnglish: bool = PostTextLanguageKnown and PostTextLanguageUnwrapped != 'en'

DetectedEnglishContentRule = Rule(
  when_all=[
    PostIsDetectedEnglish
    or PostExternalTitleIsDetectedEnglish
    or PostExternalDescriptionIsDetectedEnglish
    or ProfileDescriptionIsDetectedEnglish,
  ],
  description=f'English-language content detected for {Handle}: {AtUri}',
)

WhenRules(
  rules_any=[DetectedEnglishContentRule],
  then=[
    AtprotoTag(
      entity=AtUri,
      cid=Cid,
      tag='sw:lang-en',
      comment=f'Detected English content by {Handle}',
    ),
  ],
)

DetectedNotEnglishPostRule = Rule(
  when_all=[PostIsDetectedNotEnglish],
  description=f'Detected non-English post text by {Handle}: {AtUri}',
)

WhenRules(
  rules_any=[DetectedNotEnglishPostRule],
  then=[
    AtprotoTag(
      entity=AtUri,
      cid=Cid,
      tag='sw:lang-not-en',
      comment=f'Detected non-English post text by {Handle}',
    ),
  ],
)
```

## Fail-open direction

`SkywatchDetectLanguage` fails open: a disabled flag, empty text, no
linguistic content (URL/mention/emoji-only), a false `when_all` item, a
saturated admission gate, an expired deadline, missing lingua, or any
inference error returns `None` — never a raised exception, never a
fabricated code. A low-confidence detection (below
`OSPREY_LANG_MIN_CONFIDENCE`) also returns `None`, with outcome
`low_confidence` in `lang_detect_evaluations`.

For an **equality gate** (`== 'en'`), fail-open is the direction you want:
`None` → `ResolveOptional` default `''` → the gate is `False` → the
English-gated rule **skips**. Fewer false positives, exactly the
French-COP31 embed-card class. The tradeoff: detection failures also skip
the rule (missed detections, not mislabels) — watch
`lang_detect_evaluations{outcome}` for the failure mix.

## The not-English footgun

`X != 'en'` is **True when detection failed** (the `''` default is not
`'en'`). If you write "detected as not English" naively —
`PostTextLanguageUnwrapped != 'en'` on its own — every failed detection
qualifies: the fail-open default `''` is not `'en'`, so the gate fires on
posts the UDF skipped entirely.

The correct form is in the wiring block above: pair the comparison with a
liveness probe on the RAW result —

- `PostTextLanguageKnown: bool = PostTextLanguage != None` — a live
  detection (`None` means detection did not happen; the `ResolveOptional`
  default is otherwise indistinguishable from a real detection).
- `PostIsDetectedNotEnglish: bool = PostTextLanguageKnown and
  PostTextLanguageUnwrapped != 'en'` — the first conjunct is what makes the
  second mean "detected as not English" rather than "not detected as
  English".

Apply the same pattern to every not-equal gate: embed-card and profile
arms need their own liveness probe on the raw language result. The wiring
block above demonstrates the post-text arm only.

## Recipes for the motivating fixes

These are rule edits in an operator ruleset — production rules live in the
separate private `skywatch-bsky/osprey-ruleset` repository — deliberately not
applied by the plugin package; they are the integration work this UDF
enables. All blocks below reference ruleset-internal variables.

`ContainsSlurEmbedPostRule` (the French-COP31 false positive) — add a
detected-English arm for each embed arm you gate:

```sml-partial
# In rules/record/post/hate_speech/contains_slur_post.sml:
_ExternalTitleLanguage = SkywatchDetectLanguage(
  text=_ExternalTitle,
  when_all=[IsCreate, PostHasExternal],
)
_ExternalTitleIsDetectedEnglish: bool = ResolveOptional(
  optional_value=_ExternalTitleLanguage,
  default_value='',
) == 'en'

_ExternalDescriptionLanguage = SkywatchDetectLanguage(
  text=_ExternalDescription,
  when_all=[IsCreate, PostHasExternal],
)
_ExternalDescriptionIsDetectedEnglish: bool = ResolveOptional(
  optional_value=_ExternalDescriptionLanguage,
  default_value='',
) == 'en'

# Then in ContainsSlurEmbedPostRule's when_all, gate the slur arms:
#   _ExternalTitleIsDetectedEnglish and _EmbedTitleContainsSlur
#   or _ExternalDescriptionIsDetectedEnglish and _EmbedDescriptionContainsSlur
```

`ContainsSlurPostRule` / `hatebert_score.sml` / `intolerance.sml` — these
currently gate on the declared-languages bool `PostIsEnglish`. Two shapes:

```sml-partial
# Precision shape (detected only — fewer false positives, some recall loss
# when detection fails or disagrees with a correct 'en' declaration):
PostIsEnglish  ->  PostIsDetectedEnglish

# Recall shape (declared OR detected — keeps every post the current gate
# accepts, adds detected-English posts whose declaration is missing/wrong):
_PostIsProbablyEnglish: bool = PostIsEnglish or PostIsDetectedEnglish
```

The recall shape keeps `PostIsDetectedEnglish` from ever *narrowing* the
gate; the precision shape trades recall for precision. Choose per rule:
labeling rules with human-review cost favor precision; signal-only rules
favor recall.

`reply_beg_lang_mismatch.sml` — the rule keys on *declared* Arabic plus
Latin-script content. A detected-language arm makes the mismatch
content-verified:

```sml-partial
# In rules/record/post/reply_spam/reply_beg_lang_mismatch.sml:
_PostTextLanguage = SkywatchDetectLanguage(
  text=PostTextCleaned,
  when_all=[IsCreate, PostText != ''],
)
# Liveness probe first — see the not-English footgun above: without it, a
# detection failure (None → '' default) would count as "not Arabic" and
# increment mismatch counters with no language evidence at all.
_PostTextLanguageKnown: bool = _PostTextLanguage != None
_PostDetectedArabic: bool = ResolveOptional(
  optional_value=_PostTextLanguage,
  default_value='',
) == 'ar'

# Declared-ar AND a live detection that is not Arabic — the known-language
# conjunct keeps detection failures out of the mismatch. Replaces the
# _HasLatinContent heuristic in the IncrementWindow when_all lists:
_DeclaredArNotDetectedAr: bool = _DeclaresArabic and _PostTextLanguageKnown and not _PostDetectedArabic
```

## Known limits

- **Confidence is relative, not out-of-distribution.** lingua's confidence
  sums to 1.0 across its 75 supported languages: text in an *unsupported*
  language can be confidently assigned to a near neighbor — possibly
  `'en'`. The threshold blunts this; it does not eliminate it.
- **The embed-card gate reduces the French-COP31 class of false positives.
  It is not a proof against all of them** — a genuinely English embed card
  containing a French word that collides with the English slur list still
  fires.
- **URL-only text is handled deterministically** by the UDF's
  no-linguistic-content guard (fewer than 3 alphabetic characters after
  stripping URL-like spans and `@mentions`): it returns `None` without
  calling the classifier. lingua would otherwise assign such text a real
  language (the recorded noise input "🚨🚨🚨 🔥 https://example.com/whatever"
  scores ENGLISH 0.281 — above zero, below the default threshold, but not
  a rejection).
- **Not a moderation decision.** A detected language is an input to a rule,
  not a label by itself; keep the lexicon and policy logic in the rules.

## Configuration

| env var | default | meaning |
| --- | --- | --- |
| `OSPREY_LANG_DETECT_ENABLED` | `true` | kill switch; `false` makes every call return `None` (`skipped_disabled`) |
| `OSPREY_LANG_MIN_CONFIDENCE` | `0.5` | minimum top-language confidence to return a code; below it the call returns `None` (`low_confidence`) |
| `OSPREY_LANG_DETECT_TIMEOUT` | `5` | internal deadline per admitted execution (seconds; must stay below the 60 s class backstop) |

All three are read once per worker at UDF construction — **changes take
effect after a worker restart**. There is no model-dir env var: the models
ship inside the `lingua-language-detector` wheel pinned by `uv.lock`.

Tuning `OSPREY_LANG_MIN_CONFIDENCE`: the recorded anchor points are clear
French at 0.899 and the noise input at 0.281 (both with the default 0.5).
Watch `lang_detect_confidence` (the decision distribution) and
`lang_detect_results{language}` (the top-language mix) to spot drift — a
rising `low_confidence` share or an implausible language mix means the
threshold or the input mix changed. The memo stores raw
`(code, confidence)` values, so threshold changes never require cache
invalidation.

## Related documents

- `models/README.md` — the full benchmark tables and heartbeat methodology
  behind the cost profile above.
- `skywatch_plugins/src/udfs/AGENTS.md` — the UDF contract this guide builds
  on: bridge, memo, and fail-open outcome labels.
- `docs/rules.md` — rule authoring; the wiring patterns here compose with the
  effects (`WhenRules`) described there.
- `skywatch_plugins/src/udfs/atproto/AGENTS.md` — the `AtprotoTag` UDF and its
  effect, which these recipes apply.
