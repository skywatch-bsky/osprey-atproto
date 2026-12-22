"""Tests for the generic ``backend: systemone`` classifier backend.

Speaks the System One primitive (``POST {base_url}/v1/systemone``, one Noul
question per kind, ``answers.{kind}.noul`` = P(yes)) with the transport
mocked at the module seam (``get_shared_session`` — no live network).
Covered here:

- the exact request contract: server-root URL join (no double slash), the
  ``{model, state, questions}`` body with one ``noul`` question per kind,
  ``state_field`` wrapping vs raw-string state, Bearer header only when
  ``api_key_env`` resolves, per-request client timeout, redirects refused;
- the ``evaluate(text, kind=None) -> LocalScoreResult`` interface (primary
  default, invalid-kind guard, unconfigured-``base_url`` inertness with
  zero I/O);
- the memo/single-flight contract: one request answers ALL kinds (the
  pii-shaped sibling contract), failures are never memoized;
- outcome classification: statuses, transport failures (raised by the POST
  or while draining the body), invalid JSON, and the all-or-nothing
  ``answers`` validation;
- circuit breaker: breaker-worthy failures trip and fast-fail, cooldown
  expiry grants a probe whose success closes the breaker;
- cancellation: caller cancellation propagates and abandons a granted
  HALF_OPEN probe;
- connection hygiene: the response is released on every path past the POST —
  status errors, parse/validation failures, and cancellation mid-body — so a
  streaming error body cannot starve a bounded connector (unit-asserted on
  the fakes, regression-tested against a real local aiohttp server with a
  bounded connector and never-ending bodies);
- tuning degradation (``timeout`` — the accepted ceiling keeps aiohttp's
  rounded deadline strictly below the 60 s class budget; credential
  resolution failures degrade to no credential at construction) and the
  ≤26-kinds parse-tier limit.
"""

import asyncio
import logging
import math
from unittest.mock import patch

import aiohttp
import pytest
import udfs.classifiers.backends.systemone as systemone_mod
from aiohttp import web
from udfs.classifiers.config import (
    SYSTEMONE_MAX_KINDS,
    ConfigError,
    SystemOneClassifierSpec,
    parse_classifiers_yaml,
)

BASE_URL = 'https://systemone.example'
API_KEY_ENV = 'OSPREY_TYPESAFE_API_KEY'
API_KEY = 'test-bearer-token'
KINDS = {'intolerance': 'Does this post promote hate?', 'spam': 'Is this spam?'}
ANSWERS = {'intolerance': {'type': 'noul', 'noul': 0.91}, 'spam': {'type': 'noul', 'noul': 0.12}}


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


async def _return(value):
    return value


def _json_response(payload=None, status=200):
    body = payload if payload is not None else {'answers': ANSWERS}
    return _SessionStub(lambda url, kwargs: _return(_FakeResponse(status, body)))


async def async_raise(exc):
    raise exc


def _raising(exc):
    return _SessionStub(lambda url, kwargs: async_raise(exc))


def _session_getter(session):
    async def _get():
        return session

    return _get


# ---------------------------------------------------------------------------
# Construction helpers
# ---------------------------------------------------------------------------


def _make_spec(**overrides) -> SystemOneClassifierSpec:
    attrs = {
        'classifier_id': 'example-jev',
        'base_url': BASE_URL,
        'model': 'jev-latest',
        'kinds': dict(KINDS),
        'primary': 'intolerance',
        'api_key_env': API_KEY_ENV,
        'state_field': None,
        'timeout': None,
    }
    attrs.update(overrides)
    return SystemOneClassifierSpec(**attrs)


def _make_backend(spec=None, *, api_key=API_KEY, **backend_kwargs) -> systemone_mod.SystemOneBackend:
    spec = spec if spec is not None else _make_spec()
    with patch('udfs.classifiers.backends.systemone.CONFIG.instance') as mock_config:
        mock_config.return_value.get_optional_str = lambda key: api_key if key == API_KEY_ENV else None
        return systemone_mod.SystemOneBackend(spec, **backend_kwargs)


def _patch_session(monkeypatch, session):
    monkeypatch.setattr(systemone_mod, 'get_shared_session', _session_getter(session))


def _clock_at(start=1000.0):
    state = {'t': start}
    return state, lambda: state['t']


# ---------------------------------------------------------------------------
# The exact request
# ---------------------------------------------------------------------------


