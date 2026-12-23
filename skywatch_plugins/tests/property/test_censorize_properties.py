"""Independent character-filter and Cartesian-product transform models."""

import itertools
import unicodedata
from types import SimpleNamespace

from hypothesis import example, given
from hypothesis import strategies as st
from udfs.censorize import CleanString, censorize, create_censorize_regex


@given(
    text=st.text(max_size=100),
    zero_width=st.booleans(),
    underlines=st.booleans(),
    space_likes=st.booleans(),
    single_quotes=st.booleans(),
)
@example(
    text=" a_\u035a\u200b\u200e*∗٭ꭈ𐌟'\n",
    zero_width=True,
    underlines=True,
    space_likes=True,
    single_quotes=True,
)
@example(text='', zero_width=False, underlines=False, space_likes=False, single_quotes=False)
def test_clean_string_matches_character_filter(
    text: str, zero_width: bool, underlines: bool, space_likes: bool, single_quotes: bool
) -> None:
    expected = ''.join(
        char
        for char in text
        if not (
            (zero_width and char in '\u200b\u200e')
            or (underlines and unicodedata.category(char) == 'Mn')
            or (space_likes and char in '*∗٭ꭈ𐌟')
            or (single_quotes and char == "'")
        )
    )
    arguments = SimpleNamespace(
        s=text,
        zero_width=zero_width,
        underlines=underlines,
        space_likes=space_likes,
        single_quotes=single_quotes,
    )
    udf = CleanString(None, arguments)
    actual = udf._execute(arguments)
    assert actual == expected
    arguments.s = actual
    assert udf._execute(arguments) == actual
    assert len(actual) <= len(text)


REPLACEMENTS = st.dictionaries(
    st.sampled_from(tuple('ab?')),
    st.lists(st.sampled_from(('', 'a', 'B', '?', '[', 'xy', 'é')), max_size=3),
)


@given(token=st.text(alphabet='ab?Ω', max_size=5), replacements=REPLACEMENTS)
@example(token='', replacements={})
@example(token='aa?', replacements={'a': ['', 'x', 'x'], '?': ['[', 'xy']})
@example(token='ab', replacements={'a': []})
def test_censorize_matches_cartesian_product(token: str, replacements: dict[str, list[str]]) -> None:
    expected = [
        ''.join(parts) for parts in itertools.product(*(replacements.get(c, [c]) for c in token))
    ]
    assert censorize(token, replacements) == expected


@given(
    token=st.text(alphabet='abc', min_size=1, max_size=7), plural=st.booleans(), substrings=st.booleans()
)
@example(token='abc', plural=True, substrings=False)
def test_censor_regex_matches_constructed_obfuscations(
    token: str, plural: bool, substrings: bool
) -> None:
    replacements = {'a': ['a', '@'], 'b': ['b', '8'], 'c': ['c', '('], 's': ['s', '$']}
    obfuscated = '_#'.join(replacements[char][-1] for char in token)
    regex = create_censorize_regex(token, plural, substrings, replacements)
    assert regex.search(' ' + obfuscated + ('$' if plural else '') + ' ') is not None
    assert (regex.search('X' + obfuscated + 'Y') is not None) == substrings
