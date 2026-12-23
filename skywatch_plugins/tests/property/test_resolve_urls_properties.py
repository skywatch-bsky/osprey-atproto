"""Positional URL resolution against a deterministic cache/redirect model."""

import asyncio
from dataclasses import dataclass, field
from types import SimpleNamespace

import pytest
import udfs.resolve_urls as urls
from hypothesis import example, given
from hypothesis import strategies as st


@dataclass
class RecordingCache:
    values: dict[str, str] = field(default_factory=dict)
    reads: list[str] = field(default_factory=list)
    writes: list[tuple[str, str, int]] = field(default_factory=list)

    async def get_str(self, key: str) -> str:
        self.reads.append(key)
        return self.values.get(key, '')

    async def set(self, key: str, value: str, ttl: int) -> None:
        self.writes.append((key, value, ttl))
        self.values[key] = value


@dataclass(frozen=True)
class UrlCase:
    raw: str
    canonical: str
    key: str | None
    result: str


CASES = (
    UrlCase(
        'short.example/A',
        'https://short.example/A',
        'resolved-url:https://short.example/A',
        'https://final.example/A',
    ),
    UrlCase(
        'https://SHORT.EXAMPLE/A',
        'https://SHORT.EXAMPLE/A',
        'resolved-url:https://short.example/A',
        'https://final.example/A',
    ),
    UrlCase(
        'https://short.example/a',
        'https://short.example/a',
        'resolved-url:https://short.example/a',
        'https://final.example/a',
    ),
    UrlCase(
        'https://short.example/same',
        'https://short.example/same',
        'resolved-url:https://short.example/same',
        'https://short.example/same',
    ),
    UrlCase(
        'www.short.example/B?X=1#F',
        'https://www.short.example/B?X=1#F',
        'resolved-url:https://www.short.example/B?X=1#F',
        'https://final.example/B',
    ),
    UrlCase('plain.example/A', 'https://plain.example/A', None, 'https://plain.example/A'),
    UrlCase(
        'https://short.example.evil/A',
        'https://short.example.evil/A',
        None,
        'https://short.example.evil/A',
    ),
    UrlCase('https://[', 'https://[', None, 'https://['),
)


@given(indices=st.lists(st.integers(0, len(CASES) - 1), max_size=35), warm=st.booleans())
@example(indices=[], warm=False)
@example(indices=[0, 5, 1, 2, 0, 3, 3, 4, 6, 7], warm=False)
@example(indices=[0, 1, 2, 0], warm=True)
def test_url_batches_preserve_positions_and_cache_only_changes(indices: list[int], warm: bool) -> None:
    cache = RecordingCache()
    if warm:
        cache.values['resolved-url:https://short.example/A'] = 'https://warm.example/A'
    model = dict(cache.values)
    expected: list[str] = []
    reads: list[str] = []
    writes: list[tuple[str, str, int]] = []
    requests: list[str] = []
    for index in indices:
        case = CASES[index]
        if case.key is None:
            expected.append(case.canonical)
            continue
        reads.append(case.key)
        if case.key in model:
            expected.append(model[case.key])
            continue
        requests.append(case.canonical)
        expected.append(case.result)
        if case.result != case.canonical:
            model[case.key] = case.result
            writes.append((case.key, case.result, 3 * 24 * 60 * 60))

    observed_requests: list[str] = []

    async def resolve_http(value: str) -> str:
        observed_requests.append(value)
        return next(case.result for case in CASES if case.canonical == value)

    arguments = SimpleNamespace(urls=[CASES[index].raw for index in indices], list='shorteners')
    original = list(arguments.urls)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(urls, 'async_cache_client', cache)
        patch.setattr(urls, '_resolve_url_http', resolve_http)
        patch.setattr(urls.list_cache, 'get_list', lambda *args, **kwargs: {'short.example'})
        udf = urls.ResolveShortenedUrls(None, arguments)
        actual = asyncio.run(udf.async_execute(None, arguments))
    assert actual == expected
    assert arguments.urls == original
    assert cache.reads == reads
    assert cache.writes == writes
    assert cache.values == model
    assert observed_requests == requests


@given(
    path=st.text(alphabet='aAzZ09/_-', max_size=30).map(
        lambda value: '/' + value + ';Params?Key=Value#Fragment'
    )
)
@example(path='/AbC;Params?Key=Value#Fragment')
def test_cache_normalization_preserves_case_sensitive_suffix(path: str) -> None:
    assert (
        urls._normalize_url_for_cache('HTTPS://SHORT.EXAMPLE' + path) == 'https://short.example' + path
    )
