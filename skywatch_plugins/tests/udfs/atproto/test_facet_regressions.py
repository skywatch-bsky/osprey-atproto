from types import SimpleNamespace

import pytest
from udfs.atproto.facets import LinksFromFacets, MentionsFromFacets, TagsFromFacets, _normalize_uri


@pytest.mark.parametrize(
    'extractor,feature,expected',
    [
        (
            LinksFromFacets,
            {'$type': 'app.bsky.richtext.facet#link', 'uri': 'HTTPS://EXAMPLE.TEST/Case'},
            ['https://example.test/Case'],
        ),
        (
            MentionsFromFacets,
            {'$type': 'app.bsky.richtext.facet#mention', 'did': 'did:plc:ABC'},
            ['did:plc:abc'],
        ),
        (TagsFromFacets, {'$type': 'app.bsky.richtext.facet#tag', 'tag': 'Case'}, ['case']),
    ],
)
@pytest.mark.parametrize('empty_facet', [{}, {'features': []}])
def test_empty_facet_does_not_hide_later_features(
    extractor: type[LinksFromFacets] | type[MentionsFromFacets] | type[TagsFromFacets],
    feature: dict[str, str],
    expected: list[str],
    empty_facet: dict[str, object],
) -> None:
    context = SimpleNamespace(
        get_data=lambda: {'operation': {'record': {'facets': [empty_facet, {'features': [feature]}]}}}
    )

    assert extractor.execute(object.__new__(extractor), context, None) == expected


def test_uri_normalization_preserves_case_sensitive_credentials() -> None:
    assert (
        _normalize_uri('HTTPS://User:PaSS@EXAMPLE.TEST:443/Path?Key=VaL#Frag')
        == 'https://User:PaSS@example.test:443/Path?Key=VaL#Frag'
    )
