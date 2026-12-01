# pattern: Functional Core
"""Facet expectations derived from typed features before wire dictionaries exist."""

from dataclasses import dataclass
from typing import Literal
from urllib.parse import quote

from hypothesis import strategies as st


@dataclass(frozen=True)
class FeatureModel:
    kind: Literal['link', 'mention', 'tag', 'unknown', 'missing_type', 'missing_value']
    value: str

    def wire(self) -> dict[str, str]:
        if self.kind == 'missing_type':
            return {'uri': self.value}
        if self.kind == 'missing_value':
            return {'$type': 'app.bsky.richtext.facet#link'}
        key = {'link': 'uri', 'mention': 'did', 'tag': 'tag'}.get(self.kind, 'value')
        return {'$type': f'app.bsky.richtext.facet#{self.kind}', key: self.value}


@dataclass(frozen=True)
class FacetModel:
    features: tuple[FeatureModel, ...] | None

    def wire(self) -> dict[str, object]:
        if self.features is None:
            return {'index': {'byteStart': 0, 'byteEnd': 1}}
        return {'features': [feature.wire() for feature in self.features]}


def expected_values(facets: tuple[FacetModel, ...], kind: str) -> list[str]:
    values = [feature.value for facet in facets for feature in (facet.features or ()) if feature.kind == kind]
    if kind == 'link':
        # Generated links have a deliberately mixed-case scheme and authority,
        # and an independently constructed case-sensitive path/query/fragment.
        return [value.replace('HTTPS://EXAMPLE.TEST', 'https://example.test', 1) for value in values]
    return [value.lower() for value in values]


TEXT = st.text('abAB09éÉ雪İΣ/#?=&+%', max_size=15)
FEATURES = st.one_of(
    TEXT.map(lambda value: FeatureModel('link', f'HTTPS://EXAMPLE.TEST/{quote(value, safe="")}?Key=VaL#Frag')),
    TEXT.map(lambda value: FeatureModel('mention', f'did:plc:{value}')),
    TEXT.map(lambda value: FeatureModel('tag', value)),
    st.builds(FeatureModel, st.sampled_from(('unknown', 'missing_type', 'missing_value')), TEXT),
)
FACETS = st.lists(
    st.one_of(
        st.just(FacetModel(None)),
        st.lists(FEATURES, max_size=5).map(lambda features: FacetModel(tuple(features))),
    ),
    max_size=8,
).map(tuple)