async def test_request_shape_and_scores(monkeypatch):
    session = _json_response()
    _patch_session(monkeypatch, session)
    backend = _make_backend()

    primary = await backend.evaluate('hello')

    assert primary.outcome == 'score'
    assert primary.score == pytest.approx(0.91)  # primary kind = intolerance
    assert primary.duration is not None and primary.duration >= 0

    url, kwargs = session.calls[0]
    assert url == f'{BASE_URL}/v1/systemone'
    assert kwargs['json'] == {
        'model': 'jev-latest',
        'state': 'hello',
        'questions': {
            'intolerance': {'type': 'noul', 'instructions': 'Does this post promote hate?'},
            'spam': {'type': 'noul', 'instructions': 'Is this spam?'},
        },
    }
    headers = kwargs['headers']
    assert headers['Content-Type'] == 'application/json'
    assert headers['Authorization'] == f'Bearer {API_KEY}'
    assert kwargs['timeout'].total == 10.0
    assert kwargs['allow_redirects'] is False


async def test_server_root_join_handles_trailing_slash(monkeypatch):
    session = _json_response()
    _patch_session(monkeypatch, session)
    backend = _make_backend(_make_spec(base_url='http://host:80/'))

    await backend.evaluate('hello')

    assert session.calls[0][0] == 'http://host:80/v1/systemone'


async def test_state_field_wraps_the_text(monkeypatch):
    session = _json_response()
    _patch_session(monkeypatch, session)
    backend = _make_backend(_make_spec(state_field='content'))

    await backend.evaluate('hello')

    assert session.calls[0][1]['json']['state'] == {'content': 'hello'}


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
    caplog.set_level(logging.WARNING, logger='udfs.classifiers.backends.systemone')
    with patch('udfs.classifiers.backends.systemone.CONFIG.instance') as mock_config:
        mock_config.side_effect = RuntimeError('config provider unavailable')
        backend = systemone_mod.SystemOneBackend(_make_spec())

    assert backend.api_key is None
    assert backend._log_name == 'ClassifierScore[example-jev]'
    assert 'failed to read config' in caplog.text
    assert 'ClassifierScore[example-jev]' in caplog.text


def test_constructor_survives_credential_lookup_failure(caplog):
    """A raised credential lookup (not merely an unset env var) must also
    fail open: no crash out of the constructor, no credential, warning
    logged under the instance's log name."""
    caplog.set_level(logging.WARNING, logger='udfs.classifiers.backends.systemone')

    def raise_lookup(key):
        raise KeyError('config storage closed')

    with patch('udfs.classifiers.backends.systemone.CONFIG.instance') as mock_config:
        mock_config.return_value.get_optional_str = raise_lookup
        backend = systemone_mod.SystemOneBackend(_make_spec())

    assert backend.api_key is None
    assert 'failed to read config' in caplog.text
    assert 'ClassifierScore[example-jev]' in caplog.text


# ---------------------------------------------------------------------------
# evaluate() guards
# ---------------------------------------------------------------------------


async def test_unconfigured_base_url_is_inert_without_any_io(monkeypatch):
    async def fail_get_session():
        pytest.fail('must not acquire a session when unconfigured')

    monkeypatch.setattr(systemone_mod, 'get_shared_session', fail_get_session)
    backend = _make_backend(_make_spec(base_url=''))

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


async def test_explicit_kind_selects_its_noul_answer(monkeypatch):
    session = _json_response()
    _patch_session(monkeypatch, session)
    backend = _make_backend()

    result = await backend.evaluate('hello', 'spam')

    assert result.outcome == 'score'
    assert result.score == pytest.approx(0.12)
    assert len(session.calls) == 1


async def test_parse_tier_spec_feeds_the_backend(monkeypatch):
    document = {
        'classifiers': {
            'example-jev': {
                'backend': 'systemone',
                'base_url': BASE_URL,
                'model': 'jev-latest',
                'api_key_env': API_KEY_ENV,
                'state_field': 'content',
                'kinds': {'intolerance': {'instructions': 'Does this promote hate?'}},
            }
        }
    }
    parsed = parse_classifiers_yaml(document)
    spec = parsed['example-jev']
    assert isinstance(spec, SystemOneClassifierSpec)
    assert spec.kinds['intolerance'] == 'Does this promote hate?'

    session = _json_response(payload={'answers': {'intolerance': {'type': 'noul', 'noul': 0.3}}})
    _patch_session(monkeypatch, session)
    backend = _make_backend(spec)

    result = await backend.evaluate('hello')

    assert result.outcome == 'score'
    assert result.score == pytest.approx(0.3)
    assert session.calls[0][1]['json']['state'] == {'content': 'hello'}


