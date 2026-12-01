import dataclasses
import json
import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Sequence

import osprey.engine.stdlib.udfs.rules as rules_module
import pytest
from osprey.engine.ast_validator.validators.unique_stored_names import UniqueStoredNames
from osprey.engine.ast_validator.validators.validate_call_kwargs import ValidateCallKwargs
from osprey.engine.conftest import (
    CheckFailureFunction,
    ExecuteFunction,
    ExecuteWithResultFunction,
    RunValidationFunction,
)
from osprey.engine.executor.execution_context import (
    ExecutionContext,
    WhenRulesAuditEntry,
)
from osprey.engine.executor.udf_execution_helpers import UDFHelpers
from osprey.engine.language_types.entities import EntityT
from osprey.engine.stdlib.udfs.entity import Entity
from osprey.engine.stdlib.udfs.labels import HasLabel, LabelAdd, LabelRemove
from osprey.engine.stdlib.udfs.rules import Rule, WhenRules
from osprey.engine.stdlib.udfs.time_delta import TimeDelta
from osprey.engine.udf.arguments import ArgumentsBase
from osprey.engine.udf.base import UDFBase
from osprey.engine.udf.registry import UDFRegistry
from osprey.worker.lib.osprey_shared.labels import (
    EntityLabelMutation,
    EntityLabelMutationsResult,
    EntityLabels,
    LabelReason,
    LabelReasons,
    LabelState,
    LabelStatus,
)
from osprey.worker.lib.storage.labels import LabelsProvider
from osprey.worker.sinks.sink.output_sink import _get_label_effects_from_result
from result import Result


class FailingUdf(UDFBase[ArgumentsBase, bool]):
    def execute(self, execution_context: ExecutionContext, arguments: ArgumentsBase) -> bool:
        raise ValueError('intentional failure')


class FailingString(UDFBase[ArgumentsBase, str]):
    def execute(self, execution_context: ExecutionContext, arguments: ArgumentsBase) -> str:
        raise ValueError('intentional failure')


pytestmark: List[Callable[[Any], Any]] = [
    pytest.mark.use_udf_registry(
        UDFRegistry.with_udfs(
            Entity, Rule, WhenRules, LabelAdd, LabelRemove, HasLabel, TimeDelta, FailingUdf, FailingString
        )
    ),
    pytest.mark.use_validators([ValidateCallKwargs, UniqueStoredNames]),
]


def _capture_gap_metric(monkeypatch: pytest.MonkeyPatch) -> List[List[str]]:
    """Record osprey.enforcement_gap emissions without calling statsd."""
    calls: List[List[str]] = []

    def _record(metric_name: str, value: int = 1, tags: Sequence[str] = ()) -> None:
        if metric_name == 'osprey.enforcement_gap':
            calls.append(list(tags))

    monkeypatch.setattr(rules_module.metrics, 'increment', _record)
    return calls


def _gap_tag(calls: List[List[str]]) -> str:
    assert len(calls) == 1, f'expected exactly one enforcement_gap emission, got {calls}'
    return next(tag for tag in calls[0] if tag.startswith('gap:'))


