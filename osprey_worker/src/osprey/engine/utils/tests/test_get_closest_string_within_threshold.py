from typing import List, Optional

import pytest
from osprey.engine.utils.get_closest_string_within_threshold import get_closest_string_within_threshold


@pytest.mark.parametrize(
    'string, candidates, expected',
    [
        ('USERNAME', ['UserName', 'USERNAMW'], 'UserName'),
        ('UserNaem', ['UserName'], 'UserName'),
        ('UserName', ['GuildId', 'GuildName'], None),
        ('Foo', ['GuildId', 'Food'], None),
    ],
)
def test_get_closest_string_within_threshold(
    string: str, candidates: List[str], expected: Optional[str]
) -> None:
    assert get_closest_string_within_threshold(string, candidate_strings=candidates) == expected
