# pattern: Functional Core
"""URI expectations built from components, independently of production parsing."""

from dataclasses import dataclass
from urllib.parse import quote_plus

from hypothesis import strategies as st


@dataclass(frozen=True)
class UriModel:
    host: str
    collection: str = ''
    rkey: str = ''
    query: tuple[tuple[str, str], ...] = ()
    fragment: str = ''

    @property
    def path(self) -> str:
        return '/'.join(('', self.collection, self.rkey)).rstrip('/')

    @property
    def search(self) -> str:
        return '&'.join(f'{quote_plus(k)}={quote_plus(v)}' for k, v in self.query)

    def render(self, *, scheme: bool = True) -> str:
        suffix = f'?{self.search}' if self.query else ''
        suffix += f'#{self.fragment}' if self.fragment else ''
        return f'{"at://" if scheme else ""}{self.host}{self.path or "/"}{suffix}'


HOSTS = st.one_of(
    st.text('abcdefghijklmnopqrstuvwxyz0123456789', min_size=1, max_size=16).map(
        lambda name: f'{name}.example.test'
    ),
    st.text('abcdefghijklmnopqrstuvwxyz234567', min_size=24, max_size=24).map(
        lambda identifier: f'did:plc:{identifier}'
    ),
)
QUERY_TEXT = st.text('abAB09 ?&=+#/%é雪', min_size=1, max_size=12)


@st.composite
def uri_models(draw: st.DrawFn) -> UriModel:
    host = draw(HOSTS)
    collection = draw(st.sampled_from(('', 'app.bsky.feed.post', 'com.example.record')))
    if not collection:
        return UriModel(host)
    rkey = draw(st.text('abcXYZ012-_~.', max_size=16))
    query = draw(st.lists(st.tuples(QUERY_TEXT, QUERY_TEXT), max_size=5))
    fragment = draw(st.text('abAB09/é雪', max_size=10))
    return UriModel(host, collection, rkey, tuple(query), fragment)
