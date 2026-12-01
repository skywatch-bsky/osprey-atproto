"""Tests for the ResolveHostIps UDF.

Covers the AC.1-AC.9 matrix from plan-001: registration, A+AAAA resolution with
sorting/dedup, 30-day positive / 1-day negative Redis caching, glob exclusions,
IP-literal passthrough, the 5-minute in-process memo, input normalization, and
the ``execute_async`` flag. DNS and Redis are always mocked; there is no
live-network or live-Redis dependency.

Follows tests/udfs/test_shield.py conventions: ``MagicMock(spec=...)``
arguments, patching at the module seam, and an autouse fixture that clears the
production memo container before and after each test. Clock control goes
through the module's ``_now`` indirection (never ``time.monotonic`` itself).
"""

import asyncio
import threading
from collections import OrderedDict
from typing import get_args, get_origin, get_type_hints
from unittest.mock import AsyncMock, MagicMock, patch

import aiodns.error
import pycares
import pytest
import udfs.resolve_host_ips as rhi
from register_async_plugins import register_udfs as _async_register_udfs  # noqa: F401  (parity reference)
from udfs.resolve_host_ips import ResolveHostIps, ResolveHostIpsArguments


def _ares(code):
    """An aiodns-style error carrying the pycares errno in args[0]."""
    return aiodns.error.DNSError(code, 'mock ares failure')


def _exec(udf, args):
    """Drive the async-native UDF from sync test bodies."""
    return asyncio.run(udf.async_execute(MagicMock(), args))


HOST = 'shimeji.us-east.host.bsky.network'
CACHE_KEY = f'host-ip:{HOST}'

# Default mocked answer for HOST: one v4 + one v6 address (sorted order puts the
# v6 string first since '2' < '6').
A_ADDRESS = '62.169.31.85'
AAAA_ADDRESS = '2a02:4780:1:6::1343'
SORTED_IPS = [AAAA_ADDRESS, A_ADDRESS]
JOINED_IPS = ','.join(SORTED_IPS)

_UNSET = object()


def _mock_args(host=HOST, exclude=None):
    """Create a MagicMock that looks like ResolveHostIpsArguments."""
    args = MagicMock(spec=ResolveHostIpsArguments)
    args.host = host
    args.exclude = exclude if exclude is not None else []
    return args


def _make_udf(host=HOST, exclude=None):
    return ResolveHostIps(MagicMock(), _mock_args(host=host, exclude=exclude))


def _answer(*addresses):
    """An aiodns answer stand-in: iterable of records with .host."""
    rdatas = []
    for address in addresses:
        rdata = MagicMock()
        rdata.host = address
        rdatas.append(rdata)
    return rdatas


def _set_dns_answers(mock_resolver, a=_UNSET, aaaa=_UNSET):
    """Route mocked resolver.query by rdtype; exception values are raised."""
    if a is _UNSET:
        a = _answer(A_ADDRESS)
    if aaaa is _UNSET:
        aaaa = _answer(AAAA_ADDRESS)

    async def query(host, rdtype):
        value = {'A': a, 'AAAA': aaaa}[rdtype]
        if isinstance(value, BaseException):
            raise value
        return value

    mock_resolver.query = AsyncMock(side_effect=query)


class FakeClock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


@pytest.fixture(autouse=True)
def _isolate_module_state():
    """Clear the production memo container around each test.

    The memo is module-level state keyed on the normalized host; without
    clearing it, an earlier test's resolution would leak into later tests. The
    production container is cleared and restored rather than replaced, so the
    suite (and ``test_memo_is_production_container``) exercises the real
    OrderedDict the eviction strategy depends on.
    """
    rhi._memo.clear()
    yield
    rhi._memo.clear()


@pytest.fixture
def mock_cache():
    """async_cache_client stand-in defaulting to Redis-miss ('') semantics."""
    with patch.object(rhi, 'async_cache_client') as cache:
        cache.get_str = AsyncMock(return_value='')
        cache.set = AsyncMock()
        yield cache


