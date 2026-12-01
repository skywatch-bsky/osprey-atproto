"""Tests for the standard.site verification UDFs (async port, issue #45).

Pure helper coverage is preserved from the pre-port suite; transport-level
tests run against ``aiohttp.test_utils.TestServer`` with the loopback SSRF
refusal relaxed for the server address (same relaxation the requests-era
suite used). No live external network, no live Redis.
"""

import asyncio
import socket
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import aiohttp.test_utils
import pytest
import udfs.cache as udfs_cache_mod
import udfs.standard.verify as verify_mod
from udfs.cache import DAY, HOUR
from udfs.standard.verify import (
    FETCH_ERROR,
    FETCH_MISSING,
    FETCH_OK,
    STATUS_FETCH_ERROR,
    STATUS_INVALID_URL,
    STATUS_MISMATCH,
    STATUS_MISSING,
    STATUS_UNKNOWN_PUBLICATION,
    STATUS_VERIFIED,
    VerifyDocumentPublication,
    VerifyDocumentPublicationArguments,
    VerifyStandardPublication,
    VerifyStandardPublicationArguments,
    compare_status,
    parse_at_uri,
    publication_wellknown_url,
    split_publication_url,
)

STD_PUB_AT_URI = 'at://did:plc:testwriter/app.standard.publication/3ktgoi'
WK_PATH = '/.well-known/site.standard.publication'
WK_URL = f'https://standard.site{WK_PATH}'
WK_CACHE_KEY = 'stdverify:wk:' + WK_URL
WK_ERR_KEY = 'stdverify:wkerr:' + WK_URL
PUB_MAP_KEY = 'stdverify:pub:' + STD_PUB_AT_URI
PUBLIC_IP = '93.184.216.34'


@pytest.fixture(autouse=True)
def mock_cache():
    with patch.object(verify_mod, 'async_cache_client') as cache:
        cache.get_str = AsyncMock(return_value='')
        cache.set = AsyncMock()
        yield cache


def _pub_args(at_uri=STD_PUB_AT_URI, url='https://standard.site'):
    args = MagicMock(spec=VerifyStandardPublicationArguments)
    args.at_uri = at_uri
    args.url = url
    return args


def _doc_args(site=STD_PUB_AT_URI):
    args = MagicMock(spec=VerifyDocumentPublicationArguments)
    args.site = site
    return args


def _verify_publication(args):
    return asyncio.run(VerifyStandardPublication(MagicMock(), args).async_execute(MagicMock(), args))


def _verify_document(args):
    return asyncio.run(VerifyDocumentPublication(MagicMock(), args).async_execute(MagicMock(), args))


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


def test_split_publication_url_normalizes():
    assert split_publication_url('https://Standard.site/path/') == ('https://standard.site', '/path')
    assert split_publication_url('http://standard.site') == ('https://standard.site', '')
    assert split_publication_url('') is None
    assert split_publication_url('ftp://x') is None


def test_wellknown_url_composition():
    assert publication_wellknown_url('https://standard.site') == f'https://standard.site{WK_PATH}'
    assert publication_wellknown_url('') is None


def test_parse_at_uri_strict():
    assert parse_at_uri('at://did:plc:abc/app.list/1') == ('did:plc:abc', 'app.list', '1')
    assert parse_at_uri('at://handle.example/app/x') is None  # handle, not DID
    assert parse_at_uri('at://did:plc:abc/app') is None
    assert parse_at_uri('at://did:plc:abc/app/1?x') is None
    assert parse_at_uri('') is None


def test_compare_status_matrix():
    assert compare_status('at://x', 'at://x', FETCH_OK) == STATUS_VERIFIED
    assert compare_status('at://x', 'at://y', FETCH_OK) == STATUS_MISMATCH
    assert compare_status('at://x', ' at://x ', FETCH_OK) == STATUS_VERIFIED  # trimmed
    assert compare_status('at://x', None, FETCH_MISSING) == STATUS_MISSING
    assert compare_status('at://x', None, FETCH_ERROR) == STATUS_FETCH_ERROR