def test_enforcement_gap_true_when_matched_rule_lost_effect(
    execute_with_result: ExecuteWithResultFunction, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _capture_gap_metric(monkeypatch)
    result = execute_with_result(
        {
            'main.sml': """
                E1 = Entity(type='MyEntity', id='user_gap_ok')
                E3 = Entity(type='MyEntity', id=FailingString())
                ROk = Rule(when_all=[True], description='matched rule')
                WhenRules(
                    rules_any=[ROk],
                    then=[
                        LabelAdd(entity=E1, label='ok', expires_after=TimeDelta(seconds=30)),
                        LabelAdd(entity=E3, label='lost', expires_after=TimeDelta(seconds=30)),
                    ],
                )
            """,
            'config.yaml': json.dumps(
                {'labels': {label_name: {'valid_for': ['MyEntity']} for label_name in ('ok', 'lost')}}
            ),
        }
    )

    assert _gap_tag(calls) == 'gap:True'
    entry = result.rule_audit_entries[-1]
    assert entry.rules_matched == ['ROk']
    assert entry.effects_failed == 1
    assert entry.is_degraded is True


def test_enforcement_gap_false_when_unmatched_rule_lost_effect(
    execute_with_result: ExecuteWithResultFunction, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _capture_gap_metric(monkeypatch)
    result = execute_with_result(
        {
            'main.sml': """
                E3 = Entity(type='MyEntity', id=FailingString())
                RNo = Rule(when_all=[False], description='never matches')
                WhenRules(
                    rules_any=[RNo],
                    then=[LabelAdd(entity=E3, label='lost', expires_after=TimeDelta(seconds=30))],
                )
            """,
            'config.yaml': json.dumps({'labels': {'lost': {'valid_for': ['MyEntity']}}}),
        }
    )

    assert _gap_tag(calls) == 'gap:False'
    entry = result.rule_audit_entries[-1]
    assert entry.rules_matched == []
    assert entry.effects_failed == 1


def test_no_enforcement_gap_when_effects_succeed(
    execute_with_result: ExecuteWithResultFunction, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _capture_gap_metric(monkeypatch)
    result = execute_with_result(
        {
            'main.sml': """
                E1 = Entity(type='MyEntity', id='user_gap_ok')
                ROk = Rule(when_all=[True], description='matched rule')
                WhenRules(
                    rules_any=[ROk],
                    then=[LabelAdd(entity=E1, label='ok', expires_after=TimeDelta(seconds=30))],
                )
            """,
            'config.yaml': json.dumps({'labels': {'ok': {'valid_for': ['MyEntity']}}}),
        }
    )

    assert calls == []
    entry = result.rule_audit_entries[-1]
    assert entry.rules_matched == ['ROk']
    assert entry.effects_failed == 0
    assert isinstance(entry, WhenRulesAuditEntry)


def test_unary_rules(execute: ExecuteFunction) -> None:
    rule = """
    A = Rule(when_all=[False], description='..')
    B = Rule(when_all=[not A], description='..')
    C = Rule(when_all=[1 > -1], description='..')
    """
    data = execute(rule)
    assert data == {'A': False, 'B': True, 'C': True}


def test_rule_requires_all_inputs_to_be_true(execute: ExecuteFunction) -> None:
    data = execute(
        """
        R1 = Rule(when_all=[True, False, True], description='')
        R2 = Rule(when_all=[True, True, True], description='')
        """
    )
    assert data == {'R1': False, 'R2': True}


def test_when_rules(execute_with_result: ExecuteWithResultFunction) -> None:
    now = datetime.now()
    result = execute_with_result(
        {
            'main.sml': """
                RFailed1 = Rule(when_all=[FailingUdf()], description='I always fail')
                RFailed2 = Rule(when_all=[FailingUdf()], description='I always fail')
                RSimple1 = Rule(when_all=[True], description='simple rule 1')
                RSimple2 = Rule(when_all=[True], description='simple rule 2')
                RSimple3 = Rule(when_all=[True], description='simple rule 3')
                UserName = 'Wumpus'
                RWithFString = Rule(when_all=[True], description=f'fstring rule description with name {UserName}')
                RFalse = Rule(when_all=[False], description='should not show up')
                E1 = Entity(type='MyEntity', id='entity 1')
                E2 = Entity(type='MyEntity', id='entity 2')
                E3 = Entity(type='MyEntity', id=FailingString())

                WhenRules(
                    rules_any=[RSimple3],
                    then=[
                        LabelAdd(entity=E1, label='garply', expires_after=TimeDelta(seconds=30)),
                        # Failed LabelAdd (because it depends on E3 which fails) -- should not stop
                        # the previous line from executing
                        LabelAdd(entity=E3, label='qux', expires_after=TimeDelta(seconds=30)),
                    ],
                )
                WhenRules(
                    rules_any=[
                        # A rule that fails shouldn't break this.
                        RFailed1,
                        # Multiple types of rules
                        RSimple1,
                        RWithFString,
                        # Should not show up in output
                        RFalse,
                    ],
                    then=[
                        LabelAdd(entity=E1, label='foo', expires_after=TimeDelta(seconds=45)),
                        LabelRemove(entity=E1, label='bar'),
                    ],
                )
                WhenRules(
                    rules_any=[RSimple1, RFailed2],
                    then=[
                        LabelAdd(entity=E2, label='garply', expires_after=TimeDelta(seconds=30)),
                    ],
                )
                WhenRules(
                    rules_any=[RSimple2],
                    then=[
                        # Merge outputs for same entity from multiple different WhenRules
                        LabelAdd(entity=E1, label='baz', expires_after=TimeDelta(minutes=5)),
                        # Merge outputs for same entity *and* label from multiple different WhenRules
                        LabelAdd(
                            entity=E1,
                            label='foo',
                            expires_after=TimeDelta(minutes=3),
                        ),
                        # Split outputs for different entities from same WhenRules
                        LabelRemove(entity=E2, label='garply'),
                        LabelRemove(entity=E2, label='qux'),
                    ],
                )
                WhenRules(
                    rules_any=[RWithFString],
                    then=[
                        LabelAdd(entity=E2, label='garply'),
                    ],
                )
                WhenRules(
                    rules_any=[RFalse],
                    then=[
                        # Should not show up
                        LabelAdd(entity=E1, label='bad label', expires_after=TimeDelta(days=1)),
                    ],
                )
            """,
            'config.yaml': json.dumps(
                {
                    'labels': {
                        label_name: {'valid_for': ['MyEntity']}
                        for label_name in ('foo', 'bar', 'baz', 'garply', 'qux', 'bad label')
                    }
                }
            ),
        },
        action_time=now,
    )

    expected: Mapping[EntityT[Any], Sequence[EntityLabelMutation]] = {
        EntityT(type='MyEntity', id='entity 1'): [
            EntityLabelMutation(
                label_name='foo',
                reason_name='RSimple1',
                status=LabelStatus.ADDED,
                pending=False,
                description='simple rule 1',
                features={},
                expires_at=now + timedelta(seconds=45),
            ),
            EntityLabelMutation(
                label_name='foo',
                reason_name='RWithFString',
                status=LabelStatus.ADDED,
                pending=False,
                description='fstring rule description with name {UserName}',
                features={'UserName': 'Wumpus'},
                expires_at=now + timedelta(seconds=45),
            ),
            EntityLabelMutation(
                label_name='bar',
                reason_name='RSimple1',
                status=LabelStatus.REMOVED,
                pending=False,
                description='simple rule 1',
                features={},
                expires_at=None,
            ),
            EntityLabelMutation(
                label_name='bar',
                reason_name='RWithFString',
                status=LabelStatus.REMOVED,
                pending=False,
                description='fstring rule description with name {UserName}',
                features={'UserName': 'Wumpus'},
                expires_at=None,
            ),
            EntityLabelMutation(
                label_name='baz',
                reason_name='RSimple2',
                status=LabelStatus.ADDED,
                pending=False,
                description='simple rule 2',
                features={},
                expires_at=now + timedelta(minutes=5),
            ),
            EntityLabelMutation(
                label_name='foo',
                reason_name='RSimple2',
                status=LabelStatus.ADDED,
                pending=False,
                description='simple rule 2',
                features={},
                expires_at=now + timedelta(minutes=3),
            ),
            EntityLabelMutation(
                label_name='garply',
                reason_name='RSimple3',
                status=LabelStatus.ADDED,
                pending=False,
                description='simple rule 3',
                features={},
                expires_at=now + timedelta(seconds=30),
            ),
        ],
        EntityT(type='MyEntity', id='entity 2'): [
            EntityLabelMutation(
                label_name='garply',
                reason_name='RSimple1',
                status=LabelStatus.ADDED,
                pending=False,
                description='simple rule 1',
                features={},
                expires_at=now + timedelta(seconds=30),
            ),
            EntityLabelMutation(
                label_name='garply',
                reason_name='RSimple2',
                status=LabelStatus.REMOVED,
                pending=False,
                description='simple rule 2',
                features={},
                expires_at=None,
            ),
            EntityLabelMutation(
                label_name='qux',
                reason_name='RSimple2',
                status=LabelStatus.REMOVED,
                pending=False,
                description='simple rule 2',
                features={},
                expires_at=None,
            ),
            EntityLabelMutation(
                label_name='garply',
                reason_name='RWithFString',
                status=LabelStatus.ADDED,
                pending=False,
                description='fstring rule description with name {UserName}',
                features={'UserName': 'Wumpus'},
                expires_at=None,
            ),
        ],
    }

    label_effects = _get_label_effects_from_result(result)
    assert _compare_effects(actual=label_effects, expected=expected)


def test_when_rules_apply_if(execute_with_result: ExecuteWithResultFunction) -> None:
    now = datetime.now()
    result = execute_with_result(
        {
            'main.sml': """
                RT1 = Rule(when_all=[True], description='rule 1')
                RT2 = Rule(when_all=[True], description='rule 2')
                RFalse = Rule(when_all=[False], description='rule false')
                E1 = Entity(type='MyEntity', id='entity 1')
                E2 = Entity(type='MyEntity', id='entity 2')
                E3 = Entity(type='MyEntity', id='entity 3')
                E4 = Entity(type='MyEntity', id='entity 4')
                E5 = Entity(type='MyEntity', id='entity 5')

                WhenRules(
                    rules_any=[
                        RT1
                    ],
                    then=[
                        LabelAdd(entity=E1, label='foo', apply_if=RT2),
                        LabelAdd(entity=E2, label='bar', apply_if=RFalse),
                        LabelAdd(entity=E3, label='baz'),
                        LabelAdd(entity=E4, label='owo', apply_if=RFalse),
                        LabelAdd(entity=E5, label='uwu', apply_if=RT2),
                    ],
                )
            """,
            'config.yaml': json.dumps(
                {
                    'labels': {
                        label_name: {'valid_for': ['MyEntity']} for label_name in ('foo', 'bar', 'baz', 'owo', 'uwu')
                    }
                }
            ),
        },
        action_time=now,
    )

    expected: Mapping[EntityT[Any], Sequence[EntityLabelMutation]] = {
        EntityT(type='MyEntity', id='entity 1'): [
            EntityLabelMutation(
                label_name='foo',
                reason_name='RT1',
                status=LabelStatus.ADDED,
                pending=False,
                description='rule 1',
                features={},
            ),
            EntityLabelMutation(
                label_name='foo',
                reason_name='RT2',
                status=LabelStatus.ADDED,
                pending=False,
                description='rule 2',
                features={},
            ),
        ],
        EntityT(type='MyEntity', id='entity 3'): [
            EntityLabelMutation(
                label_name='baz',
                reason_name='RT1',
                status=LabelStatus.ADDED,
                pending=False,
                description='rule 1',
                features={},
            ),
        ],
        EntityT(type='MyEntity', id='entity 5'): [
            EntityLabelMutation(
                label_name='uwu',
                reason_name='RT1',
                status=LabelStatus.ADDED,
                pending=False,
                description='rule 1',
                features={},
            ),
            EntityLabelMutation(
                label_name='uwu',
                reason_name='RT2',
                status=LabelStatus.ADDED,
                pending=False,
                description='rule 2',
                features={},
            ),
        ],
    }

    label_effects = _get_label_effects_from_result(result)
    assert _compare_effects(actual=label_effects, expected=expected)


def test_when_rules_apply_if_with_failed_rule(execute_with_result: ExecuteWithResultFunction) -> None:
    now = datetime.now()
    result = execute_with_result(
        {
            'main.sml': """
                R1 = Rule(when_all=[True], description='rule 1')
                R2 = Rule(when_all=[True], description='rule 2')
                RFailed = Rule(when_all=[FailingUdf()], description='rule failed')
                E1 = Entity(type='MyEntity', id='entity 1')

                WhenRules(
                    rules_any=[
                        R1
                    ],
                    then=[
                        LabelAdd(entity=E1, label='foo', apply_if=RFailed),
                        LabelAdd(entity=E1, label='bar'),
                        LabelAdd(entity=E1, label='owo', apply_if=RFailed),
                        LabelAdd(entity=E1, label='uwu', apply_if=R2),
                    ],
                )
            """,
            'config.yaml': json.dumps(
                {'labels': {label_name: {'valid_for': ['MyEntity']} for label_name in ('foo', 'bar', 'owo', 'uwu')}}
            ),
        },
        action_time=now,
    )

    expected: Mapping[EntityT[Any], Sequence[EntityLabelMutation]] = {
        EntityT(type='MyEntity', id='entity 1'): [
            EntityLabelMutation(
                label_name='bar',
                reason_name='R1',
                status=LabelStatus.ADDED,
                pending=False,
                description='rule 1',
                features={},
            ),
            EntityLabelMutation(
                label_name='uwu',
                reason_name='R1',
                status=LabelStatus.ADDED,
                pending=False,
                description='rule 1',
                features={},
            ),
            EntityLabelMutation(
                label_name='uwu',
                reason_name='R2',
                status=LabelStatus.ADDED,
                pending=False,
                description='rule 2',
                features={},
            ),
        ]
    }

    label_effects = _get_label_effects_from_result(result)
    assert _compare_effects(actual=label_effects, expected=expected)


def test_rule_will_error_if_variable_interpolation_attempted_in_non_fstring(
    run_validation: RunValidationFunction, check_failure: CheckFailureFunction
) -> None:
    with check_failure():
        run_validation(
            """
            X = "hello world"
            R1 = Rule(when_all=[True], description='Interpolated: {X}')
            """
        )


def test_rules_must_be_stored_in_variables(
    run_validation: RunValidationFunction, check_failure: CheckFailureFunction
) -> None:
    with check_failure():
        run_validation(
            """
            E = Entity(type='MyEntity', id='hello')
            Rule(when_all=[True], description='')
            WhenRules(
                rules_any=[Rule(when_all=[True], description='')],
                then=[LabelAdd(entity=E, label='foo')],
            )
            _Local = Rule(when_all=[True], description='')
            """
        )


def test_rules_must_have_str_or_f_str_descriptions(
    run_validation: RunValidationFunction, check_failure: CheckFailureFunction
) -> None:
    run_validation('R = Rule(when_all=[True], description="hello")')
    run_validation('R = Rule(when_all=[True], description=f"hello")')
    with check_failure():
        run_validation(
            """
            description = "hey"
            R = Rule(when_all=[True], description=description)
            """
        )


def _sort_entity_mutations(
    effects: Mapping[EntityT[Any], Sequence[EntityLabelMutation]],
) -> Mapping[EntityT[Any], Sequence[EntityLabelMutation]]:
    """Sorts entity mutations so that two sets of effects can be compared easily."""

    def sort_key(mutation: EntityLabelMutation) -> tuple:
        # Create a sorting key from the EntityLabelMutation fields
        # Extract comparable values
        expires_at_key = (mutation.expires_at.timestamp() if mutation.expires_at is not None else 0,)
        features_key = tuple(sorted(mutation.features.items()))

        return (
            mutation.label_name,
            mutation.reason_name,
            mutation.status,
            mutation.pending,
            mutation.description,
            features_key,
            expires_at_key,
        )

    return {entity: sorted(mutations, key=sort_key) for entity, mutations in effects.items()}


def _to_simple_dict(label_effects: Mapping[EntityT[Any], Sequence[EntityLabelMutation]]) -> Dict[object, object]:
    """Converts effects to bare dicts, so py.test can display them better in failure output!"""

    def entity_mutation_to_dict(mutation: EntityLabelMutation) -> Dict[str, Any]:
        # Convert EntityLabelMutation to a comparable dict
        expires_at_timestamp = mutation.expires_at.timestamp() if mutation.expires_at is not None else None

        return {
            'label_name': mutation.label_name,
            'reason_name': mutation.reason_name,
            'status': mutation.status,
            'pending': mutation.pending,
            'description': mutation.description,
            'features': dict(mutation.features),
            'expires_at': expires_at_timestamp,
        }

    return {
        dataclasses.astuple(e): [entity_mutation_to_dict(m) for m in lbls] for e, lbls in sorted(label_effects.items())
    }


def _compare_effects(
    actual: Mapping[EntityT[Any], Sequence[EntityLabelMutation]],
    expected: Mapping[EntityT[Any], Sequence[EntityLabelMutation]],
) -> bool:
    """Given the actual effects from classification, and the expected effects, compare them to make sure they
    are equal."""
    actual = _sort_entity_mutations(actual)
    expected = _sort_entity_mutations(expected)

    # Simple assertion with nice error messages.
    assert _to_simple_dict(actual) == _to_simple_dict(expected)
    # In case the above somehow didn't fail, make sure we still fail if actually different
    assert actual == expected

    return True


# ---------------------------------------------------------------------------
# bulk-following dedup guard regression (ruleset commit 8625614)
#
# Mirrors EstablishedFollowEffectGate in skywatch_rules
# rules/record/follow/follow_velocity.sml: the EstablishedMicroBurstFollowRule
# / EstablishedSustainedFollowRule AtprotoLabel effects must not re-apply the
# 24h bulk-following label while the subject already carries it
# (incident did:plc:wceu42no3rogognhbm2yxdql, labeled 7x in 15s).
# ---------------------------------------------------------------------------

_PRODUCTION_FOLLOW_RULES_SML = (
    Path(__file__).resolve().parents[7] / 'skywatch_rules' / 'rules' / 'record' / 'follow' / 'follow_velocity.sml'
)


class _StaticLabelProvider(LabelsProvider):
    def __init__(self, entity_labels: Dict[EntityT[Any], EntityLabels]) -> None:
        self._entity_labels = entity_labels

    def get_from_service(self, key: EntityT[Any]) -> EntityLabels:
        return self._entity_labels[key]

    def batch_get_from_service(self, keys: Sequence[EntityT[Any]]) -> Sequence[Result[EntityLabels, Exception]]:
        return [Result.Ok(self.get_from_service(key)) for key in keys]

    def apply_entity_mutation(
        self, entity_key: EntityT[Any], mutations: List[EntityLabelMutation]
    ) -> EntityLabelMutationsResult:
        return self.apply_entity_label_mutations(entity_key, mutations)


def _bulk_follow_dedup_sources() -> Dict[str, str]:
    """Fixture mirroring the combined gate + apply_if pattern of the production fix."""
    return {
        'main.sml': """
            E1 = Entity(type='MyEntity', id='flw_user')
            HasBulkFollowing = HasLabel(entity=E1, label='bulk-following')
            BulkFollowEffectGate = Rule(
                when_all=[True, not HasBulkFollowing],
                description='gate mirrors EstablishedFollowEffectGate',
            )
            BurstRule = Rule(when_all=[True], description='established burst matched')
            WhenRules(
                rules_any=[BurstRule],
                then=[
                    LabelAdd(entity=E1, label='bulk-following', apply_if=BulkFollowEffectGate),
                ],
            )
        """,
        'config.yaml': json.dumps({'labels': {'bulk-following': {'valid_for': ['MyEntity']}}}),
    }


def test_production_gate_guards_both_established_effects() -> None:
    """Production-linked structural check: the real follow_velocity.sml gate must
    include the bulk-following dedup condition, and both Established effects must
    reference the gate via apply_if. Fails if the fix is absent or regressed."""
    if not _PRODUCTION_FOLLOW_RULES_SML.exists():
        pytest.skip(f'{_PRODUCTION_FOLLOW_RULES_SML} not found (skywatch_rules submodule not checked out)')
    text = _PRODUCTION_FOLLOW_RULES_SML.read_text()

    gate = re.search(r'^EstablishedFollowEffectGate = Rule\((.*?)^\)$', text, re.MULTILINE | re.DOTALL)
    assert gate is not None, 'EstablishedFollowEffectGate rule not found in follow_velocity.sml'
    assert 'not _IsNewOrDormantAccount' in gate.group(1), 'gate lost the established/dormant condition'
    assert 'not HasBulkFollowingLabel' in gate.group(1), 'gate lost the bulk-following dedup condition'

    for trigger in ('EstablishedMicroBurstFollowRule', 'EstablishedSustainedFollowRule'):
        effect = re.search(rf'^WhenRules\(\s*rules_any=\[{trigger}\],.*?^\)$', text, re.MULTILINE | re.DOTALL)
        assert effect is not None, f'WhenRules block for {trigger} not found in follow_velocity.sml'
        assert 'apply_if=EstablishedFollowEffectGate' in effect.group(0), (
            f'{trigger} effect is not gated by EstablishedFollowEffectGate'
        )


def test_combined_gate_suppresses_when_labeled(execute_with_result: ExecuteWithResultFunction) -> None:
    """When the subject already carries an active bulk-following label, the gated
    effect must produce no label mutation (the incident behavior)."""
    now = datetime.now()
    entity = EntityT(type='MyEntity', id='flw_user')
    labeled_provider = _StaticLabelProvider(
        {
            entity: EntityLabels(
                labels={
                    'bulk-following': LabelState(
                        status=LabelStatus.ADDED,
                        reasons=LabelReasons({'TestReason': LabelReason()}),
                    )
                }
            )
        }
    )
    result = execute_with_result(
        _bulk_follow_dedup_sources(),
        udf_helpers=UDFHelpers().set_udf_helper(HasLabel, labeled_provider),
        action_time=now,
    )
    assert _compare_effects(actual=_get_label_effects_from_result(result), expected={})


def test_combined_gate_applies_when_unlabeled(execute_with_result: ExecuteWithResultFunction) -> None:
    """Without a pre-existing label, the gated effect must apply (first/nonduplicate
    application must keep working)."""
    now = datetime.now()
    entity = EntityT(type='MyEntity', id='flw_user')
    unlabeled_provider = _StaticLabelProvider({entity: EntityLabels(labels={})})
    result = execute_with_result(
        _bulk_follow_dedup_sources(),
        udf_helpers=UDFHelpers().set_udf_helper(HasLabel, unlabeled_provider),
        action_time=now,
    )
    expected: Mapping[EntityT[Any], Sequence[EntityLabelMutation]] = {
        entity: [
            EntityLabelMutation(
                label_name='bulk-following',
                reason_name='BurstRule',
                status=LabelStatus.ADDED,
                pending=False,
                description='established burst matched',
                features={},
            ),
            EntityLabelMutation(
                label_name='bulk-following',
                reason_name='BulkFollowEffectGate',
                status=LabelStatus.ADDED,
                pending=False,
                description='gate mirrors EstablishedFollowEffectGate',
                features={},
            ),
        ]
    }
    assert _compare_effects(actual=_get_label_effects_from_result(result), expected=expected)