# ---------------------------------------------------------------------------
# Memo + single-flight: one request answers all kinds
# ---------------------------------------------------------------------------


async def test_sibling_kinds_share_one_request(monkeypatch):
    session = _json_response()
    _patch_session(monkeypatch, session)
    backend = _make_backend()

    results = await asyncio.gather(
        backend.evaluate('hello', 'intolerance'),
        backend.evaluate('hello', 'spam'),
    )

    assert [r.score for r in results] == pytest.approx([0.91, 0.12])
    assert len(session.calls) == 1

    # Sequential follow-ups hit the memo, not the network.
    again = await backend.evaluate('hello', 'intolerance')
    assert again.score == pytest.approx(0.91)
    assert len(session.calls) == 1


async def test_failures_are_never_memoized(monkeypatch):
    session = _json_response(status=500, payload={})
    _patch_session(monkeypatch, session)
    backend = _make_backend()

    first = await backend.evaluate('hello')
    second = await backend.evaluate('hello', 'spam')

    assert first.outcome == 'http_5xx'
    assert second.outcome == 'http_5xx'
    assert len(session.calls) == 2


# ---------------------------------------------------------------------------
# Per-invocation outcome + duration attribution under concurrency
# ---------------------------------------------------------------------------


class _RoutedSession:
    """Routes each post by the request body's ``state`` text to a per-text
    async handler after an optional delay — lets concurrent DIFFERENT-key
    flights genuinely overlap (each text is its own memo/flight key)."""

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
        return await self._handlers[kwargs['json']['state']](url, kwargs)


async def test_concurrent_different_keys_attribute_their_own_failures(monkeypatch):
    """Three texts (three flight keys) fail with DIFFERENT classifications at
    the same time. Each invocation must report its own flight's label — a
    global last-failure ledger would cross-contaminate under exactly this
    interleaving."""

    async def five_hundred(url, kwargs):
        return _FakeResponse(500, {})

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
        backend.evaluate('one', 'intolerance'),
        backend.evaluate('two', 'intolerance'),
        backend.evaluate('three', 'intolerance'),
    )

    assert [r.outcome for r in results] == ['http_5xx', 'http_429', 'http_4xx']
    assert all(r.score is None for r in results)
    assert all(r.duration is None for r in results)
    assert len(session.calls) == 3


