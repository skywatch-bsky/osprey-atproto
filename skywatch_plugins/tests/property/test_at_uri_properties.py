import pytest
from hypothesis import example, given
from udfs.atproto.lib.exceptions import InvalidAtUriError
from udfs.atproto.lib.uri import AtUri

from .at_uri_model import UriModel, uri_models


def assert_matches_model(actual: AtUri, model: UriModel) -> None:
    assert actual.host == model.host
    assert actual.hostname == model.host
    assert actual.did == model.host
    assert actual.origin == f'at://{model.host}'
    assert actual.protocol == 'at://'
    assert actual.collection == model.collection
    assert actual.rkey == model.rkey
    assert actual.search_params == list(model.query)
    assert actual.search == model.search
    assert actual.hash == (f'#{model.fragment}' if model.fragment else '')
    assert str(actual) == model.render()
    assert actual.http == model.render()


@given(uri_models())
@example(UriModel('alice.test'))
@example(UriModel('did:plc:abc', 'app.bsky.feed.post', 'KEY', (('a', '1'), ('a', '雪 +')), '/title'))
def test_structured_uri_components_and_roundtrip(model: UriModel) -> None:
    for scheme in (False, True):
        parsed = AtUri.from_str(model.render(scheme=scheme))
        assert_matches_model(parsed, model)
        assert_matches_model(AtUri.from_str(str(parsed)), model)
        assert parsed == AtUri.from_str(str(parsed))
        assert hash(parsed) == hash(AtUri.from_str(str(parsed)))


@given(uri_models())
def test_make_preserves_identity_and_record_components(model: UriModel) -> None:
    actual = AtUri.make(model.host, model.collection, model.rkey)
    assert_matches_model(actual, UriModel(model.host, model.collection, model.rkey))


@given(uri_models())
@example(UriModel('alice.test', 'app.bsky.feed.post', 'KEY', (('a', '1'),), '/title'))
def test_relative_query_matches_absolute_components(model: UriModel) -> None:
    if not model.collection:
        return
    relative = f'{model.path}?{model.search}'
    if model.fragment:
        relative += f'#{model.fragment}'
    assert_matches_model(AtUri.from_relative_str(model.host, relative), model)


@pytest.mark.parametrize('uri', ['', 'at://alice.test/a b', 'at://alice.test/a?b=two words'])
def test_invalid_uri_is_rejected(uri: str) -> None:
    with pytest.raises(InvalidAtUriError):
        AtUri.from_str(uri)


def test_query_delimiter_is_not_part_of_first_key() -> None:
    parsed = AtUri.from_str('at://alice.test/app.bsky.feed.post/key?a=1&a=2')
    assert parsed.search_params == [('a', '1'), ('a', '2')]
    assert str(parsed) == 'at://alice.test/app.bsky.feed.post/key?a=1&a=2'


def test_equality_distinguishes_values_despite_hash_collision(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(AtUri, '__hash__', lambda self: 7)
    left = AtUri.from_str('at://alice.test/app.bsky.feed.post/one')
    right = AtUri.from_str('at://alice.test/app.bsky.feed.post/two')
    assert hash(left) == hash(right)
    assert left != right
    assert left == AtUri.from_str(str(left))
    assert left != str(left)


def test_component_comparison_detects_wrong_record_key() -> None:
    model = UriModel('alice.test', 'app.bsky.feed.post', 'one')
    corrupted = AtUri.make(model.host, model.collection, 'two')
    with pytest.raises(AssertionError):
        assert_matches_model(corrupted, model)