@pytest.fixture
def mock_resolver():
    with patch.object(rhi, 'resolver') as resolver:
        yield resolver


class TestRegistration:
    def test_registered_in_register_udfs(self):
        # I/O UDFs are async-native as of #45 and register under the async group.
        import register_async_plugins

        assert ResolveHostIps in register_async_plugins.register_udfs()

    def test_arguments_fields(self):
        """ResolveHostIpsArguments declares host: str and exclude: List[str]."""
        hints = get_type_hints(ResolveHostIpsArguments)
        assert hints.get('host') is str
        exclude_hint = hints.get('exclude')
        assert get_origin(exclude_hint) is list
        assert get_args(exclude_hint) == (str,)

    def test_result_type_is_list_of_str(self):
        import typing

        base = ResolveHostIps.__orig_bases__[0]
        result_type = typing.get_args(base)[1]
        assert result_type == typing.List[str]

    def test_execute_async_is_true(self):
        assert ResolveHostIps.execute_async is True


class TestResolution:
    def test_resolves_a_and_aaaa_sorted_deduped(self, mock_cache, mock_resolver):
        # Duplicated within one answer and across families: set semantics
        # collapse both, then the result is sorted.
        _set_dns_answers(
            mock_resolver,
            a=_answer('9.9.9.9', '1.1.1.1', '9.9.9.9'),
            aaaa=_answer('1.1.1.1'),
        )
        result = _exec(_make_udf(), _mock_args())
        assert result == ['1.1.1.1', '9.9.9.9']
        assert mock_resolver.query.call_count == 2  # A + AAAA

    def test_aaaa_no_answer_returns_a_only(self, mock_cache, mock_resolver):
        _set_dns_answers(mock_resolver, aaaa=_ares(pycares.errno.ARES_ENODATA))
        result = _exec(_make_udf(), _mock_args())
        assert result == [A_ADDRESS]

    def test_nxdomain_returns_empty(self, mock_cache, mock_resolver):
        mock_resolver.query.side_effect = _ares(pycares.errno.ARES_ENOTFOUND)
        assert _exec(_make_udf(), _mock_args()) == []

    def test_timeout_returns_empty(self, mock_cache, mock_resolver):
        mock_resolver.query.side_effect = _ares(pycares.errno.ARES_ETIMEOUT)
        assert _exec(_make_udf(), _mock_args()) == []

    def test_unexpected_resolver_error_negatively_cached(self, mock_cache, mock_resolver):
        """The blanket per-family handler also fail-opens on non-dns errors."""
        mock_resolver.query.side_effect = ValueError('unexpected resolver failure')
        assert _exec(_make_udf(), _mock_args()) == []
        mock_cache.set.assert_called_once_with(CACHE_KEY, '-', rhi.DAY)

    def test_dns_deadline_shared_across_families(self, mock_cache, mock_resolver, monkeypatch):
        """AAAA receives the remaining budget, not a fresh one, after a slow A."""
        clock = FakeClock(now=1000.0)
        monkeypatch.setattr(rhi, '_now', clock)
        budgets = []
        real_wait_for = asyncio.wait_for

        async def _query(host, rdtype):
            if rdtype == 'A':
                clock.advance(1.5)  # the A lookup burns 1.5s of the shared budget
                return _answer(A_ADDRESS)
            return _answer(AAAA_ADDRESS)

        mock_resolver.query = AsyncMock(side_effect=_query)

        async def recording_wait_for(awaitable, timeout=None):
            budgets.append(timeout)
            return await real_wait_for(awaitable, timeout=timeout)

        monkeypatch.setattr(rhi.asyncio, 'wait_for', recording_wait_for)
        result = _exec(_make_udf(), _mock_args())
        assert result == SORTED_IPS
        assert budgets[0] == pytest.approx(rhi._DNS_LIFETIME_SECONDS)
        assert budgets[1] == pytest.approx(rhi._DNS_LIFETIME_SECONDS - 1.5)


