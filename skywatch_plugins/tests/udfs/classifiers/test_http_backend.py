"""Tests for the generic ``backend: http`` classifier backend.

The transport is mocked at the module seam (``get_shared_session`` — no live
network), mirroring ``tests/udfs/test_pii_score.py`` and
``tests/udfs/test_shield.py``. Covered here:

- the exact request contract (URL, ``{"text": ...}`` body, Bearer header
  present only when ``api_key_env`` resolves, per-request client timeout,
  redirects refused);
- the ``evaluate(text, kind=None) -> LocalScoreResult`` interface (outcome /
  score / duration, primary-kind default, invalid-kind guard,
  unconfigured-URL inertness with zero I/O);
- the memo/single-flight contract: one request answers all kinds, so
  sibling ``score_kind`` invocations for the same text share ONE HTTP call
  (sequential siblings hit the memo, concurrent siblings share the flight),
  failures are never memoized, and classifiers are isolated per instance;
- outcome classification ported from shield: 429/5xx/4xx/3xx status labels,
  transport failure labels (connect timeout vs connection error vs read
  timeout — raised by the POST or while draining the body), invalid JSON,
  and all-or-nothing payload validation;
- circuit-breaker integration: breaker-worthy failures trip (fast-fail
  ``skipped_breaker_open``), deterministic 4xx never counts, cooldown
  expiry grants exactly one probe whose success closes the breaker;
- cancellation: only caller cancellation propagates, a cancelled request
  abandons a granted HALF_OPEN probe, and cancelling a sibling waiter never
  breaks the owner's flight;
- connection hygiene: the response is released on every path past the POST —
  status errors, parse/validation failures, and cancellation mid-body — so a
  streaming error body cannot starve a bounded connector (unit-asserted on
  the fakes, regression-tested against a real local aiohttp server with a
  bounded connector and never-ending bodies);
- tuning-value degradation: the raw ``timeout`` value degrades independently
  to the 10 s default with a warning — never reaching the 60 s class budget
  even after aiohttp's up-to-one-second deadline rounding. Credential
  resolution failures (config provider or lookup errors) degrade to no
  credential at construction, without crashing it.
"""

import asyncio
import contextlib
import logging
import math
from unittest.mock import MagicMock, patch

import aiohttp
import pytest
import udfs.classifiers.backends.http as http_mod
from aiohttp import web
from udfs.classifiers.backends.local import LocalScoreResult
from udfs.classifiers.config import HttpClassifierSpec, parse_classifiers_yaml

URL = 'http://scorer:9/score'
API_KEY_ENV = 'OSPREY_CLASSIFIER_TEST_KEY'
API_KEY = 'test-bearer-token'
PAYLOAD = {'asking_score': 0.73, 'giving_score': 0.42}


# ---------------------------------------------------------------------------
# Fakes (module-seam stubs; no live network)
# ---------------------------------------------------------------------------


class _FakeResponse:
    def __init__(self, status=200, payload=None, json_error=None):
        self.status = status
        self._payload = payload
        self._json_error = json_error
        self.released = False

    def release(self):
        self.released = True

    async def json(self):
        if self._json_error is not None:
            raise self._json_error
        return self._payload


