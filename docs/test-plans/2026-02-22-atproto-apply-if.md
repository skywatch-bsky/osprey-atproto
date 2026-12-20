# Human Test Plan: atproto-apply-if

> Paths in this plan reflect the repository tree at its date. `example_plugins/` has since been renamed to `skywatch_plugins/`.

**Feature:** Conditional gating for AtprotoLabel and AtprotoList UDFs via `apply_if` parameter
**Implementation Plan:** `docs/implementation-plans/2026-02-22-atproto-apply-if/`
**Automated Tests:** 14 tests, 16/16 acceptance criteria covered

---

## Prerequisites

- Development environment with `.venv` activated
- All automated tests passing:
  ```bash
  .venv/bin/pytest example_plugins/tests/udfs/atproto/test_label_apply_if.py \
    example_plugins/tests/udfs/atproto/test_list_apply_if.py \
    example_plugins/tests/output_sinks/test_ozone_label_sink_apply_if.py -v
  ```
- Access to the Osprey rule evaluation environment (or a staging SML evaluation context)

## Phase 1: UDF Effect Synthesis Verification

| Step | Action | Expected |
|------|--------|----------|
| 1 | Open `example_plugins/src/udfs/atproto/label.py` line 22. Confirm `apply_if: Optional[RuleT] = None` is declared on `AtprotoLabelArguments`. | Field exists with `Optional[RuleT]` type and `None` default. |
| 2 | Open `example_plugins/src/udfs/atproto/list.py` line 19. Confirm `apply_if: Optional[RuleT] = None` is declared on `AtprotoListArguments`. | Field exists with `Optional[RuleT]` type and `None` default. |
| 3 | In `label.py` line 72-81, confirm `synthesize_effect()` sets `dependent_rule=arguments.apply_if` and `suppressed=arguments.has_argument_ast('apply_if') and arguments.apply_if is None`. | Both assignments present. The suppression expression uses short-circuit `and` -- if `has_argument_ast` is `False`, `suppressed` is `False` regardless of `apply_if` value. |
| 4 | In `list.py` line 60-66, confirm `synthesize_effect()` follows the identical pattern with `did` and `list_uri` instead of label-specific fields. | Same structure; `dependent_rule` and `suppressed` assignments identical. |

## Phase 2: Sink Gating Logic Verification

| Step | Action | Expected |
|------|--------|----------|
| 5 | Open `example_plugins/src/output_sinks/ozone_label_sink.py` lines 26-42. Read the `push()` method. | For each effect: (1) check `suppressed` first -- if `True`, skip via `continue`, (2) check `dependent_rule` -- if truthy and `value` is `False`, skip via `continue`, (3) otherwise call the appropriate handler. |
| 6 | Verify that `suppressed` is checked before `dependent_rule` in the code for both `AtprotoLabelEffect` (lines 32-33) and `AtprotoListEffect` (lines 38-39). | `if effect.suppressed: continue` appears before `if effect.dependent_rule and not effect.dependent_rule.value: continue` in both branches. This guarantees suppression takes priority. |
| 7 | Verify backward-compatibility path: when `dependent_rule is None`, the condition `if effect.dependent_rule and not effect.dependent_rule.value` evaluates to `False` (because `None` is falsy) and execution falls through to the handler call. | The `and` short-circuits on `None`, so effects without `apply_if` are always applied. |

## Phase 3: End-to-End SML Rule Integration

**Purpose:** Validate that an SML rule using `apply_if` produces the correct effects through the real Osprey engine, not just mocked unit tests.

