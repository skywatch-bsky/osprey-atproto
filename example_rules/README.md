# Example ruleset

A full-capability exemplar of the Osprey rule system: every documented
rule-language capability appears here at least once, wired and reachable
from `main.sml`. Its **pattern and list content is fictional** — invented
domains (`example.invalid`) and vocabulary that cannot match real traffic —
but two rule families are live by design and DO evaluate real events: the
language-detection rule labels unambiguous French posts, and the velocity
rules fire on real event bursts. Evaluate with placeholder credentials (or
the isolated smoke script, which sends emissions to a dead-end local address):
with real emission credentials configured, those effects would be delivered as
`example-*` labels on live traffic.

This is the default ruleset for the public default stack: Compose sets
`OSPREY_RULES_PATH=./example_rules/` and bind-mounts this directory.
To use your own ruleset, override the path and the volume via
`docker-compose.override.yaml` (see
[Using your own ruleset](#using-your-own-ruleset)).

## Layout

- `main.sml` — entry point; everything is reachable through its Require chain
- `rules/index.sml` — top-level dispatch (record vs identity vs account events)
- `rules/record/index.sml` — per-collection dispatch (post, profile, follow, …)
- `models/` — shared field extraction (envelope entities, per-collection
  record models, label guards, shared pattern constants)
- `lists/*.yaml` — fictional term/domain lists read by the list UDFs
- `config/labels.yaml` — declares every label the rules emit

## Capability matrix

| Capability | File | Activation requirement |
| --- | --- | --- |
| Model idioms (`EntityJson`, `JsonData`, `Optional[str]`, `required=False`, model hierarchy) | `models/base.sml`, `models/record/*.sml` | none — pure extraction |
| Plain pattern rule (`RegexMatch` inline, `case_insensitive=True`, `or`, `not` guards) | `rules/record/post/pattern_rule.sml` | none — active |
| Velocity/counting (`IncrementWindow`, kebab-case f-string keys, time constants) | `rules/record/post/velocity_rule.sml`, `rules/record/follow/velocity_rule.sml`, `rules/record/repost/velocity_rule.sml`, `rules/record/like/burst_rule.sml`, `rules/record/block/mass_block_rule.sml`, `rules/record/listitem/velocity_rule.sml` | Redis (`redis` service in compose); without Redis the counters silently read 0 |
| Label reads (`HasLabel` any-trusted-source and `labeler=`-restricted) and label-guard rules (`NotHas…Rule` via `apply_if=`) | `models/label_guards.sml`, used by `rules/record/post/pattern_rule.sml`, `rules/record/follow/velocity_rule.sml`, `rules/record/identity/impersonation_handle.sml`, `rules/record/profile/display_name_rule.sml` | Postgres labels table (label-consumer ingestion) for reads; `LABEL_VALUE_SOURCE_DIDS` in `.env` configures read-source trust |
| Effects: `AtprotoLabel` (`comment`, `expiration_in_hours`, `apply_if`) | every rule file with a `WhenRules` block | label effects are PLANNED in execution results without credentials; remote application needs `OSPREY_BLUESKY_*` in `.env` |
| Effects: `AtprotoList` | `rules/record/follow/velocity_rule.sml` | same as above, plus a list URI owned by the emission identity (edit the placeholder) |
| List-backed matching (`ListContains`, `CensorizedListContains` over `lists/*.yaml`) | `rules/record/post/pattern_rule.sml`, `rules/record/profile/display_name_rule.sml`, `rules/record/list/name_rule.sml` | none — the YAML lists ship with the ruleset |
| Host matching (`ListContainsHost` whole-label matching with `ExtractDomains` `input_is_url` + `normalize_defanged`) | `rules/record/link/host_rule.sml` | none; the YAML list ships with the ruleset and the rule is active for `app.bsky.actor.link` create/update events |
| `ClassifierScore`: local title spam (`example-spam-title`) | `rules/record/starterpack/spam_title_rule.sml` | [Stage the student and encoder](../models/README.md) under `models/example-spam-title/`. |
| `ClassifierScore`: local hate speech (`example-hate`) | `rules/record/post/hate_score_rule.sml` | Stage the checkpoint under `models/example-hate/`. |
| `ClassifierScore`: LLM (`example-shield-intolerance`) | `rules/record/post/shield_rule.sml` | Set `base_url` in the [classifier registry](config/classifiers.yaml). |
| `ClassifierScore`: System One (`example-jev-intolerance`) | `rules/record/post/jev_classifier_rule.sml` | Set `base_url` in the registry. Supply the key named by `api_key_env` if required. |
| Language detection: `SkywatchDetectLanguage` | `rules/record/post/lang_detect_rule.sml` | **active by default** — lingua models ship inside the wheel; thresholds via `OSPREY_LANG_MIN_CONFIDENCE` |
| `SIGNAL-ONLY` idiom (deliberately unwired rule) | `rules/account/index.sml` (`AccountStatusSignalRule`) | none — evaluates for ClickHouse signal, emits no effects |
| Identity-event rules (handle pattern) | `rules/identity/impersonation_handle.sml` | none — active |
| Account/record-event separation | `rules/index.sml` (`require_if=ActionName == …` vs `IsOperation`) | none |
| Record-type coverage: post, profile, follow, repost, like, block, list, listitem, starterpack, link, grain | `rules/record/index.sml` and each collection's rules | none |

## Validating

From the repository root (the workspace containing `osprey_worker/`):

```bash
uv run osprey-cli push-rules example_rules --dry-run
```

The contract tests in `tests/test_example_rules.py` run the same
validation plus wiring/coverage assertions.

## Using your own ruleset

Point `OSPREY_RULES_PATH` at your ruleset and bind-mount it. The
compose default:

```yaml
volumes:
  - ./example_rules:/osprey/example_rules
environment:
  - OSPREY_RULES_PATH=./example_rules/
```

With a local override:

```yaml
volumes:
  - ./my_rules:/osprey/my_rules
environment:
  - OSPREY_RULES_PATH=./my_rules/
```

Your ruleset needs the same shape: a `main.sml` entry point, models, and
a `config/labels.yaml` declaring every label your rules emit.

## Keeping the manual current

The manual walkthrough of this ruleset is `docs/rules/examples.md`, with
configuration excerpts in `docs/rules/configuration.md`; the first-run
walkthrough `docs/getting-started/quick-start.md` uses this ruleset's fixture
rules and `push-rules --dry-run` validation. Changing the layout,
the capability matrix, or a rule those pages quote means updating the page in
the same change.