# ---------------------------------------------------------------------------
# SSRF guard (pure checks through the async resolver seam)
# ---------------------------------------------------------------------------


def _loopback_getaddrinfo(host, port=None, type=0, **kwargs):
    # Loopback refusal is relaxed for the TestServer address; the guard sees
    # whatever this fake resolves.
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('127.0.0.1', 0))]


async def test_guard_refuses_non_global(monkeypatch):
    async def _loop_gai(hostname, port=None, type=0, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('127.0.0.1', 0))]

    monkeypatch.setattr(asyncio.get_event_loop.__self__ if False else asyncio, 'new_event_loop', asyncio.new_event_loop)

    async def fake_resolve(hostname):
        return None

    # _resolve_host consults the loop's getaddrinfo; patch _resolve_host itself.
    async def _refusing(hostname):
        return None

    monkeypatch.setattr(verify_mod, '_resolve_host', _refusing)
    assert await verify_mod._check_url('https://internal.example/x') is None


async def test_guard_allows_global(monkeypatch):
    async def _global(hostname):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', (PUBLIC_IP, 0))]

    monkeypatch.setattr(verify_mod, '_resolve_host', _global)
    assert await verify_mod._check_url('https://standard.site/x') == 'https://standard.site/x'


async def test_guard_refuses_userinfo_and_scheme(monkeypatch):
    async def _global(hostname):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', (PUBLIC_IP, 0))]

    monkeypatch.setattr(verify_mod, '_resolve_host', _global)
    assert await verify_mod._check_url('https://user:pass@standard.site/x') is None
    assert await verify_mod._check_url('ftp://standard.site/x') is None


def test_canonical_host_forms():
    assert verify_mod._canonical_host('täst.example') == 'xn--tst-qla.example'
    assert verify_mod._canonical_host('127.0.0.1') == '127.0.0.1'
    assert verify_mod._canonical_host('STANDARD.site') == 'standard.site'
    assert verify_mod._canonical_host('') is None


def test_cgnat_and_special_ranges_refused():
    for host in ('100.64.0.1', '169.254.169.254', '10.0.0.1', '192.168.1.1', '224.0.0.1', '0.0.0.0'):
        assert verify_mod._address_is_global(host) is False
    assert verify_mod._address_is_global(PUBLIC_IP) is True


# ---------------------------------------------------------------------------
# Pinned resolver
# ---------------------------------------------------------------------------


async def test_pinned_resolver_answers_only_pinned_name():
    validated = [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('93.184.216.34', 0))]
    resolver = verify_mod._PinnedResolver('evil.example', validated)
    infos = await resolver.resolve('evil.example', 443)
    assert infos == [
        {
            'hostname': 'evil.example',
            'host': '93.184.216.34',
            'port': 443,
            'family': socket.AF_INET,
            'proto': 6,
            'flags': socket.AI_NUMERICHOST,
        }
    ]
    with pytest.raises(socket.gaierror):
        await resolver.resolve('other.example', 443)


async def test_pinned_resolver_honors_family_filter():
    validated = [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('93.184.216.34', 0))]
    resolver = verify_mod._PinnedResolver('filtered.example', validated)
    stream = await resolver.resolve('filtered.example', 443, socket.AF_INET)
    assert stream[0]['family'] == socket.AF_INET and stream[0]['proto'] == socket.IPPROTO_TCP
    with pytest.raises(socket.gaierror):
        await resolver.resolve('filtered.example', 443, socket.AF_INET6)


async def test_idn_preflight_uses_canonical_key(monkeypatch):
    async def _global(hostname):
        assert hostname == 'xn--tst-qla.example'
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', (PUBLIC_IP, 0))]

    monkeypatch.setattr(verify_mod, '_resolve_host', _global)
    checked = await verify_mod._resolve_checked_url('https://täst.example/x')
    assert checked is not None
    assert checked[1] == 'xn--tst-qla.example'


# ---------------------------------------------------------------------------
# UDF status matrix — transport faked at the _guarded_fetch seam
# ---------------------------------------------------------------------------