| Step | Action | Expected |
|------|--------|----------|
| 8 | Write a minimal SML rule that uses `AtprotoLabel` with `apply_if=` referencing a rule that evaluates to `True`. Evaluate it through the Osprey engine in a test/staging environment. | `AtprotoLabelEffect` is produced with `dependent_rule.value=True` and `suppressed=False`. |
| 9 | Write a minimal SML rule that uses `AtprotoLabel` with `apply_if=` referencing a rule that evaluates to `False`. Evaluate it. | `AtprotoLabelEffect` is produced with `dependent_rule.value=False` and `suppressed=False`. |
| 10 | Write a minimal SML rule that uses `AtprotoLabel` without `apply_if`. Evaluate it. | `AtprotoLabelEffect` is produced with `dependent_rule=None` and `suppressed=False`. Backward compatibility confirmed. |
| 11 | Write a minimal SML rule that uses `AtprotoList` with `apply_if=` referencing a rule that evaluates to `True`. Evaluate it. | `AtprotoListEffect` is produced with `dependent_rule.value=True` and `suppressed=False`. |
| 12 | Simulate a rule evaluation error for an `apply_if` rule (e.g., reference a feature that doesn't exist). Evaluate the SML rule. | `AtprotoLabelEffect` (or `AtprotoListEffect`) is produced with `dependent_rule=None` and `suppressed=True`. This confirms the fail-closed behaviour works through the real engine, not just through mocks. |

## Phase 4: Sink Integration with Staging Ozone

**Purpose:** Validate that gated effects are correctly applied or skipped when pushing to a real (staging) Ozone instance.

| Step | Action | Expected |
|------|--------|----------|
| 13 | Push an `ExecutionResult` containing an `AtprotoLabelEffect` with `dependent_rule.value=True, suppressed=False` through `OzoneLabelSink` connected to a staging Ozone instance. | Label is applied. Ozone API receives the `add_or_remove_label` call. Check Ozone moderation log. |
| 14 | Push an `ExecutionResult` containing an `AtprotoLabelEffect` with `dependent_rule.value=False, suppressed=False` through `OzoneLabelSink`. | Label is NOT applied. No Ozone API call. Confirm via Ozone moderation log (no new entry). |
| 15 | Push an `ExecutionResult` containing an `AtprotoLabelEffect` with `suppressed=True` through `OzoneLabelSink`. | Label is NOT applied. No Ozone API call. |
| 16 | Push an `ExecutionResult` containing an `AtprotoListEffect` with `dependent_rule.value=True, suppressed=False` through `OzoneLabelSink`. | DID is added to list. Ozone API receives the `add_did_to_list` call. |
| 17 | Push an `ExecutionResult` containing effects with `dependent_rule=None, suppressed=False` (no `apply_if`). | Both label and list effects are applied. Confirms backward compatibility with existing rules that don't use `apply_if`. |

## Human Verification Required

| Criterion | Why Manual | Steps |
|-----------|------------|-------|
| SML `apply_if` syntax acceptance | Unit tests mock `ArgumentsBase`; the real SML parser needs to accept `apply_if=` as a valid argument to `AtprotoLabel()` and `AtprotoList()` | Steps 8-12 |
| Fail-closed through real engine | Unit tests mock `has_argument_ast()`; the real engine needs to correctly report `has_argument_ast('apply_if')=True` when the rule AST contains the argument but runtime evaluation failed | Step 12 |
| Ozone API gating | Unit tests mock the OzoneClient; real API calls need to succeed when allowed and genuinely not fire when gated | Steps 13-17 |
| Metric correctness | `prom_metrics.labels_emitted` should only increment for labels that are actually applied, not for gated/suppressed ones | Check Prometheus metrics after steps 13-17; gated effects should not increment the counter |

## Traceability

| Acceptance Criterion | Automated Test | Manual Step |
|----------------------|----------------|-------------|
| AC1.1 - Label apply_if passing rule | `test_ac1_1_apply_if_passing_rule` | Step 8 |
| AC1.2 - Label apply_if failing rule | `test_ac1_2_apply_if_failing_rule` | Step 9 |
| AC1.3 - Label no apply_if | `test_ac1_3_no_apply_if` | Step 10 |
| AC2.1 - List apply_if passing rule | `test_ac2_1_apply_if_passing_rule` | Step 11 |
| AC2.2 - List apply_if failing rule | `test_ac2_2_apply_if_failing_rule` | Step 11 (with value=False variant) |
| AC2.3 - List no apply_if | `test_ac2_3_no_apply_if` | Step 10 (list variant) |
| AC3.1 - Label fail-closed suppression | `test_ac3_1_apply_if_rule_error` | Step 12 |
| AC3.2 - List fail-closed suppression | `test_ac3_2_apply_if_rule_error` | Step 12 |
| AC4.1 - Sink applies label (passing rule) | `test_ac4_1_label_effect_with_passing_rule` | Step 13 |
| AC4.2 - Sink applies list (passing rule) | `test_ac4_2_list_effect_with_passing_rule` | Step 16 |
| AC4.3 - Sink skips label (failing rule) | `test_ac4_3_label_effect_with_failing_rule` | Step 14 |
| AC4.4 - Sink skips list (failing rule) | `test_ac4_4_list_effect_with_failing_rule` | Step 14 (list variant) |
| AC4.5 - Sink skips suppressed effects | `test_ac4_5_both_effects_suppressed` | Step 15 |
| AC4.6 - Sink applies (no apply_if, backward compat) | `test_ac4_6_both_effects_no_apply_if` | Step 17 |
