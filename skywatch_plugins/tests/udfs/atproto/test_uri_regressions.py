import pytest  # noqa: TC002  # annotation runtime-resolved (get_type_hints)
from udfs.atproto.lib.uri import AtUri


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