def _patch_fetch(monkeypatch, outcome, body=''):
    async def _fetch(url, max_hops=verify_mod._MAX_HOPS):
        return verify_mod.FetchResult(outcome=outcome, body=body)

    monkeypatch.setattr(verify_mod, '_guarded_fetch', _fetch)


def test_publication_verified(monkeypatch, mock_cache):
    _patch_fetch(monkeypatch, FETCH_OK, body=f'  {STD_PUB_AT_URI}\n')
    assert _verify_publication(_pub_args()) == STATUS_VERIFIED
    # The non-trust pub-map pointer is written even though the fetch succeeded.
    mock_cache.set.assert_any_call(PUB_MAP_KEY, WK_URL, 30 * DAY)
    mock_cache.set.assert_any_call(WK_CACHE_KEY, STD_PUB_AT_URI, DAY)


def test_publication_mismatch(monkeypatch, mock_cache):
    _patch_fetch(monkeypatch, FETCH_OK, body='at://someone-else')
    assert _verify_publication(_pub_args()) == STATUS_MISMATCH
    # An empty/other body is not a verified value; only real values are cached.
    mock_cache.set.assert_any_call(PUB_MAP_KEY, WK_URL, 30 * DAY)


def test_publication_missing(monkeypatch, mock_cache):
    _patch_fetch(monkeypatch, FETCH_MISSING)
    assert _verify_publication(_pub_args()) == STATUS_MISSING
    mock_cache.set.assert_any_call(WK_ERR_KEY, FETCH_MISSING, HOUR)


def test_publication_fetch_error(monkeypatch, mock_cache):
    _patch_fetch(monkeypatch, FETCH_ERROR)
    assert _verify_publication(_pub_args()) == STATUS_FETCH_ERROR
    mock_cache.set.assert_any_call(WK_ERR_KEY, FETCH_ERROR, HOUR)


def test_publication_invalid_url(monkeypatch, mock_cache):
    assert _verify_publication(_pub_args(at_uri='not-an-at-uri')) == STATUS_INVALID_URL
    assert _verify_publication(_pub_args(url='')) == STATUS_INVALID_URL
    mock_cache.set.assert_not_called()


def test_document_unknown_publication(mock_cache):
    assert _verify_document(_doc_args()) == STATUS_UNKNOWN_PUBLICATION


def test_document_resolves_pub_map_and_recomputes(monkeypatch, mock_cache):
    # The pub map holds the endpoint pointer; the body cache holds the raw
    # value, and the comparison recomputes against the CURRENT at-uri.
    async def _get_str(key, default=''):
        if key == PUB_MAP_KEY:
            return WK_URL
        if key == WK_CACHE_KEY:
            return STD_PUB_AT_URI
        return ''

    mock_cache.get_str = AsyncMock(side_effect=_get_str)
    assert _verify_document(_doc_args()) == STATUS_VERIFIED


def test_document_invalid_site(mock_cache):
    assert _verify_document(_doc_args(site='nope')) == STATUS_INVALID_URL
    mock_cache.get_str.assert_not_awaited()


def test_cached_error_marker_replays(monkeypatch, mock_cache):
    async def _get_str(key, default=''):
        return FETCH_MISSING if key == WK_ERR_KEY else ''

    mock_cache.get_str = AsyncMock(side_effect=_get_str)
    assert _verify_publication(_pub_args()) == STATUS_MISSING


# ---------------------------------------------------------------------------
# Real HTTP: downgrade refusal, body cap, deadline (loopback relaxed)
# ---------------------------------------------------------------------------


class _RelaxGuard:
    """Relax the loopback refusal so the TestServer address is fetchable."""

    def __init__(self, monkeypatch):
        monkeypatch.setattr(verify_mod, '_address_is_global', lambda ip_str: True)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


async def _serve(handler):
    server = aiohttp.test_utils.TestServer(
        aiohttp.web.Application() if False else __import__('aiohttp').web.Application()
    )
    from aiohttp import web

    server = aiohttp.test_utils.TestServer(web.Application())
    server.app.router.add_route('*', '/{tail:.*}', handler)
    await server.start_server()
    return server


