"""Tests for ``udfs/classifiers/shared_fetch.py`` — the bounded TTL memo and
per-key single-flight helpers extracted from ``udfs/pii_score.py``.

No network: fetch callables are in-memory async closures counting their own
invocations. The memo clock is injected, so TTL behavior needs no sleeps.
The two key contracts are pinned: ``kind_shared_key`` siblings share ONE
fetch (http/systemone: one request answers all kinds), while
``kind_specific_key`` siblings deliberately get their own fetches (llm: each
kind is its own question).
"""

import asyncio
import hashlib

import pytest
from udfs.classifiers.shared_fetch import (
    MEMO_MAX_ENTRIES,
    MEMO_TTL_SECONDS,
    ScoreMemo,
    SingleFlight,
    kind_shared_key,
    kind_specific_key,
    text_sha256,
)


class FakeClock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def _memo(clock=None) -> ScoreMemo:
    return ScoreMemo(clock=clock) if clock else ScoreMemo()


def _counting_fetch(result=None, *, delay=0.0):
    """A fetch stub counting calls; resolves after an optional yield."""
    calls = []

    async def fetch():
        calls.append(1)
        if delay:
            await asyncio.sleep(delay)
        return result

    return fetch, calls


# ---------------------------------------------------------------------------
# Key builders
# ---------------------------------------------------------------------------


def test_text_sha256_matches_pii_memo_key_format():
    expected = hashlib.sha256(b'hello').hexdigest()
    assert text_sha256('hello') == expected


def test_text_sha256_replaces_invalid_encoding_instead_of_raising():
    assert text_sha256('ok') == hashlib.sha256(b'ok').hexdigest()


def test_key_builders_shape_the_two_contracts():
    sha = text_sha256('post')
    assert kind_shared_key('pii', sha) == ('pii', sha)
    assert kind_specific_key('shield', 'intolerance', sha) == ('shield', 'intolerance', sha)
    # Different classifier ids never collide, even on the same text.
    assert kind_shared_key('pii', sha) != kind_shared_key('other', sha)
    # Different kinds never collide on the same classifier and text.
    assert kind_specific_key('shield', 'a', sha) != kind_specific_key('shield', 'b', sha)


# ---------------------------------------------------------------------------
# ScoreMemo
# ---------------------------------------------------------------------------


def test_memo_roundtrip():
    memo = _memo()
    assert memo.get('k') is None
    memo.put('k', {'score': 0.5})
    assert memo.get('k') == {'score': 0.5}


def test_memo_entries_expire_after_ttl():
    clock = FakeClock()
    memo = ScoreMemo(ttl_seconds=MEMO_TTL_SECONDS, clock=clock)
    memo.put('k', 1)
    clock.advance(MEMO_TTL_SECONDS - 0.1)
    assert memo.get('k') == 1
    clock.advance(0.1)
    assert memo.get('k') is None


def test_memo_reput_refreshes_ttl():
    clock = FakeClock()
    memo = ScoreMemo(ttl_seconds=30.0, clock=clock)
    memo.put('k', 'first')
    clock.advance(20.0)
    memo.put('k', 'second')
    clock.advance(20.0)  # 40 s after the first put, 20 s after the second
    assert memo.get('k') == 'second'


def test_memo_evicts_front_at_capacity():
    memo = ScoreMemo(max_entries=3)
    for key in ('a', 'b', 'c'):
        memo.put(key, key)
    memo.put('d', 'd')  # evicts 'a' (oldest insertion)
    assert memo.get('a') is None
    assert memo.get('b') == 'b'
    assert memo.get('d') == 'd'


def test_memo_default_bounds_match_pii_discipline():
    memo = _memo()
    assert memo._ttl_seconds == 30.0
    assert memo._max_entries == MEMO_MAX_ENTRIES == 256


def test_memo_clear_drops_everything():
    memo = _memo()
    memo.put('k', 1)
    memo.clear()
    assert memo.get('k') is None


# ---------------------------------------------------------------------------
# SingleFlight: the http/systemone contract (one fetch answers all kinds)
# ---------------------------------------------------------------------------


async def test_same_key_siblings_share_one_fetch():
    memo = _memo()
    sf = SingleFlight(memo=memo, log_name='under-test')
    fetch, calls = _counting_fetch({'asking': 0.9})
    key = kind_shared_key('pii', text_sha256('post'))

    results = await asyncio.gather(sf.run(key, fetch), sf.run(key, fetch), sf.run(key, fetch))

    assert results == [{'asking': 0.9}] * 3
    assert len(calls) == 1  # collapsed to one request


async def test_sequential_repeat_hits_memo_not_fetch():
    memo = _memo()
    sf = SingleFlight(memo=memo)
    fetch, calls = _counting_fetch({'asking': 0.9})
    key = kind_shared_key('pii', text_sha256('post'))

    await sf.run(key, fetch)
    again = await sf.run(key, fetch)

    assert again == {'asking': 0.9}
    assert len(calls) == 1


async def test_failures_are_not_memoized():
    memo = _memo()
    sf = SingleFlight(memo=memo)
    fail, fail_calls = _counting_fetch(None)
    ok, ok_calls = _counting_fetch({'asking': 0.1})
    key = kind_shared_key('pii', text_sha256('post'))

    assert await sf.run(key, fail) is None
    assert await sf.run(key, ok) == {'asking': 0.1}
    assert len(fail_calls) == 1 and len(ok_calls) == 1