class TestRedisCache:
    def test_cache_hit_skips_dns(self, mock_cache, mock_resolver):
        mock_cache.get_str.return_value = JOINED_IPS
        udf = _make_udf()
        assert _exec(udf, _mock_args()) == SORTED_IPS
        # Serve the second call from Redis again: the memo is cleared between
        # calls so this genuinely exercises the Redis read path, not the memo.
        rhi._memo.clear()
        assert _exec(udf, _mock_args()) == SORTED_IPS
        mock_resolver.query.assert_not_called()
        assert mock_cache.get_str.call_count == 2

    def test_cache_miss_writes_30d_ttl(self, mock_cache, mock_resolver):
        _set_dns_answers(mock_resolver)
        result = _exec(_make_udf(), _mock_args())
        assert result == SORTED_IPS
        mock_cache.set.assert_called_once_with(CACHE_KEY, JOINED_IPS, 30 * rhi.DAY)

    def test_negative_result_cached_one_day(self, mock_cache, mock_resolver):
        mock_resolver.query.side_effect = _ares(pycares.errno.ARES_ENOTFOUND)
        assert _exec(_make_udf(), _mock_args()) == []
        mock_cache.set.assert_called_once_with(CACHE_KEY, '-', rhi.DAY)

    def test_negative_hit_skips_dns_on_second_call(self, mock_cache, mock_resolver):
        mock_cache.get_str.return_value = '-'
        udf = _make_udf()
        assert _exec(udf, _mock_args()) == []
        # The memo is cleared between calls so the second call exercises the
        # Redis negative-hit path specifically.
        rhi._memo.clear()
        assert _exec(udf, _mock_args()) == []
        mock_resolver.query.assert_not_called()
        assert mock_cache.get_str.call_count == 2
        mock_cache.set.assert_not_called()


class TestExclusions:
    def test_excluded_glob_short_circuits_io(self, mock_cache, mock_resolver):
        exclude = ['*.bsky.network']
        result = _exec(_make_udf(exclude=exclude), _mock_args(exclude=exclude))
        assert result == []
        mock_cache.get_str.assert_not_called()
        mock_cache.set.assert_not_called()
        mock_resolver.query.assert_not_called()

    def test_excluded_glob_spans_dots(self, mock_cache, mock_resolver):
        """``*.bsky.network`` matches multi-label hosts like *.host.bsky.network."""
        exclude = ['*.bsky.network']
        result = _exec(_make_udf(exclude=exclude), _mock_args(exclude=exclude))
        assert result == []

    def test_glob_case_insensitive(self, mock_cache, mock_resolver):
        exclude = ['*.BSKY.NETWORK']
        result = _exec(_make_udf(exclude=exclude), _mock_args(exclude=exclude))
        assert result == []
        mock_cache.get_str.assert_not_called()
        mock_resolver.query.assert_not_called()

    def test_non_matching_host_still_resolves(self, mock_cache, mock_resolver):
        _set_dns_answers(mock_resolver)
        exclude = ['*.bsky.network']
        result = _exec(
            _make_udf(host='aidgaza.site', exclude=exclude), _mock_args(host='aidgaza.site', exclude=exclude)
        )
        assert result == SORTED_IPS
        mock_cache.set.assert_called_once_with('host-ip:aidgaza.site', JOINED_IPS, 30 * rhi.DAY)