class _SessionStub:
    """Records every post; ``handler(url, kwargs)`` is an async callable
    returning a response or raising."""

    def __init__(self, handler):
        self.calls = []
        self._handler = handler

    def post(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self._handler(url, kwargs)


def _json_response(payload=PAYLOAD, status=200):
    return _SessionStub(lambda url, kwargs: _return(_FakeResponse(status, payload)))


async def _return(value):
    return value


def _raising(exc):
    return _SessionStub(lambda url, kwargs: async_raise(exc))


async def async_raise(exc):
    raise exc


class _GatedSession:
    """post() awaits ``gate`` before returning the fixed response — lets tests
    hold a request in flight to exercise cancellation and sibling waiting."""

    def __init__(self, response):
        self.gate = asyncio.Event()
        self.calls = []
        self._response = response

    def post(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self._hold()

    async def _hold(self):
        await self.gate.wait()
        return self._response


# ---------------------------------------------------------------------------
# Construction helpers
# ---------------------------------------------------------------------------


def _make_spec(**overrides) -> HttpClassifierSpec:
    attrs = {
        'classifier_id': 'example-pii',
        'url': URL,
        'kinds': {'asking': 'asking_score', 'giving': 'giving_score'},
        'primary': 'asking',
        'api_key_env': API_KEY_ENV,
        'timeout': None,
    }
    attrs.update(overrides)
    return HttpClassifierSpec(**attrs)


def _make_backend(spec=None, *, api_key=API_KEY, **backend_kwargs) -> http_mod.HttpBackend:
    spec = spec if spec is not None else _make_spec()
    with patch('udfs.classifiers.backends.http.CONFIG.instance') as mock_config:
        mock_config.return_value.get_optional_str = lambda key: api_key if key == API_KEY_ENV else None
        return http_mod.HttpBackend(spec, **backend_kwargs)


def _patch_session(monkeypatch, session):
    async def _get_session():
        return session

    monkeypatch.setattr(http_mod, 'get_shared_session', _get_session)


def _clock_at(start=1000.0):
    state = {'t': start}
    return state, lambda: state['t']


# ---------------------------------------------------------------------------
# evaluate() interface and the exact request
# ---------------------------------------------------------------------------


async def test_scores_primary_then_explicit_kind_from_one_request(monkeypatch):
    session = _json_response()
    _patch_session(monkeypatch, session)
    backend = _make_backend()

    primary = await backend.evaluate('hello')
    assert primary.outcome == 'score'
    assert primary.score == pytest.approx(0.73)
    assert primary.duration is not None and primary.duration >= 0

    explicit = await backend.evaluate('hello', 'giving')
    assert explicit.outcome == 'score'
    assert explicit.score == pytest.approx(0.42)

    assert isinstance(primary, LocalScoreResult)
    # One request answered both kinds: the second call hit the memo.
    assert len(session.calls) == 1


async def test_exact_request_shape(monkeypatch):
    session = _json_response()
    _patch_session(monkeypatch, session)
    backend = _make_backend()

    await backend.evaluate('hello')

    url, kwargs = session.calls[0]
    assert url == URL
    assert kwargs['json'] == {'text': 'hello'}
    headers = kwargs['headers']
    assert headers['Content-Type'] == 'application/json'
    assert headers['Authorization'] == f'Bearer {API_KEY}'
    assert 'skywatch-osprey-classifier' in headers['User-Agent']
    assert kwargs['timeout'].total == 10.0
    assert kwargs['allow_redirects'] is False


async def test_no_authorization_header_when_env_unresolved(monkeypatch):
    session = _json_response()
    _patch_session(monkeypatch, session)
    backend = _make_backend(api_key=None)

    result = await backend.evaluate('hello')

    assert result.outcome == 'score'
    assert 'Authorization' not in session.calls[0][1]['headers']


def test_constructor_survives_config_provider_failure(caplog):
    """CONFIG itself unavailable: construction must fail open with no
    credential, and the warning must carry the per-instance log name —
    which therefore has to be initialized before the credential lookup's
    exception handling (regression: it used to be assigned only after this
    resolver ran, so evaluating the warning's arguments raised
    AttributeError inside __init__)."""
    caplog.set_level(logging.WARNING, logger='udfs.classifiers.backends.http')
    with patch('udfs.classifiers.backends.http.CONFIG.instance') as mock_config:
        mock_config.side_effect = RuntimeError('config provider unavailable')
        backend = http_mod.HttpBackend(_make_spec())

    assert backend.api_key is None
    assert backend._log_name == 'ClassifierScore[example-pii]'
    assert 'failed to read config' in caplog.text
    assert 'ClassifierScore[example-pii]' in caplog.text


def test_constructor_survives_credential_lookup_failure(caplog):
    """A raised credential lookup (not merely an unset env var) must also
    fail open: no crash out of the constructor, no credential, warning
    logged under the instance's log name."""
    caplog.set_level(logging.WARNING, logger='udfs.classifiers.backends.http')

    def raise_lookup(key):
        raise KeyError('config storage closed')

    with patch('udfs.classifiers.backends.http.CONFIG.instance') as mock_config:
        mock_config.return_value.get_optional_str = raise_lookup
        backend = http_mod.HttpBackend(_make_spec())

    assert backend.api_key is None
    assert 'failed to read config' in caplog.text
    assert 'ClassifierScore[example-pii]' in caplog.text


async def test_unconfigured_url_is_inert_without_any_io(monkeypatch):
    async def fail_get_session():
        pytest.fail('must not acquire a session when unconfigured')

    monkeypatch.setattr(http_mod, 'get_shared_session', fail_get_session)
    backend = _make_backend(_make_spec(url=''))

    result = await backend.evaluate('hello')

    assert result.outcome == 'skipped_unconfigured'
    assert result.score is None
    assert result.duration is None


async def test_unknown_kind_is_skipped_without_http(monkeypatch):
    def fail(url, kwargs):
        raise AssertionError('must not be called')

    _patch_session(monkeypatch, _SessionStub(fail))
    backend = _make_backend()

    result = await backend.evaluate('hello', 'nope')

    assert result.outcome == 'skipped_invalid_kind'
    assert result.score is None


async def test_parse_tier_spec_feeds_the_backend(monkeypatch):
    document = {
        'classifiers': {
            'ex-pii': {
                'backend': 'http',
                'url': URL,
                'api_key_env': API_KEY_ENV,
                'timeout': 10,
                'primary': 'asking',
                'kinds': {'asking': 'asking_score', 'giving': 'giving_score'},
            }
        }
    }
    parsed = parse_classifiers_yaml(document)
    spec = parsed['ex-pii']
    assert isinstance(spec, HttpClassifierSpec)

    session = _json_response()
    _patch_session(monkeypatch, session)
    backend = _make_backend(spec)

    result = await backend.evaluate('hello', 'giving')

    assert result.outcome == 'score'
    assert result.score == pytest.approx(0.42)


# ---------------------------------------------------------------------------
# Memo + single-flight: one request answers all kinds
# ---------------------------------------------------------------------------


async def test_concurrent_siblings_share_one_request(monkeypatch):
    session = _json_response()
    _patch_session(monkeypatch, session)
    backend = _make_backend()

    results = await asyncio.gather(
        backend.evaluate('hello', 'asking'),
        backend.evaluate('hello', 'giving'),
        backend.evaluate('hello'),
    )

    assert [r.score for r in results] == pytest.approx([0.73, 0.42, 0.73])
    assert all(r.outcome == 'score' for r in results)
    assert len(session.calls) == 1


async def test_different_texts_do_not_share(monkeypatch):
    session = _json_response()
    _patch_session(monkeypatch, session)
    backend = _make_backend()

    await backend.evaluate('one', 'asking')
    await backend.evaluate('two', 'asking')

    assert len(session.calls) == 2


async def test_classifiers_are_isolated(monkeypatch):
    session = _json_response()
    _patch_session(monkeypatch, session)
    backend_a = _make_backend(_make_spec(classifier_id='a'))
    backend_b = _make_backend(_make_spec(classifier_id='b'))

    await backend_a.evaluate('hello', 'asking')
    await backend_b.evaluate('hello', 'asking')

    assert len(session.calls) == 2


async def test_failures_are_never_memoized(monkeypatch):
    session = _json_response(status=503, payload={})
    _patch_session(monkeypatch, session)
    backend = _make_backend()

    first = await backend.evaluate('hello')
    second = await backend.evaluate('hello', 'giving')

    assert first.outcome == 'http_5xx'
    assert second.outcome == 'http_5xx'
    assert len(session.calls) == 2


# ---------------------------------------------------------------------------
# Per-invocation outcome + duration attribution under concurrency
# ---------------------------------------------------------------------------


class _RoutedSession:
    """Routes each post by the request body's text to a per-text async
    handler after an optional delay — lets concurrent DIFFERENT-key flights
    genuinely overlap (each text is its own memo/flight key)."""

    def __init__(self, handlers, delay=0.0):
        self.calls = []
        self._handlers = handlers  # text → async handler(url, kwargs)
        self._delay = delay

    def post(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self._post(url, kwargs)

    async def _post(self, url, kwargs):
        if self._delay:
            await asyncio.sleep(self._delay)
        return await self._handlers[kwargs['json']['text']](url, kwargs)


async def _wait_until(predicate, timeout=2.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() > deadline:
            raise AssertionError('condition not met in time')
        await asyncio.sleep(0.01)


async def test_concurrent_different_keys_attribute_their_own_failures(monkeypatch):
    """Three texts (three flight keys) fail with three DIFFERENT
    classifications at the same time. Each invocation must report its own
    flight's label — a global last-failure ledger would cross-contaminate
    under exactly this interleaving."""

    async def five_hundred(url, kwargs):
        return _FakeResponse(503, {})

    async def four_two_nine(url, kwargs):
        return _FakeResponse(429, {})

    async def four_zero_three(url, kwargs):
        return _FakeResponse(403, {})

    session = _RoutedSession(
        {'one': five_hundred, 'two': four_two_nine, 'three': four_zero_three},
        delay=0.02,
    )
    _patch_session(monkeypatch, session)
    backend = _make_backend()

    results = await asyncio.gather(
        backend.evaluate('one', 'asking'),
        backend.evaluate('two', 'asking'),
        backend.evaluate('three', 'asking'),
    )

    assert [r.outcome for r in results] == ['http_5xx', 'http_429', 'http_4xx']
    assert all(r.score is None for r in results)
    assert all(r.duration is None for r in results)
    assert len(session.calls) == 3


async def test_concurrent_different_keys_succeed_independently_with_own_durations(monkeypatch):
    """Concurrent DIFFERENT-key successes: each invocation owns its key's
    flight, so each reports its own score AND its own request duration."""

    async def resp_one(url, kwargs):
        return _FakeResponse(200, {'asking_score': 0.1, 'giving_score': 0.2})

    async def resp_two(url, kwargs):
        return _FakeResponse(200, {'asking_score': 0.8, 'giving_score': 0.9})

    session = _RoutedSession({'one': resp_one, 'two': resp_two}, delay=0.02)
    _patch_session(monkeypatch, session)
    backend = _make_backend()

    one, two = await asyncio.gather(
        backend.evaluate('one', 'asking'),
        backend.evaluate('two', 'asking'),
    )

    assert one.score == pytest.approx(0.1)
    assert two.score == pytest.approx(0.8)
    assert len(session.calls) == 2
    # Each invocation performed its own real request: both carry durations.
    assert one.duration is not None and one.duration >= 0
    assert two.duration is not None and two.duration >= 0


async def test_memo_hit_does_not_replay_the_request_duration(monkeypatch):
    session = _json_response()
    _patch_session(monkeypatch, session)
    backend = _make_backend()

    fresh = await backend.evaluate('hello')
    memo_hit = await backend.evaluate('hello', 'giving')

    assert fresh.outcome == 'score' and fresh.duration is not None
    assert memo_hit.outcome == 'score' and memo_hit.score is not None
    assert memo_hit.duration is None  # a memo hit is not a real request
    assert len(session.calls) == 1


async def test_concurrent_same_text_only_the_flight_owner_carries_duration(monkeypatch):
    """One request answers all concurrent same-text invocations: exactly ONE
    of them (the flight owner) carries the real duration; the joining
    siblings and the memo re-serve carry none."""
    session = _GatedSession(_FakeResponse(200, PAYLOAD))
    _patch_session(monkeypatch, session)
    backend = _make_backend()

    owner = asyncio.create_task(backend.evaluate('hello', 'asking'))
    await _wait_until(lambda: len(session.calls) == 1)  # owner's request in flight
    siblings = [
        asyncio.create_task(backend.evaluate('hello', kind))
        for kind in ('giving', 'asking')
    ]
    await asyncio.sleep(0.05)  # let the siblings join the flight
    session.gate.set()

    results = await asyncio.gather(owner, *siblings)
    assert all(r.outcome == 'score' for r in results)
    assert len(session.calls) == 1  # single-flight collapse
    assert sum(1 for r in results if r.duration is not None) == 1


async def test_sibling_of_failed_flight_reports_score_unavailable(monkeypatch):
    """Siblings that JOIN a failed flight must not republish the owner's
    classified inference outcome (one real inference, one classified count):
    they report the evaluation-only score_unavailable instead, and the owner
    still reports the exact classification of its own request."""
    session = _GatedSession(_FakeResponse(503, {}))
    _patch_session(monkeypatch, session)
    backend = _make_backend()

    owner = asyncio.create_task(backend.evaluate('hello', 'asking'))
    await _wait_until(lambda: len(session.calls) == 1)
    siblings = [asyncio.create_task(backend.evaluate('hello', 'giving')) for _ in range(2)]
    await asyncio.sleep(0.05)  # siblings now await the owner's flight
    session.gate.set()

    owner_result, *sib_results = await asyncio.gather(owner, *siblings)
    assert owner_result.outcome == 'http_5xx'
    for r in sib_results:
        assert r.outcome == 'score_unavailable'
        assert r.score is None and r.duration is None
    assert len(session.calls) == 1  # no sibling re-request for the same key

    # Failures are never memoized: a later invocation starts a fresh flight
    # and again gets its own classified outcome.
    retry = await backend.evaluate('hello', 'asking')
    assert retry.outcome == 'http_5xx'
    assert len(session.calls) == 2


# ---------------------------------------------------------------------------
# Status + parse outcome classification (shield taxonomy)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ('status', 'expected'),
    [(429, 'http_429'), (500, 'http_5xx'), (503, 'http_5xx'), (403, 'http_4xx'), (302, 'malformed_response')],
)
async def test_status_classification(monkeypatch, status, expected):
    session = _json_response(status=status, payload={})
    _patch_session(monkeypatch, session)
    backend = _make_backend()

    result = await backend.evaluate('hello')

    assert result.outcome == expected
    assert result.score is None


@pytest.mark.parametrize(
    ('json_error', 'payload', 'expected'),
    [
        (ValueError('bad json'), None, 'invalid_json'),
        (aiohttp.ContentTypeError(MagicMock(), MagicMock()), None, 'invalid_json'),
        (None, ['not', 'a', 'dict'], 'invalid_json'),
        (None, {}, 'malformed_response'),
        (None, {'asking_score': 0.7}, 'malformed_response'),
        (None, {'asking_score': 'high', 'giving_score': 0.4}, 'malformed_response'),
        (None, {'asking_score': True, 'giving_score': 0.4}, 'malformed_response'),
        (None, {'asking_score': 1.5, 'giving_score': 0.4}, 'malformed_response'),
        (None, {'asking_score': -0.1, 'giving_score': 0.4}, 'malformed_response'),
        (None, {'asking_score': 10**1000, 'giving_score': 0.4}, 'malformed_response'),
    ],
)
async def test_invalid_json_and_payloads_fail_open(monkeypatch, json_error, payload, expected):
    response = _FakeResponse(200, payload, json_error=json_error)
    session = _SessionStub(lambda url, kwargs: _return(response))
    _patch_session(monkeypatch, session)
    backend = _make_backend()

    result = await backend.evaluate('hello')

    assert result.outcome == expected


async def test_malformed_responses_count_toward_the_breaker(monkeypatch):
    state, clock = _clock_at()
    session = _json_response(payload={})  # missing fields → malformed_response
    _patch_session(monkeypatch, session)
    backend = _make_backend(clock=clock, failure_threshold=2)

    await backend.evaluate('a')
    await backend.evaluate('b')
    assert len(session.calls) == 2

    fast_failed = await backend.evaluate('c')
    assert fast_failed.outcome == 'skipped_breaker_open'
    assert len(session.calls) == 2  # no request spent on a sick endpoint


# ---------------------------------------------------------------------------
# Transport outcome classification
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ('exc', 'expected'),
    [
        (aiohttp.ClientConnectorError(object(), OSError('refused')), 'connection_error'),
        (aiohttp.ClientConnectorError(object(), asyncio.TimeoutError()), 'connect_timeout'),
        (asyncio.TimeoutError(), 'read_timeout'),
        (aiohttp.ClientConnectionError('mid-request break'), 'connection_error'),
        (aiohttp.ClientPayloadError('body broke'), 'connection_error'),
    ],
)
async def test_transport_failures_classified(monkeypatch, exc, expected):
    _patch_session(monkeypatch, _raising(exc))
    backend = _make_backend()

    result = await backend.evaluate('hello')

    assert result.outcome == expected


@pytest.mark.parametrize(
    ('exc', 'expected'),
    [
        (asyncio.TimeoutError(), 'read_timeout'),
        (aiohttp.ClientPayloadError('body broke'), 'connection_error'),
        (aiohttp.ClientConnectionError('connection reset mid-body'), 'connection_error'),
    ],
)
async def test_body_read_transport_errors_classified_as_transport(monkeypatch, exc, expected):
    """A transport fault raised while DRAINING the body is a transport
    outcome — not malformed_response, which only a fully received payload
    can earn."""
    response = _FakeResponse(200, PAYLOAD, json_error=exc)
    session = _SessionStub(lambda url, kwargs: _return(response))
    _patch_session(monkeypatch, session)
    backend = _make_backend()

    result = await backend.evaluate('hello')

    assert result.outcome == expected
    assert response.released


async def test_client_connection_error_with_timeout_cause_is_connect_timeout(monkeypatch):
    def raise_linked(url, kwargs):
        try:
            raise asyncio.TimeoutError() from None
        except asyncio.TimeoutError as inner:
            raise aiohttp.ClientConnectionError('loop broke') from inner

    _patch_session(monkeypatch, _SessionStub(raise_linked))
    backend = _make_backend()

    result = await backend.evaluate('hello')

    assert result.outcome == 'connect_timeout'


async def test_timeout_tuning_degrades_independently(monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger='udfs.classifiers.backends.http')
    for raw, expected in [
        (None, 10.0),
        (25, 25.0),
        (0, 10.0),
        (-1, 10.0),
        ('x', 10.0),
        (60, 10.0),
        (59.5, 10.0),  # aiohttp rounds the armed deadline UP to the next whole second…
        (59.99, 10.0),
        (float('inf'), 10.0),
    ]:
        backend = _make_backend(_make_spec(timeout=raw))
        assert backend.timeout == expected, raw
    assert 'invalid timeout' in caplog.text


async def test_accepted_timeouts_keep_the_rounded_deadline_below_the_class_budget():
    """Whatever timeout survives validation, the deadline aiohttp actually
    arms — ceil(request start + timeout), rounded UP to the next whole
    second — must land strictly before the ClassifierScore 60 s class
    budget, which backstops the execution. The accepted ceiling is
    therefore exactly 59.0 s: anything above it can round past 60 s."""
    for raw in (0.001, 10.0, 25, 58.7, 59, 59.0):
        backend = _make_backend(_make_spec(timeout=raw))
        assert backend.timeout == raw, raw
        assert math.ceil(backend.timeout) < 60, raw


# ---------------------------------------------------------------------------
# Circuit breaker integration through evaluate()
# ---------------------------------------------------------------------------


async def test_connection_failures_trip_breaker_then_recover_via_probe(monkeypatch):
    state, clock = _clock_at()
    failing = _raising(aiohttp.ClientConnectorError(object(), OSError('refused')))
    healthy = _json_response()
    _patch_session(monkeypatch, failing)

    # Real threshold (5): five connection errors trip the breaker.
    backend = _make_backend(clock=clock)
    for i in range(5):
        result = await backend.evaluate(f'text-{i}')
        assert result.outcome == 'connection_error'
    assert len(failing.calls) == 5

    # Open: fast-fail without spending a request.
    fast = await backend.evaluate('blocked')
    assert fast.outcome == 'skipped_breaker_open'
    assert len(failing.calls) == 5

    # Cooldown elapsed: exactly one probe — the success closes the breaker.
    state['t'] += 61.0
    monkeypatch.setattr(http_mod, 'get_shared_session', _session_getter(healthy))
    probe = await backend.evaluate('recovering')
    assert probe.outcome == 'score'
    assert probe.score == pytest.approx(0.73)
    assert len(healthy.calls) == 1

    # Closed: a new failure starts a fresh streak (does not instantly trip).
    monkeypatch.setattr(http_mod, 'get_shared_session', _session_getter(failing))
    again = await backend.evaluate('still-flaky')
    assert again.outcome == 'connection_error'
    assert len(failing.calls) == 6


def _session_getter(session):
    async def _get():
        return session

    return _get


async def test_http_4xx_never_trips_the_breaker(monkeypatch):
    state, clock = _clock_at()
    session = _json_response(status=403, payload={})
    _patch_session(monkeypatch, session)
    backend = _make_backend(clock=clock, failure_threshold=2)

    for i in range(4):
        result = await backend.evaluate(f'text-{i}')
        assert result.outcome == 'http_4xx'

    # Deterministic capability failures: every call still issued a request.
    assert len(session.calls) == 4


# ---------------------------------------------------------------------------
# Cancellation contracts
# ---------------------------------------------------------------------------


async def test_caller_cancellation_propagates_and_abandons_half_open_probe(monkeypatch):
    state, clock = _clock_at()
    _patch_session(monkeypatch, _raising(aiohttp.ClientConnectorError(object(), OSError('refused'))))
    backend = _make_backend(clock=clock, failure_threshold=2, cooldown_seconds=5.0)

    await backend.evaluate('a')
    await backend.evaluate('b')
    assert (await backend.evaluate('c')).outcome == 'skipped_breaker_open'

    # Cooldown elapsed: the next request is the single HALF_OPEN probe.
    state['t'] += 6.0
    gated = _GatedSession(_FakeResponse(200, PAYLOAD))
    _patch_session(monkeypatch, gated)
    task = asyncio.create_task(backend.evaluate('probe'))
    await asyncio.sleep(0.05)
    assert len(gated.calls) == 1  # the probe is in flight

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # The abandoned probe re-opened the breaker with a fresh cooldown: the
    # next call fast-fails WITHOUT advancing the clock and spends no request.
    blocked = await backend.evaluate('blocked-again')
    assert blocked.outcome == 'skipped_breaker_open'
    assert len(gated.calls) == 1

    # After the fresh cooldown a new probe succeeds and closes the breaker.
    state['t'] += 6.0
    gated.gate.set()  # the probe's POST now completes
    recovered = await backend.evaluate('recovered')
    assert recovered.outcome == 'score'
    assert len(gated.calls) == 2


async def test_sibling_cancellation_does_not_break_the_owner(monkeypatch):
    gated = _GatedSession(_FakeResponse(200, PAYLOAD))
    _patch_session(monkeypatch, gated)
    backend = _make_backend()

    owner = asyncio.create_task(backend.evaluate('hello', 'asking'))
    await asyncio.sleep(0.05)  # owner registered the flight
    sibling = asyncio.create_task(backend.evaluate('hello', 'giving'))
    await asyncio.sleep(0.05)  # sibling joined the owner's future

    sibling.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await sibling

    gated.gate.set()
    result = await owner

    assert result.outcome == 'score'
    assert result.score == pytest.approx(0.73)
    assert len(gated.calls) == 1


# ---------------------------------------------------------------------------
# Response release / bounded-connector regressions
#
# The module-seam fakes above assert THAT release runs on every path past
# the POST; the real-aiohttp tests below assert WHAT that release buys: a
# response body the backend never reads must free its connector slot
# immediately (aiohttp closes an unread body instead of pooling it), so a
# bounded connector cannot be starved by status errors or cancellation.
# ---------------------------------------------------------------------------


class _UnreadableBodyResponse:
    """2xx response whose payload never completes: ``json()`` parks on
    ``gate``, so cancellation lands mid-body — exactly where an abandoned
    response would otherwise pin its connector slot."""

    def __init__(self):
        self.status = 200
        self.released = False
        self.gate = asyncio.Event()

    def release(self):
        self.released = True

    async def json(self):
        await self.gate.wait()
        raise ValueError('body never completed')


@pytest.mark.parametrize(
    ('status', 'payload', 'json_error', 'expected'),
    [
        (429, None, None, 'http_429'),
        (500, None, None, 'http_5xx'),
        (403, None, None, 'http_4xx'),
        (302, None, None, 'malformed_response'),
        (200, None, ValueError('bad json'), 'invalid_json'),
        (200, ['not', 'a', 'dict'], None, 'invalid_json'),
        (200, {}, None, 'malformed_response'),
        (200, None, asyncio.TimeoutError(), 'read_timeout'),
        (200, None, aiohttp.ClientPayloadError('body broke'), 'connection_error'),
    ],
)
async def test_response_is_released_on_every_failure_path(monkeypatch, status, payload, json_error, expected):
    response = _FakeResponse(status, payload, json_error=json_error)
    session = _SessionStub(lambda url, kwargs: _return(response))
    _patch_session(monkeypatch, session)
    backend = _make_backend()

    result = await backend.evaluate('hello')

    assert result.outcome == expected
    assert response.released  # an abandoned response would pin a connector slot


async def test_response_is_released_after_a_fully_read_success(monkeypatch):
    response = _FakeResponse(200, PAYLOAD)
    session = _SessionStub(lambda url, kwargs: _return(response))
    _patch_session(monkeypatch, session)
    backend = _make_backend()

    result = await backend.evaluate('hello')

    assert result.outcome == 'score'
    assert response.released  # a no-op after a full read, but the slot is handed back


async def test_caller_cancellation_releases_the_in_flight_response(monkeypatch):
    response = _UnreadableBodyResponse()
    session = _SessionStub(lambda url, kwargs: _return(response))
    _patch_session(monkeypatch, session)
    backend = _make_backend()

    task = asyncio.create_task(backend.evaluate('hello'))
    await asyncio.sleep(0.05)  # the POST returned; json() is parked on the body
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert response.released  # release runs during the cancellation unwind


# Real aiohttp transport (no module-seam fakes): a local server keeps the
# error bodies open, and the backend runs on a real bounded connector.

_HOLD_OPEN_CHUNKS = 50  # ≤5 s worst-case hold so suite teardown never hangs


def _hold_open_handler(status, first_chunk):
    """Answer ``status``, write ``first_chunk``, then keep the body open.

    Exits early once the client disconnects — releasing an unread body closes
    the connection — so a failing backend never wedges suite teardown."""

    async def handler(request):
        response = web.StreamResponse(status=status)
        response.content_type = 'application/json'
        await response.prepare(request)
        await response.write(first_chunk)
        for _ in range(_HOLD_OPEN_CHUNKS):
            transport = request.transport
            if transport is None or transport.is_closing():
                break
            await asyncio.sleep(0.1)
        try:
            await response.write_eof()
        except ConnectionError:
            pass
        return response

    return handler


def _json_ok_handler(payload):
    async def handler(request):
        return web.json_response(payload)

    return handler


async def _start_streaming_server(routes):
    """Run a real local aiohttp server on an ephemeral port; returns
    ``(runner, base_url)``."""
    app = web.Application()
    for path, handler in routes.items():
        app.router.add_post(path, handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, '127.0.0.1', 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    return runner, f'http://127.0.0.1:{port}'


async def test_streaming_error_body_releases_the_bounded_connector(monkeypatch):
    """Regression: a 500 whose body keeps streaming must not pin a connector
    slot. Three concurrent evaluations over a limit-2 connector all classify
    http_5xx at once — the third is served by a slot the first two released —
    and no connection stays in the connector's acquired set. Without the
    release, each failed response held its slot and the third evaluation
    starved until its own client timeout."""
    runner, base_url = await _start_streaming_server(
        {'/score': _hold_open_handler(500, b'{"error": "slow failure stream"}')}
    )
    session = aiohttp.ClientSession(connector=aiohttp.TCPConnector(limit=2))
    _patch_session(monkeypatch, session)
    backend = _make_backend(_make_spec(url=f'{base_url}/score', timeout=2.0))

    try:
        results = await asyncio.wait_for(
            asyncio.gather(backend.evaluate('t1'), backend.evaluate('t2'), backend.evaluate('t3')),
            timeout=10.0,
        )
        assert [r.outcome for r in results] == ['http_5xx'] * 3
        assert len(session.connector._acquired) == 0  # every slot was handed back
    finally:
        await session.close()
        await runner.cleanup()


async def test_cancellation_mid_streaming_body_releases_the_bounded_connector(monkeypatch):
    """Regression: cancelling an evaluation while its payload is streaming
    must free the connector slot during the unwind. With a limit-1 connector,
    the very next request is served instantly over the freed slot — without
    the release it starved waiting for the abandoned connection."""
    runner, base_url = await _start_streaming_server(
        {
            '/truncated': _hold_open_handler(200, b'{"asking_score": 0.7, '),  # never completes
            '/probe': _json_ok_handler(PAYLOAD),
        }
    )
    session = aiohttp.ClientSession(connector=aiohttp.TCPConnector(limit=1))
    _patch_session(monkeypatch, session)
    backend = _make_backend(_make_spec(url=f'{base_url}/truncated'))

    try:
        task = asyncio.create_task(backend.evaluate('hello'))
        await asyncio.sleep(0.2)  # headers + first chunk are in; json() reads the open body
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert len(session.connector._acquired) == 0
        probe = await asyncio.wait_for(session.post(f'{base_url}/probe', json={}), timeout=5.0)
        assert probe.status == 200
        probe.release()
    finally:
        await session.close()
        await runner.cleanup()