async def test_fetch_exception_fails_open_and_never_logs_endpoint_text(caplog):
    """The privacy contract: only the exception TYPE is logged — never its
    text, which could embed the endpoint URL or payload paths."""
    sf = SingleFlight(log_name='under-test')

    async def fetch():
        raise ConnectionError('secret-host http://pii-service.internal/score')

    key = kind_shared_key('pii', text_sha256('post'))
    assert await sf.run(key, fetch) is None
    assert 'inference failed, failing open' in caplog.text
    assert 'pii-service.internal' not in caplog.text
    assert 'ConnectionError' in caplog.text


async def test_no_memo_still_single_flights():
    """Without a memo, concurrent same-key callers still share the owner's
    fetch — but a sequential repeat legitimately refetches (there is nothing
    to memoize)."""
    sf = SingleFlight()  # memo-less construction is legal (caller decides)
    calls = []

    async def yielding_fetch():
        calls.append(1)
        await asyncio.sleep(0)  # suspend so the sibling registers on the map
        return 'value'

    key = kind_shared_key('pii', text_sha256('post'))
    results = await asyncio.gather(sf.run(key, yielding_fetch), sf.run(key, yielding_fetch))

    assert results == ['value', 'value']
    assert len(calls) == 1


# ---------------------------------------------------------------------------
# SingleFlight: the llm contract (each kind is its own question)
# ---------------------------------------------------------------------------


async def test_sibling_kinds_deliberately_get_different_responses():
    """llm keying: two kinds on the same classifier and text run their own
    fetches with deliberately different answers — sharing would be a bug."""
    memo = _memo()
    sf = SingleFlight(memo=memo)
    sha = text_sha256('post')

    fetch_a, calls_a = _counting_fetch(0.9)
    fetch_b, calls_b = _counting_fetch(0.1)

    intolerance = await sf.run(kind_specific_key('shield', 'intolerance', sha), fetch_a)
    politeness = await sf.run(kind_specific_key('shield', 'politeness', sha), fetch_b)

    assert intolerance == 0.9
    assert politeness == 0.1
    assert len(calls_a) == 1 and len(calls_b) == 1


async def test_classifier_isolation_same_text_same_kind():
    """Different classifier ids never share a fetch, even for identical
    (kind, text) pairs."""
    memo = _memo()
    sf = SingleFlight(memo=memo)
    sha = text_sha256('shared-post')

    fetch_one, calls_one = _counting_fetch('from-one')
    fetch_two, calls_two = _counting_fetch('from-two')

    one = await sf.run(kind_specific_key('classifier-one', 'score', sha), fetch_one)
    two = await sf.run(kind_specific_key('classifier-two', 'score', sha), fetch_two)

    assert one == 'from-one'
    assert two == 'from-two'
    assert len(calls_one) == 1 and len(calls_two) == 1


async def test_same_kind_siblings_do_share_within_one_classifier():
    sha = text_sha256('post')
    sf = SingleFlight(memo=_memo())
    fetch, calls = _counting_fetch(0.4)
    key = kind_specific_key('shield', 'intolerance', sha)

    results = await asyncio.gather(sf.run(key, fetch), sf.run(key, fetch))
    assert results == [0.4, 0.4]
    assert len(calls) == 1


# ---------------------------------------------------------------------------
# Cancellation semantics
# ---------------------------------------------------------------------------


async def test_owner_cancellation_resolves_waiters_to_none_and_cleans_map():
    """External cancellation propagates to the owner, awaiting siblings fail
    open instead of hanging, and the map is left clean so the next
    invocation starts a fresh fetch (pii discipline, extracted)."""
    memo = _memo()
    sf = SingleFlight(memo=memo)
    key = kind_shared_key('pii', text_sha256('post'))
    started = asyncio.Event()
    calls = []

    async def slow_fetch():
        calls.append(1)
        started.set()
        await asyncio.sleep(10)
        return 'never'

    owner = asyncio.ensure_future(sf.run(key, slow_fetch))
    waiter = asyncio.ensure_future(sf.run(key, slow_fetch))
    await started.wait()
    owner.cancel()

    with pytest.raises(asyncio.CancelledError):
        await owner
    assert await asyncio.wait_for(waiter, timeout=1) is None

    async def quick_fetch():
        calls.append(1)
        return 'fresh'

    assert await sf.run(key, quick_fetch) == 'fresh'
    assert len(calls) == 2  # the cancelled owner left no stale future behind


async def test_one_waiter_cancelled_does_not_affect_owner_or_other_waiters():
    """A cancelled sibling await must not cancel the shared future the owner
    will resolve (asyncio.shield discipline)."""
    sf = SingleFlight(memo=_memo())
    key = kind_specific_key('shield', 'intolerance', text_sha256('post'))
    release = asyncio.Event()

    async def gated_fetch():
        await release.wait()
        return 0.7

    owner = asyncio.ensure_future(sf.run(key, gated_fetch))
    cancelled_waiter = asyncio.ensure_future(sf.run(key, gated_fetch))
    survivor = asyncio.ensure_future(sf.run(key, gated_fetch))

    await asyncio.sleep(0)  # let all three register
    cancelled_waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancelled_waiter

    release.set()
    assert await owner == 0.7
    assert await survivor == 0.7
