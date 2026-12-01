# AT Protocol UDFs

Last verified: 2026-11-28

## Purpose

Provides UDFs (User-Defined Functions) that produce AT Protocol side effects from Osprey rule evaluation. These are the bridge between Osprey's rule engine and Ozone moderation actions (labeling entities, adding DIDs to lists).

## Contracts

- **Exposes**: `AtprotoLabel` (UDF), `AtprotoLabelArguments`, `AtprotoLabelEffect`, `AtprotoTag` (UDF), `AtprotoTagArguments`, `AtprotoTagEffect`, `AtprotoList` (UDF), `AtprotoListArguments`, `AtprotoListEffect`, `DidFromUri`, `LinksFromFacets`, `MentionsFromFacets`, `TagsFromFacets`
- **Guarantees**:
  - `AtprotoTagArguments.cid: Optional[str] = ''` is an optional kwarg copied to the required `AtprotoTagEffect.cid: Optional[str]` field, mirroring `AtprotoLabel`. Record-subject rules (`entity=AtUri`) should pass `cid=Cid`; DID-subject rules leave it empty and still validate when `cid=` is omitted. `to_str()` serialization is unchanged.
  - `AtprotoLabelArguments.neg: Optional[bool] = False` is stored in `AtprotoLabelEffect.neg: bool = False`, with `None` normalized to `False`. Label `to_str()` is unchanged.
  - `AtprotoLabelEffect` and `AtprotoListEffect` carry an optional `dependent_rule: Optional[RuleT]` field. When set, the downstream sink must check `dependent_rule.value` before applying the effect.
  - Both effect types carry a `suppressed: bool` field. When `True`, the effect must not be applied (fail-closed on rule evaluation error).
  - Suppression logic: if `apply_if` was declared in the rule AST but resolved to `None` (rule errored), `suppressed=True`. This is the fail-closed guarantee.
  - Effects without `apply_if` produce `dependent_rule=None, suppressed=False` (backward compatible).
- **Expects**: Osprey engine types (`ArgumentsBase`, `UDFBase`, `EffectToCustomExtractedFeatureBase`, `RuleT`)

## Dependencies

- **Uses**: `osprey.engine` (UDF framework, language types), `lib/uri.py` (AT-URI parsing)
- **Used by**: `output_sinks/ozone_label_sink.py` (consumes effects), SML rule files via `WhenRules` `then=` blocks
- **Boundary**: UDFs must not import from `output_sinks/` or `services/`

## Key Decisions

- **`apply_if` is an argument, gating is in the effect**: The `apply_if` RuleT is accepted as a UDF argument but stored as `dependent_rule` on the effect. The UDF synthesizes intent; the sink enforces it.
- **Fail-closed suppression**: If a rule referenced by `apply_if` errors (resolves to `None`), the effect is suppressed rather than applied. Determined by `has_argument_ast('apply_if') and apply_if is None`.

## Invariants

- `suppressed=True` effects must never be applied by any sink
- `dependent_rule` with `value=False` effects must never be applied by any sink
- Effects with no `apply_if` declared must always be applied (backward compatibility)

## Key Files

- `label.py` - `AtprotoLabel` UDF, `AtprotoLabelEffect` dataclass
- `tag.py` - `AtprotoTag` UDF, arguments and effect with record CID support
- `list.py` - `AtprotoList` UDF, `AtprotoListEffect` dataclass
- `facets.py` - Facet extraction UDFs (links, mentions, tags)
- `diduri.py` - DID extraction from AT-URIs