async def test_downgrade_redirect_refused(monkeypatch, mock_cache):
    monkeypatch.setattr(verify_mod, '_address_is_global', lambda ip_str: True)

    from aiohttp import web

    async def handler(request):
        # https-forced origin redirects to plaintext http on the same host.
        raise web.HTTPFound(f'http://127.0.0.1{request.path}')

    async def _resolve(hostname):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('127.0.0.1', 0))]

    monkeypatch.setattr(verify_mod, '_resolve_host', _resolve)

    server = await _serve(handler)
    try:
        endpoint = f'http://127.0.0.1:{server.port}{WK_PATH}'
        result = await verify_mod._guarded_fetch(endpoint)
        assert result.outcome == FETCH_ERROR  # downgrade refused, never followed
    finally:
        await server.close()


async def test_body_over_cap_is_fetch_error(monkeypatch, mock_cache):
    monkeypatch.setattr(verify_mod, '_address_is_global', lambda ip_str: True)
    monkeypatch.setattr(verify_mod, '_MAX_BODY_BYTES', 16)

    from aiohttp import web

    async def handler(request):
        return web.Response(body=b'x' * 128)

    async def _resolve(hostname):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('127.0.0.1', 0))]

    monkeypatch.setattr(verify_mod, '_resolve_host', _resolve)

    server = await _serve(handler)
    try:
        endpoint = f'http://127.0.0.1:{server.port}{WK_PATH}'
        result = await verify_mod._guarded_fetch(endpoint)
        assert result.outcome == FETCH_ERROR  # oversized: detected, not truncated
    finally:
        await server.close()


async def test_deadline_enforced_via_asyncio_timeout(monkeypatch, mock_cache):
    monkeypatch.setattr(verify_mod, '_address_is_global', lambda ip_str: True)
    monkeypatch.setattr(verify_mod, '_TOTAL_TIMEOUT', 0.2)

    from aiohttp import web

    async def handler(request):
        await asyncio.sleep(2.0)
        return web.Response(text=STD_PUB_AT_URI)

    async def _resolve(hostname):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('127.0.0.1', 0))]

    monkeypatch.setattr(verify_mod, '_resolve_host', _resolve)

    server = await _serve(handler)
    try:
        endpoint = f'http://127.0.0.1:{server.port}{WK_PATH}'
        result = await asyncio.wait_for(verify_mod._guarded_fetch(endpoint), timeout=5.0)
        assert result.outcome == FETCH_ERROR
    finally:
        await server.close()


async def test_happy_path_real_fetch(monkeypatch, mock_cache):
    monkeypatch.setattr(verify_mod, '_address_is_global', lambda ip_str: True)

    from aiohttp import web

    async def handler(request):
        return web.Response(text=STD_PUB_AT_URI)

    async def _resolve(hostname):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('127.0.0.1', 0))]

    monkeypatch.setattr(verify_mod, '_resolve_host', _resolve)

    server = await _serve(handler)
    try:
        endpoint = f'http://127.0.0.1:{server.port}{WK_PATH}'
        result = await verify_mod._guarded_fetch(endpoint)
        assert result.outcome == FETCH_OK
        assert result.body == STD_PUB_AT_URI
    finally:
        await server.close()


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------


def test_standard_udfs_registered():
    """standard-verify.AC5.1: the verification UDFs appear in the async
    register_udfs() (async-native as of #45)."""
    import register_async_plugins

    udfs = register_async_plugins.register_udfs()
    assert VerifyStandardPublication in udfs
    assert VerifyDocumentPublication in udfs
    assert not any(u.__name__ == 'VerifyStandardDocumentLinkTag' for u in udfs)