class TestMemo:
    def test_memo_serves_second_call_without_redis(self, mock_cache, mock_resolver):
        _set_dns_answers(mock_resolver)
        udf = _make_udf()
        first = _exec(udf, _mock_args())
        second = _exec(udf, _mock_args())
        assert first == second
        # In-process memo serves the second call: exactly one Redis GET.
        assert mock_cache.get_str.call_count == 1
        assert mock_resolver.query.call_count == 2

    def test_memo_expires_then_reads_redis(self, mock_cache, mock_resolver, monkeypatch):
        clock = FakeClock(now=1000.0)
        monkeypatch.setattr(rhi, '_now', clock)
        _set_dns_answers(mock_resolver)
        mock_cache.get_str.side_effect = ['', JOINED_IPS]
        udf = _make_udf()
        assert _exec(udf, _mock_args()) == SORTED_IPS
        clock.advance(rhi._MEMO_TTL + 1)
        assert _exec(udf, _mock_args()) == SORTED_IPS
        # The second call expired out of the memo and read Redis again; the
        # resolver was not invoked a second time.
        assert mock_cache.get_str.call_count == 2
        assert mock_resolver.query.call_count == 2

    def test_negative_result_memoized(self, mock_cache, mock_resolver):
        mock_resolver.query.side_effect = _ares(pycares.errno.ARES_ENOTFOUND)
        udf = _make_udf()
        assert _exec(udf, _mock_args()) == []
        assert _exec(udf, _mock_args()) == []
        assert mock_cache.get_str.call_count == 1
        assert mock_resolver.query.call_count == 2

    def test_eviction_walks_expired_prefix_only(self, monkeypatch):
        """Insertion order is expiry order, so eviction drops the expired prefix
        from the front without scanning the whole memo."""
        clock = FakeClock(now=1000.0)
        monkeypatch.setattr(rhi, '_now', clock)
        monkeypatch.setattr(rhi, '_MEMO_MAX_ENTRIES', 10_000)
        rhi._memo_put('old.example', ['1.1.1.1'])
        clock.advance(rhi._MEMO_TTL + 1)
        rhi._memo_put('new.example', ['2.2.2.2'])
        rhi._memo_evict()
        assert 'old.example' not in rhi._memo
        assert 'new.example' in rhi._memo

    def test_memo_thread_safety_under_eviction(self, monkeypatch):
        """Regression net: concurrent puts + expiry-pops at the cap never raise.

        Before the memo was lock-guarded, a ``_memo_get`` expiry-pop could race
        ``_memo_evict``'s stale snapshot and raise KeyError out of ``execute``.
        """
        monkeypatch.setattr(rhi, '_MEMO_MAX_ENTRIES', 64)
        clock = FakeClock(now=1000.0)
        monkeypatch.setattr(rhi, '_now', clock)
        errors = []
        barrier = threading.Barrier(4)

        def putter(worker):
            barrier.wait()
            try:
                for j in range(500):
                    rhi._memo_put(f'host{worker}-{j}.example', ['1.2.3.4'])
            except Exception as e:
                errors.append(e)

        def getter():
            barrier.wait()
            try:
                for j in range(500):
                    clock.advance(rhi._MEMO_TTL)  # make entries look expired
                    rhi._memo_get(f'host0-{j}.example')
            except Exception as e:
                errors.append(e)

        threads = [threading.Thread(target=putter, args=(worker,)) for worker in range(3)]
        threads.append(threading.Thread(target=getter))
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert not errors
        assert len(rhi._memo) <= 64

    def test_memo_refresh_keeps_expiry_prefix_order(self, monkeypatch):
        """Refreshing an entry must move it to the dict end.

        Eviction walks an expiry-ordered prefix, so a refresh that only
        updates the expiry in place strands a live entry at the front, where
        capacity eviction drops it while expired entries behind it survive.
        """
        clock = FakeClock(now=1000.0)
        monkeypatch.setattr(rhi, '_now', clock)
        monkeypatch.setattr(rhi, '_MEMO_MAX_ENTRIES', 3)
        rhi._memo_put('a.example', ['1.1.1.1'])  # expiry 1000 + _MEMO_TTL
        clock.advance(1)
        rhi._memo_put('b.example', ['2.2.2.2'])  # expiry 1001 + _MEMO_TTL
        clock.advance(1)  # the refresh must happen on a later tick than b's insert,
        # or both entries share the same expiry and "live" is not distinguishable
        rhi._memo_put('a.example', ['9.9.9.9'])  # expiry 1002 + _MEMO_TTL, moved to end
        assert list(rhi._memo) == ['b.example', 'a.example']
        assert rhi._memo['a.example'][1] == ['9.9.9.9']
        # Advance exactly to b's expiry: b is expired, the refreshed a is not.
        clock.advance(rhi._MEMO_TTL - 1)
        rhi._memo_put('c.example', ['3.3.3.3'])  # below the cap, no eviction yet
        rhi._memo_put('d.example', ['4.4.4.4'])  # cap reached: eviction runs
        # The refreshed live entry survives the expired entry ahead of it.
        assert 'b.example' not in rhi._memo
        assert 'a.example' in rhi._memo
        assert rhi._memo['a.example'][1] == ['9.9.9.9']
        assert set(rhi._memo) == {'a.example', 'c.example', 'd.example'}

    def test_memo_is_production_container(self):
        """Eviction relies on OrderedDict front-removal semantics; guard the
        production container choice against regression to a plain dict.

        The autouse fixture clears (never replaces) the production memo, so
        this asserts the actual module object.
        """
        assert isinstance(rhi._memo, OrderedDict)

    def test_memo_bounded_when_cap_exceeded(self, monkeypatch):
        monkeypatch.setattr(rhi, '_MEMO_MAX_ENTRIES', 3)
        for i in range(5):
            rhi._memo_put(f'host{i}.example', ['1.2.3.4'])
        # The memo stays at the cap and the oldest insertions were evicted.
        assert len(rhi._memo) == 3
        assert set(rhi._memo) == {'host2.example', 'host3.example', 'host4.example'}

    def test_memo_evicts_expired_before_oldest(self, monkeypatch):
        clock = FakeClock(now=1000.0)
        monkeypatch.setattr(rhi, '_now', clock)
        monkeypatch.setattr(rhi, '_MEMO_MAX_ENTRIES', 3)
        rhi._memo_put('a.example', ['1.1.1.1'])
        clock.advance(rhi._MEMO_TTL + 1)
        rhi._memo_put('b.example', ['2.2.2.2'])
        rhi._memo_put('c.example', ['3.3.3.3'])
        rhi._memo_put('d.example', ['4.4.4.4'])  # triggers eviction: 'a' is expired
        assert 'a.example' not in rhi._memo
        assert set(rhi._memo) == {'b.example', 'c.example', 'd.example'}


