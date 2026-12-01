"""Tests for the async ``ResolveShortenedUrls`` UDF (issue #45).

HTTP is faked at the shared-session seam and Redis at the async cache seam:
no live network. Covers the positional-output contract, HEAD→GET fallback,
cache hit/miss/write-only-on-change, and non-shortener passthrough.
"""

import asyncio
from unittest.mock import MagicMock

import pytest
import udfs.resolve_urls as ru


class _FakeResponse:
    def __init__(self, final_url):
        self.url = final_url

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class FakeHttpSession:
    def __init__(self, *, head_url=None, head_exc=None, get_url=None, get_exc=None):
        self.head_calls = 0
        self.get_calls = 0
        self._head_url = head_url
        self._head_exc = head_exc
        self._get_url = get_url
        self._get_exc = get_exc

    def head(self, url, **kwargs):
        self.head_calls += 1
        if self._head_exc is not None:
            raise self._head_exc
        return _FakeResponse(self._head_url or url)

    def get(self, url, **kwargs):
        self.get_calls += 1
        if self._get_exc is not None:
            raise self._get_exc
        return _FakeResponse(self._get_url or url)


@pytest.fixture
def cache(monkeypatch):
    import udfs.cache as cache_mod

    class _Fake:
        initialized = True

        def __init__(self):
            self.values = {}

        async def get_str(self, key, default=''):
            return self.values.get(key, default)

        async def set(self, key, val, ttl_seconds=0):
            self.values[key] = val

    fake = _Fake()
    monkeypatch.setattr(cache_mod, 'async_cache_client', fake)
    monkeypatch.setattr(ru, 'async_cache_client', fake)  # resolve_urls binds its own name
    return fake


@pytest.fixture
def http(monkeypatch):
    session = FakeHttpSession()

    async def _get_session():
        return session

    monkeypatch.setattr(ru, 'get_shared_session', _get_session)
    return session


def _args(urls):
    args = MagicMock(spec=ru.ResolveShortenedUrlsArguments)
    args.urls = urls
    args.list = 'url_shorteners'
    return args


_SHORTENERS = {'t.co', 'bit.ly'}


@pytest.fixture
def shortener_list(monkeypatch):
    monkeypatch.setattr(ru.list_cache, 'get_list', lambda name, case_sensitive=False: _SHORTENERS)


async def test_positional_contract_and_resolution(cache, http, shortener_list):
    http._head_url = 'https://final.example/abc'
    args = _args(['https://t.co/abc', 'https://example.com/page'])
    udf = ru.ResolveShortenedUrls(MagicMock(), args)
    resolved = await udf.async_execute(MagicMock(), args)

    assert resolved == ['https://final.example/abc', 'https://example.com/page']


async def test_head_failure_falls_back_to_get(cache, http, shortener_list):
    http._head_exc = RuntimeError('blocked')
    args = _args(['https://bit.ly/x'])

    udf = ru.ResolveShortenedUrls(MagicMock(), args)
    resolved = await udf.async_execute(MagicMock(), args)

    assert http.head_calls == 1
    assert http.get_calls == 1
    assert resolved == ['https://bit.ly/x']  # GET also failed → fail-open to original


async def test_successful_resolution_is_cached(cache, http, shortener_list):
    http._head_url = 'https://final.example/1'
    args = _args(['https://t.co/1'])

    udf = ru.ResolveShortenedUrls(MagicMock(), args)
    await udf.async_execute(MagicMock(), args)

    cache_key = ru._CACHE_PREFIX + ru._normalize_url_for_cache('https://t.co/1')
    assert cache.values[cache_key] == 'https://final.example/1'

    # Second evaluation serves from cache: no HTTP.
    http._head_url = 'https://final.example/SHOULD-NOT-BE-USED'
    second = await udf.async_execute(MagicMock(), args)
    assert second == ['https://final.example/1']
    assert http.head_calls == 1


async def test_unchanged_resolution_is_not_cached(cache, http, shortener_list):
    # The endpoint returns the input unchanged (404-ish behavior): no cache
    # write, per the documented only-changed-successful-resolutions contract.
    args = _args(['https://t.co/dead'])
    udf = ru.ResolveShortenedUrls(MagicMock(), args)
    await udf.async_execute(MagicMock(), args)
    assert cache.values == {}


async def test_transport_errors_fail_open(cache, http, shortener_list):
    http._head_exc = RuntimeError('down')
    http._get_exc = asyncio.TimeoutError()
    args = _args(['https://t.co/x'])

    udf = ru.ResolveShortenedUrls(MagicMock(), args)
    resolved = await udf.async_execute(MagicMock(), args)
    assert resolved == ['https://t.co/x']
    assert cache.values == {}


async def test_schemeless_input_gets_https(cache, http, shortener_list):
    # 't.co/x' is not a shortener match until the scheme is ensured.
    args = _args(['t.co/no-scheme'])
    udf = ru.ResolveShortenedUrls(MagicMock(), args)
    resolved = await udf.async_execute(MagicMock(), args)
    assert resolved == ['https://t.co/no-scheme']


async def test_www_prefix_matches_shortener(cache, http, shortener_list):
    http._head_url = 'https://final.example/www'
    args = _args(['https://www.t.co/a'])
    udf = ru.ResolveShortenedUrls(MagicMock(), args)
    resolved = await udf.async_execute(MagicMock(), args)
    assert resolved == ['https://final.example/www']
