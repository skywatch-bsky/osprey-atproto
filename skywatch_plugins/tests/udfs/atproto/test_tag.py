from unittest.mock import MagicMock

from skywatch_plugins.src.udfs.atproto.tag import (
    AtprotoTag,
    AtprotoTagArguments,
    AtprotoTagEffect,
    synthesize_effect,
)


def _arguments_mock(cid: str) -> MagicMock:
    arguments = MagicMock(spec=AtprotoTagArguments)
    arguments.entity = 'at://did:plc:author/app.bsky.feed.post/1'
    arguments.cid = cid
    arguments.tag = 'sw:test'
    arguments.comment = 'rule hit'
    arguments.neg = False
    arguments.apply_if = None
    arguments.has_argument_ast.return_value = False
    return arguments


def test_tag_cid_from_arguments():
    """AC.1: a cid on tag arguments is copied onto the effect (record-subject tags)."""
    effect = synthesize_effect(_arguments_mock(cid='bafy'))

    assert effect.cid == 'bafy'
    assert effect.entity == 'at://did:plc:author/app.bsky.feed.post/1'
    assert effect.tag == 'sw:test'
    assert effect.comment == 'rule hit'
    assert effect.suppressed is False


def test_tag_synthesis_applies_cid_explicitly():
    """AC.1: synthesis copies the cid explicitly, so the '' default flows through for cid-less (DID-subject) rules."""
    effect = synthesize_effect(_arguments_mock(cid=''))

    assert effect.cid == ''


def test_tag_arguments_cid_declared_with_default():
    """AC.1: cid is an optional kwarg for the engine's keyword validator.

    ``kwarg_has_default('cid')`` is exactly what lets the existing DID-subject
    tag rules keep validating without a ``cid=`` argument (the validator only
    rejects missing kwargs that lack defaults); required kwargs stay required.
    """
    arguments_type = AtprotoTag.get_arguments_type()

    assert arguments_type is AtprotoTagArguments
    assert 'cid' in arguments_type.items()
    assert arguments_type.kwarg_has_default('cid') is True
    assert arguments_type.kwarg_has_default('entity') is False
    assert arguments_type.kwarg_has_default('tag') is False
    assert arguments_type.kwarg_has_default('comment') is False


def test_tag_to_str_format_unchanged():
    """AC.6: to_str keeps its exact pre-cid format, so serialized feature data does not change shape."""
    effect = AtprotoTagEffect(
        entity='at://did:plc:author/app.bsky.feed.post/1',
        cid='bafyrecordcid',
        tag='sw:test',
        comment='hello',
    )

    assert effect.to_str() == 'at://did:plc:author/app.bsky.feed.post/1|+sw:test|hello'
    assert 'bafyrecordcid' not in effect.to_str()