class TestIpLiteral:
    def test_ip_literal_passthrough_no_io(self, mock_cache, mock_resolver):
        for host in (A_ADDRESS, AAAA_ADDRESS, 'fe80::1%eth0'):
            result = _exec(_make_udf(host=host), _mock_args(host=host))
            assert result == [host]
        mock_cache.get_str.assert_not_called()
        mock_cache.set.assert_not_called()
        mock_resolver.query.assert_not_called()

    def test_bracketed_ipv6_authority_unwrapped_no_io(self, mock_cache, mock_resolver):
        for host in ('[2001:db8::1]', '[2001:db8::1]:443'):
            result = _exec(_make_udf(host=host), _mock_args(host=host))
            assert result == ['2001:db8::1']
        mock_cache.get_str.assert_not_called()
        mock_cache.set.assert_not_called()
        mock_resolver.query.assert_not_called()

    def test_ip_literal_respects_exclusions(self, mock_cache, mock_resolver):
        """The literal check runs after exclusions, so globs can veto literals."""
        exclude = ['62.169.*']
        result = _exec(_make_udf(host=A_ADDRESS, exclude=exclude), _mock_args(host=A_ADDRESS, exclude=exclude))
        assert result == []
        mock_cache.get_str.assert_not_called()
        mock_resolver.query.assert_not_called()