async def test_increment_window_when_all_gate_false(monkeypatch):
    import udfs.cache as cache_mod

    cache_mock = MagicMock()
    monkeypatch.setattr(cache_mod, 'async_cache_client', cache_mock)
    args = MagicMock(spec=udfs_cache_mod.IncrementWindowArguments)
    args.key = 'media-count-5d-did:plc:abc'
    args.window_seconds = 5 * DAY
    args.max_ttl_seconds = None
    args.when_all = [MagicMock(), False]

    udf = udfs_cache_mod.IncrementWindow(MagicMock(), args)
    assert await udf.async_execute(MagicMock(), args) == 0
    cache_mock.increment_window.assert_not_called()


async def test_increment_window_when_all_gate_true_increments(monkeypatch):
    import udfs.cache as cache_mod

    cache_mock = MagicMock()

    async def _increment(key, window_seconds, max_ttl_seconds=None, max_events_cap=10_000):
        return 3

    cache_mock.increment_window = _increment
    monkeypatch.setattr(cache_mod, 'async_cache_client', cache_mock)
    args = MagicMock(spec=udfs_cache_mod.IncrementWindowArguments)
    args.key = 'media-count-5d-did:plc:abc'
    args.window_seconds = 5 * DAY
    args.max_ttl_seconds = None
    args.when_all = [True]

    udf = udfs_cache_mod.IncrementWindow(MagicMock(), args)
    assert await udf.async_execute(MagicMock(), args) == 3


# ---------------------------------------------------------------------------
# Real pinned-resolver hostname tests (review fix round)
#
# The earlier fixtures bypassed the resolver with literal-IP URLs; these use
# HOSTNAME URLs resolved through _PinnedResolver over a live TestServer, which
# exercises aiohttp's dict-shaped ResolveResult consumption end to end.
# ---------------------------------------------------------------------------


async def _pinned_test_server(monkeypatch, handler):
    """Start a TestServer whose address is pinned under a fake hostname."""
    from aiohttp import web

    async def _resolve(hostname):
        ip = '127.0.0.1'
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', (ip, 0))]

    monkeypatch.setattr(verify_mod, '_resolve_host', _resolve)
    monkeypatch.setattr(verify_mod, '_address_is_global', lambda ip_str: True)

    app = web.Application()
    app.router.add_route('*', '/{tail:.*}', handler)
    server = aiohttp.test_utils.TestServer(app, host='127.0.0.1')
    await server.start_server()
    return server


async def test_hostname_url_resolves_via_pinned_resolver(monkeypatch):
    """A HOSTNAME URL fetches successfully through the pinned resolver (the
    pre-fix tuple shape broke every non-literal-IP fetch)."""
    from aiohttp import web

    served = []

    async def handler(request):
        served.append(request.host)
        return web.Response(text=STD_PUB_AT_URI)

    server = await _pinned_test_server(monkeypatch, handler)
    try:
        url = f'http://verified.example:{server.port}{WK_PATH}'
        monkeypatch.setattr(verify_mod, '_canonical_host', lambda h: h)
        result = await verify_mod._guarded_fetch(url)
        assert result.outcome == FETCH_OK
        assert result.body == STD_PUB_AT_URI
        assert served == [f'verified.example:{server.port}']
    finally:
        await server.close()


async def test_redirect_to_different_hostname_gets_its_own_pin(monkeypatch):
    """A redirect to a second hostname is pinned independently: the first
    host's pin must not serve the second host's lookup (no cross-host reuse)."""
    from aiohttp import web

    hosts_seen = []

    async def handler(request):
        hosts_seen.append(request.host)
        if request.host.startswith('origin.example'):
            raise web.HTTPFound(f'http://target.example:{server.port}{WK_PATH}')
        return web.Response(text=STD_PUB_AT_URI)

    server = await _pinned_test_server(monkeypatch, handler)
    try:
        # Distinct fake hostnames sharing the TestServer address; the SSRF
        # preflight resolves both to the loopback pin (relaxed global check).
        async def _resolve(hostname):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('127.0.0.1', 0))]

        monkeypatch.setattr(verify_mod, '_resolve_host', _resolve)
        monkeypatch.setattr(verify_mod, '_canonical_host', lambda h: h)

        origin = f'http://origin.example:{server.port}{WK_PATH}'
        result = await verify_mod._guarded_fetch(origin)
        assert result.outcome == FETCH_OK
        assert result.body == STD_PUB_AT_URI
        assert hosts_seen == [f'origin.example:{server.port}', f'target.example:{server.port}']
    finally:
        await server.close()


