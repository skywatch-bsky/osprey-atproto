from types import SimpleNamespace

import pytest
from hypothesis import example, given
from hypothesis import strategies as st
from udfs.atproto.facets import LinksFromFacets, MentionsFromFacets, TagsFromFacets, _normalize_uri

from .facet_model import FACETS, FacetModel, FeatureModel, expected_values

EXTRACTORS = {'link': LinksFromFacets, 'mention': MentionsFromFacets, 'tag': TagsFromFacets}


def extract(facets: tuple[FacetModel, ...], kind: str) -> list[str]:
    context = SimpleNamespace(
        get_data=lambda: {'operation': {'record': {'facets': [facet.wire() for facet in facets]}}}
    )
    extractor = EXTRACTORS[kind]
    return extractor.execute(object.__new__(extractor), context, None)


def assert_extraction_matches(actual: list[str], expected: list[str]) -> None:
    assert actual == expected


@given(FACETS)
@example(())
@example((FacetModel(()), FacetModel((FeatureModel('link', 'HTTPS://EXAMPLE.TEST/Case'),))))
@example(
    (FacetModel(None), FacetModel((FeatureModel('mention', 'did:plc:ABC'), FeatureModel('tag', 'ÉΣ'))))
)
@example((FacetModel((FeatureModel('tag', 'Repeat'), FeatureModel('tag', 'Repeat'))),))
def test_all_features_preserve_order_duplicates_and_normalization(
    facets: tuple[FacetModel, ...],
) -> None:
    for kind in EXTRACTORS:
        assert_extraction_matches(extract(facets, kind), expected_values(facets, kind))


@given(FACETS, FACETS)
def test_concatenating_facets_concatenates_extractions(
    left: tuple[FacetModel, ...], right: tuple[FacetModel, ...]
) -> None:
    for kind in EXTRACTORS:
        assert extract(left + right, kind) == extract(left, kind) + extract(right, kind)


@pytest.mark.parametrize('empty', [FacetModel(None), FacetModel(())])
@pytest.mark.parametrize(
    'kind,value', [('link', 'HTTPS://EXAMPLE.TEST/Case'), ('mention', 'did:plc:ABC'), ('tag', 'Case')]
)
def test_empty_facet_does_not_hide_later_features(empty: FacetModel, kind: str, value: str) -> None:
    facets = (empty, FacetModel((FeatureModel(kind, value),)))
    assert extract(facets, kind) == expected_values(facets, kind)


@pytest.mark.parametrize(
    'data',
    [
        {},
        {'operation': {}},
        {'operation': {'record': {}}},
        {'operation': {'record': {'facets': None}}},
        {'operation': {'record': {'facets': {}}}},
    ],
)
def test_absent_or_non_list_facets_are_empty(data: dict[str, object]) -> None:
    context = SimpleNamespace(get_data=lambda: data)
    for extractor in EXTRACTORS.values():
        assert extractor.execute(object.__new__(extractor), context, None) == []


@given(st.text('abAB09-_%', min_size=1, max_size=20))
@example('UserPaSS')
def test_uri_normalization_preserves_generated_credentials_and_suffix(value: str) -> None:
    uri = f'HTTPS://{value}:{value}@EXAMPLE.TEST:443/{value}?Key={value}#{value}'
    expected = f'https://{value}:{value}@example.test:443/{value}?Key={value}#{value}'
    assert _normalize_uri(uri) == expected
    assert _normalize_uri(expected) == expected


def test_uri_normalization_preserves_case_sensitive_credentials() -> None:
    assert (
        _normalize_uri('HTTPS://User:PaSS@EXAMPLE.TEST:443/Path?Key=VaL#Frag')
        == 'https://User:PaSS@example.test:443/Path?Key=VaL#Frag'
    )


@pytest.mark.parametrize('corrupted', [[], ['b', 'a'], ['a', 'b', 'b'], ['A', 'b']])
def test_extraction_comparison_detects_loss_reordering_duplicates_and_case(corrupted: list[str]) -> None:
    with pytest.raises(AssertionError):
        assert_extraction_matches(corrupted, ['a', 'b'])