class TestNormalization:
    def test_scheme_and_trailing_dot_normalized(self, mock_cache, mock_resolver):
        _set_dns_answers(mock_resolver)
        udf = _make_udf()
        for host in ('https://foo.example.com/', 'foo.example.com.', 'FOO.Example.COM'):
            result = _exec(udf, _mock_args(host=host))
            assert result == SORTED_IPS
        # All input variants share one normalized cache entry: one Redis GET,
        # one resolution, one cache write keyed on the bare hostname.
        assert mock_cache.get_str.call_count == 1
        assert mock_resolver.query.call_count == 2
        assert mock_cache.set.call_args[0][0] == 'host-ip:foo.example.com'

    def test_port_and_userinfo_normalized(self, mock_cache, mock_resolver):
        _set_dns_answers(mock_resolver)
        udf = _make_udf()
        for host in ('example.com:8080', 'user@example.com', 'https://example.com:8080/'):
            assert _exec(udf, _mock_args(host=host)) == SORTED_IPS
        # All variants share the bare-hostname cache entry.
        assert mock_cache.get_str.call_count == 1
        assert mock_resolver.query.call_count == 2
        assert mock_cache.set.call_args[0][0] == 'host-ip:example.com'

    def test_scheme_less_path_normalized(self, mock_cache, mock_resolver):
        _set_dns_answers(mock_resolver)
        udf = _make_udf()
        for host in ('example.com/path', 'example.com/'):
            assert _exec(udf, _mock_args(host=host)) == SORTED_IPS
        # Both variants share the bare-hostname cache entry.
        assert mock_cache.get_str.call_count == 1
        assert mock_resolver.query.call_count == 2
        assert mock_cache.set.call_args[0][0] == 'host-ip:example.com'

    def test_malformed_scheme_input_returns_empty(self, mock_cache, mock_resolver):
        """Malformed authorities raise inside urlparse; the UDF must fail open."""
        for host in ('https://[', 'https://[::1', 'https://[bad]', 'https://foo／bar'):
            result = _exec(_make_udf(host=host), _mock_args(host=host))
            assert result == []
        mock_cache.get_str.assert_not_called()
        mock_cache.set.assert_not_called()
        mock_resolver.query.assert_not_called()

    def test_at_sign_inside_path_does_not_change_authority(self, mock_cache, mock_resolver):
        """An ``@`` inside a scheme-less path must not hijack the authority."""
        _set_dns_answers(mock_resolver)
        udf = _make_udf()
        for host in (
            'evil.example/path@safe.bsky.network',
            'evil.example?next=@safe.bsky.network',
            'evil.example#fragment=@safe.bsky.network',
            'user@example.com/path@other.example',
        ):
            assert _exec(udf, _mock_args(host=host)) == SORTED_IPS
        assert mock_cache.set.call_args_list[0][0][0] == 'host-ip:evil.example'
        assert mock_cache.set.call_args_list[1][0][0] == 'host-ip:example.com'

    def test_embedded_scheme_in_path_treated_as_host_path(self, mock_cache, mock_resolver):
        """Scheme detection is anchored: a ``://`` inside a path does not
        switch the input into URL parsing mode."""
        host = 'example.com/redirect/https://target.example'
        _set_dns_answers(mock_resolver)
        result = _exec(_make_udf(host=host), _mock_args(host=host))
        assert result == SORTED_IPS
        assert mock_cache.set.call_args[0][0] == 'host-ip:example.com'

    def test_empty_host_returns_empty(self, mock_cache, mock_resolver):
        for host in ('', '   ', 'https://'):
            result = _exec(_make_udf(host=host), _mock_args(host=host))
            assert result == []
        mock_cache.get_str.assert_not_called()
        mock_cache.set.assert_not_called()
        mock_resolver.query.assert_not_called()