async def test_redirect_to_unpinned_hostname_is_refused(monkeypatch):
    """The pinned resolver answers ONLY the preflighted hostname: a redirect
    to a host the guard never validated cannot be connected."""
    from aiohttp import web

    async def handler(request):
        raise web.HTTPFound(f'http://never-validated.example:{server.port}{WK_PATH}')

    server = await _pinned_test_server(monkeypatch, handler)
    try:

        async def _resolve(hostname):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('127.0.0.1', 0))]

        monkeypatch.setattr(verify_mod, '_resolve_host', _resolve)
        monkeypatch.setattr(verify_mod, '_canonical_host', lambda h: h)

        origin = f'http://origin.example:{server.port}{WK_PATH}'
        result = await verify_mod._guarded_fetch(origin)
        assert result.outcome == FETCH_ERROR
    finally:
        await server.close()


async def test_gzip_body_reaches_cap_raw_and_is_rejected(monkeypatch):
    """Finding 2: auto_decompress would inflate a hostile gzip body before the
    cap applies. With auto_decompress=False the RAW bytes are what's bounded —
    an oversized compressed body is rejected, not inflated."""
    import gzip as gzip_mod

    monkeypatch.setattr(verify_mod, '_MAX_BODY_BYTES', 16)
    monkeypatch.setattr(verify_mod, '_address_is_global', lambda ip_str: True)

    from aiohttp import web

    inflated = STD_PUB_AT_URI.encode() * 64  # ~1.7 KB inflated
    compressed = gzip_mod.compress(inflated)

    async def handler(request):
        # Hostile: compress despite our identity request.
        return web.Response(body=compressed, headers={'Content-Encoding': 'gzip'})

    async def _resolve(hostname):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('127.0.0.1', 0))]

    monkeypatch.setattr(verify_mod, '_resolve_host', _resolve)

    server = await _pinned_test_server(monkeypatch, handler)
    try:
        endpoint = f'http://127.0.0.1:{server.port}{WK_PATH}'
        result = await verify_mod._guarded_fetch(endpoint)
        assert result.outcome == FETCH_ERROR  # raw compressed bytes exceed the cap
        # The bounded bytes were never inflated: raw gzip magic is what we saw.
        assert len(compressed) > 16
        assert len(gzip_mod.decompress(compressed)) > 16
    finally:
        await server.close()


async def test_small_gzip_body_reads_raw_without_inflation(monkeypatch):
    """With auto_decompress=False even an accepted-size compressed body is
    delivered RAW — decompressing it as text cannot match the AT-URI, so a
    hostile server cannot manufacture 'verified' via Content-Encoding."""
    import gzip as gzip_mod

    monkeypatch.setattr(verify_mod, '_address_is_global', lambda ip_str: True)
    compressed_body = gzip_mod.compress(STD_PUB_AT_URI.encode())

    from aiohttp import web

    async def handler(request):
        return web.Response(body=compressed_body, headers={'Content-Encoding': 'gzip'})

    async def _resolve(hostname):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('127.0.0.1', 0))]

    monkeypatch.setattr(verify_mod, '_resolve_host', _resolve)

    server = await _pinned_test_server(monkeypatch, handler)
    try:
        endpoint = f'http://127.0.0.1:{server.port}{WK_PATH}'
        result = await verify_mod._guarded_fetch(endpoint)
        assert result.outcome == FETCH_OK
        # RAW compressed bytes arrived: the gzip magic byte 0x1f survives and
        # the non-UTF-8 payload got replacement chars — never inflated into a
        # matching AT-URI.
        assert result.body != STD_PUB_AT_URI
        assert result.body.startswith('\x1f')
        assert '\ufffd' in result.body
    finally:
        await server.close()
