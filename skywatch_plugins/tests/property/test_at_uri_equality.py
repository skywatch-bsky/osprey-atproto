from hypothesis import given
from udfs.atproto.lib.uri import AtUri

from .at_uri_model import UriModel, uri_models


@given(uri_models(), uri_models())
def test_equality_agrees_with_independent_serialized_values(left: UriModel, right: UriModel) -> None:
    actual_left = AtUri.from_str(left.render())
    actual_right = AtUri.from_str(right.render())
    assert (actual_left == actual_right) == (left.render() == right.render())


@given(uri_models())
def test_changing_host_changes_identity(model: UriModel) -> None:
    changed = UriModel(
        'different.example.test', model.collection, model.rkey, model.query, model.fragment
    )
    assert AtUri.from_str(model.render()) != AtUri.from_str(changed.render())
