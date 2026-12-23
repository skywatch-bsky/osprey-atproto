from unittest.mock import MagicMock

import pytest
from osprey.engine.language_types.rules import RuleT

from skywatch_plugins.src.udfs.atproto.label import (
    AtprotoLabel,
    AtprotoLabelArguments,
    AtprotoLabelEffect,
    synthesize_effect,
)


def _arguments(*, apply_if_declared: bool = False) -> AtprotoLabelArguments:
    call_node = MagicMock()
    call_node.argument_dict.return_value = {'apply_if': MagicMock()} if apply_if_declared else {}
    return AtprotoLabelArguments(
        call_node=call_node,
        arguments={
            'entity': 'at://did:plc:author/app.bsky.feed.post/1',
            'cid': 'bafyrecordcid',
            'label': 'spam',
            'comment': 'rule hit',
            'expiration_in_hours': 24,
        },
        resolved=True,
    )


def test_omitted_neg_defaults_to_false() -> None:
    arguments = _arguments()

    effect = synthesize_effect(arguments)

    assert arguments.neg is False
    assert effect.neg is False
    assert effect.dependent_rule is None
    assert effect.suppressed is False
    assert effect.entity == arguments.entity
    assert effect.cid == arguments.cid
    assert effect.label == arguments.label
    assert effect.comment == arguments.comment
    assert effect.expiration_in_hours == arguments.expiration_in_hours


@pytest.mark.parametrize(('neg', 'expected'), [(True, True), (False, False), (None, False)])
def test_neg_is_normalized(neg: bool | None, expected: bool) -> None:
    arguments = _arguments()
    arguments.neg = neg

    effect = synthesize_effect(arguments)

    assert effect.neg is expected


def test_neg_argument_metadata() -> None:
    arguments_type = AtprotoLabel.get_arguments_type()

    assert arguments_type is AtprotoLabelArguments
    assert arguments_type.items()['neg'] == bool | None
    assert arguments_type.kwarg_has_default('neg') is True
    assert arguments_type.kwarg_can_be_none('neg') is True
    assert arguments_type.neg is False
    for required in ('entity', 'label', 'comment', 'expiration_in_hours'):
        assert arguments_type.kwarg_has_default(required) is False


def test_effect_neg_defaults_to_false() -> None:
    effect = AtprotoLabelEffect(entity='did:plc:author', cid='', label='spam', comment='rule hit')

    assert effect.neg is False


@pytest.mark.parametrize('neg', [False, True])
def test_to_str_format_unchanged(neg: bool) -> None:
    effect = AtprotoLabelEffect(
        entity='did:plc:author',
        cid='',
        label='spam',
        comment='rule hit',
        expiration_in_hours=24,
        neg=neg,
    )

    assert effect.to_str() == 'did:plc:author|spam|rule hit|24'
    feature = AtprotoLabelEffect.build_custom_extracted_feature_from_list([effect])
    assert feature.get_serializable_feature() == ['did:plc:author|spam|rule hit|24']


@pytest.mark.parametrize('rule_value', [False, True])
def test_neg_preserves_dependent_rule(rule_value: bool) -> None:
    arguments = _arguments(apply_if_declared=True)
    arguments.neg = True
    arguments.apply_if = RuleT(name='gate', value=rule_value, description='', features={})

    effect = synthesize_effect(arguments)

    assert effect.neg is True
    assert effect.dependent_rule is arguments.apply_if
    assert effect.dependent_rule is not None
    assert effect.dependent_rule.value is rule_value
    assert effect.suppressed is False


def test_neg_preserves_fail_closed_suppression() -> None:
    arguments = _arguments(apply_if_declared=True)
    arguments.neg = True
    arguments.apply_if = None

    effect = synthesize_effect(arguments)

    assert effect.neg is True
    assert effect.dependent_rule is None
    assert effect.suppressed is True