async def test_concurrent_different_keys_succeed_independently_with_own_durations(monkeypatch):
    """Concurrent DIFFERENT-key successes: each invocation owns its key's
    flight, so each reports its own score AND its own request duration."""

    async def resp_one(url, kwargs):
        return _FakeResponse(
            200, {'answers': {'intolerance': {'type': 'noul', 'noul': 0.1}, 'spam': {'type': 'noul', 'noul': 0.2}}}
        )

    async def resp_two(url, kwargs):
        return _FakeResponse(
            200, {'answers': {'intolerance': {'type': 'noul', 'noul': 0.8}, 'spam': {'type': 'noul', 'noul': 0.9}}}
        )

    session = _RoutedSession({'one': resp_one, 'two': resp_two}, delay=0.02)
    _patch_session(monkeypatch, session)
    backend = _make_backend()

    one, two = await asyncio.gather(
        backend.evaluate('one', 'intolerance'),
        backend.evaluate('two', 'intolerance'),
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
    memo_hit = await backend.evaluate('hello', 'spam')

    assert fresh.outcome == 'score' and fresh.duration is not None
    assert memo_hit.outcome == 'score' and memo_hit.score is not None
    assert memo_hit.duration is None  # a memo hit is not a real request
    assert len(session.calls) == 1


async def test_concurrent_same_text_only_the_flight_owner_carries_duration(monkeypatch):
    """One request answers all concurrent same-text invocations: exactly ONE
    of them (the flight owner) carries the real duration; the joining
    siblings carry none."""
    session = _RoutedSession({'hello': _json_response()._handler}, delay=0.05)
    _patch_session(monkeypatch, session)
    backend = _make_backend()

    results = await asyncio.gather(
        backend.evaluate('hello', 'intolerance'),
        backend.evaluate('hello', 'spam'),
        backend.evaluate('hello', 'intolerance'),
    )

    assert all(r.outcome == 'score' for r in results)
    assert len(session.calls) == 1  # single-flight collapse
    assert sum(1 for r in results if r.duration is not None) == 1


async def test_sibling_of_failed_flight_reports_score_unavailable(monkeypatch):
    """Siblings that JOIN a failed flight must not republish the owner's
    classified inference outcome (one real inference, one classified count):
    they report the evaluation-only score_unavailable instead, and the owner
    still reports the exact classification of its own request."""
    session = _RoutedSession(
        {'hello': _json_response(status=500, payload={})._handler},
        delay=0.05,
    )
    _patch_session(monkeypatch, session)
    backend = _make_backend()

    owner, *siblings = await asyncio.gather(
        backend.evaluate('hello', 'intolerance'),
        backend.evaluate('hello', 'spam'),
        backend.evaluate('hello', 'spam'),
    )

    assert owner.outcome == 'http_5xx'
    for r in siblings:
        assert r.outcome == 'score_unavailable'
        assert r.score is None and r.duration is None
    assert len(session.calls) == 1  # no sibling re-request for the same key

    # Failures are never memoized: a later invocation starts a fresh flight
    # and again gets its own classified outcome.
    retry = await backend.evaluate('hello', 'intolerance')
    assert retry.outcome == 'http_5xx'
    assert len(session.calls) == 2


# ---------------------------------------------------------------------------
# Outcome classification
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ('status', 'expected'),
    [(429, 'http_429'), (500, 'http_5xx'), (403, 'http_4xx'), (302, 'malformed_response')],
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
        (None, ['not', 'a', 'dict'], 'invalid_json'),
        (None, {'usage': {}}, 'malformed_response'),
        (None, {'answers': 'nope'}, 'malformed_response'),
        (None, {'answers': {'intolerance': {'noul': 0.9}}}, 'malformed_response'),
        (None, {'answers': {'intolerance': 'yes', 'spam': {'noul': 0.1}}}, 'malformed_response'),
        (None, {'answers': {'intolerance': {'noul': True}, 'spam': {'noul': 0.1}}}, 'malformed_response'),
        (None, {'answers': {'intolerance': {'noul': 1.5}, 'spam': {'noul': 0.1}}}, 'malformed_response'),
        (None, {'answers': {'intolerance': {'noul': -0.1}, 'spam': {'noul': 0.1}}}, 'malformed_response'),
        (None, {'answers': {'intolerance': {'noul': 10**1000}, 'spam': {'noul': 0.1}}}, 'malformed_response'),
    ],
)
async def test_invalid_json_and_partial_answers_fail_open(monkeypatch, json_error, payload, expected):
    response = _FakeResponse(200, payload, json_error=json_error)
    _patch_session(monkeypatch, _SessionStub(lambda url, kwargs: _return(response)))
    backend = _make_backend()

    result = await backend.evaluate('hello')

    assert result.outcome == expected


@pytest.mark.parametrize(
    ('exc', 'expected'),
    [
        (aiohttp.ClientConnectorError(object(), OSError('refused')), 'connection_error'),
        (aiohttp.ClientConnectorError(object(), asyncio.TimeoutError()), 'connect_timeout'),
        (asyncio.TimeoutError(), 'read_timeout'),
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
    response = _FakeResponse(200, {'answers': ANSWERS}, json_error=exc)
    _patch_session(monkeypatch, _SessionStub(lambda url, kwargs: _return(response)))
    backend = _make_backend()

    result = await backend.evaluate('hello')

    assert result.outcome == expected
    assert response.released


async def test_timeout_tuning_degrades_independently(caplog):
    caplog.set_level(logging.WARNING, logger='udfs.classifiers.backends.systemone')
    for raw, expected in [
        (None, 10.0),
        (25, 25.0),
        (0, 10.0),
        ('x', 10.0),
        (60, 10.0),
        (59.5, 10.0),  # aiohttp rounds the armed deadline UP to the next whole second…
        (59.99, 10.0),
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


async def test_server_failures_trip_breaker_then_recover_via_probe(monkeypatch):
    state, clock = _clock_at()
    failing = _json_response(status=503, payload={})
    healthy = _json_response()
    _patch_session(monkeypatch, failing)

    backend = _make_backend(clock=clock)
    for i in range(5):
        result = await backend.evaluate(f'text-{i}')
        assert result.outcome == 'http_5xx'
    assert len(failing.calls) == 5

    fast = await backend.evaluate('blocked')
    assert fast.outcome == 'skipped_breaker_open'
    assert len(failing.calls) == 5  # fast-fail spent no request

    state['t'] += 61.0
    monkeypatch.setattr(systemone_mod, 'get_shared_session', _session_getter(healthy))
    probe = await backend.evaluate('recovering')
    assert probe.outcome == 'score'
    assert probe.score == pytest.approx(0.91)
    assert len(healthy.calls) == 1

    # Closed again: a fresh failure starts a new streak instead of tripping.
    monkeypatch.setattr(systemone_mod, 'get_shared_session', _session_getter(failing))
    again = await backend.evaluate('still-flaky')
    assert again.outcome == 'http_5xx'
    assert len(failing.calls) == 6


async def test_caller_cancellation_abandons_half_open_probe(monkeypatch):
    state, clock = _clock_at()
    _patch_session(monkeypatch, _raising(asyncio.TimeoutError()))
    backend = _make_backend(clock=clock, failure_threshold=2, cooldown_seconds=5.0)

    await backend.evaluate('a')
    await backend.evaluate('b')

    # Cooldown elapsed: the next request is the single HALF_OPEN probe.
    state['t'] += 6.0

    class _HangingSession:
        def __init__(self):
            self.calls = []

        def post(self, url, **kwargs):
            self.calls.append((url, kwargs))
            return self._hold()

        async def _hold(self):
            await asyncio.Event().wait()  # never set

    hanging = _HangingSession()
    _patch_session(monkeypatch, hanging)
    task = asyncio.create_task(backend.evaluate('probe'))
    await asyncio.sleep(0.05)
    assert len(hanging.calls) == 1

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # The abandoned probe re-opened the breaker: fast-fail without a request.
    blocked = await backend.evaluate('blocked-again')
    assert blocked.outcome == 'skipped_breaker_open'
    assert len(hanging.calls) == 1


# ---------------------------------------------------------------------------
# Parse-tier kind limit (≤26 Noul questions per request)
# ---------------------------------------------------------------------------


def test_parse_tier_rejects_more_than_26_kinds():
    kinds = {f'kind{i}': {'instructions': f'Why {i}?'} for i in range(SYSTEMONE_MAX_KINDS + 1)}
    document = {
        'classifiers': {
            'too-many': {
                'backend': 'systemone',
                'base_url': BASE_URL,
                'model': 'jev-latest',
                'kinds': kinds,
            }
        }
    }
    parsed = parse_classifiers_yaml(document)
    assert isinstance(parsed['too-many'], ConfigError)
    assert '26' in parsed['too-many'].reason


def test_parse_tier_accepts_exactly_26_kinds():
    kinds = {f'kind{i}': {'instructions': f'Why {i}?'} for i in range(SYSTEMONE_MAX_KINDS)}
    document = {
        'classifiers': {
            'max-kinds': {
                'backend': 'systemone',
                'base_url': BASE_URL,
                'model': 'jev-latest',
                'kinds': kinds,
            }
        }
    }
    parsed = parse_classifiers_yaml(document)
    spec = parsed['max-kinds']
    assert isinstance(spec, SystemOneClassifierSpec)
    assert len(spec.kinds) == SYSTEMONE_MAX_KINDS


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
    response = _FakeResponse(200, {'answers': ANSWERS})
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
# error bodies open, and the backend runs on a real bounded connector. The
# backend always posts to the joined ``/v1/systemone`` path.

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
        {'/v1/systemone': _hold_open_handler(500, b'{"error": "slow failure stream"}')}
    )
    session = aiohttp.ClientSession(connector=aiohttp.TCPConnector(limit=2))
    _patch_session(monkeypatch, session)
    backend = _make_backend(_make_spec(base_url=base_url, timeout=2.0))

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
            '/v1/systemone': _hold_open_handler(200, b'{"answers": {"intolerance": '),  # never completes
            '/probe': _json_ok_handler({'answers': ANSWERS}),
        }
    )
    session = aiohttp.ClientSession(connector=aiohttp.TCPConnector(limit=1))
    _patch_session(monkeypatch, session)
    backend = _make_backend(_make_spec(base_url=base_url))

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
