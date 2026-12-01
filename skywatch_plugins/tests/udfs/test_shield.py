"""Unit tests for the ShieldEvaluate UDF: fail-open integrity, exact and topk
modes, HTTP layer, circuit breaker, and observability (AC.2, AC.4–AC.11).
"""

import asyncio
import inspect
import logging
import math
import types
from typing import get_args, get_origin, get_type_hints
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
import udfs.shield as shield_mod
from prometheus_client import REGISTRY


def _session_getter(session):
    """An awaitable stand-in for shield._get_session returning `session`."""

    async def _get():
        return session

    return _get


from udfs.shield import (  # noqa: E402  (helper must precede: tests patch via it)
    _BREAKER_COOLDOWN_SECONDS,
    _BREAKER_FAILURE_THRESHOLD,
    _TOKEN_ID_MAX_STALE_SECONDS,
    _TOKEN_ID_TTL_SECONDS,
    FailureKind,
    ShieldEvaluate,
    ShieldEvaluateArguments,
    _CircuitBreaker,
    _derive_tokenize_url,
)

# ---------------------------------------------------------------------------
# Shared fixtures / helpers
# ---------------------------------------------------------------------------

ENDPOINT = 'http://shield:8000/v1/chat/completions'
TOKENIZE_URL = 'http://shield:8000/tokenize'
YES_ID = 13059
NO_ID = 2649

YES_KEY = f'token_id:{YES_ID}'
NO_KEY = f'token_id:{NO_ID}'


def _mock_args(instruct='Test instruct', query='Test query?', document='Test document', when_all=None):
    """Create a MagicMock that looks like ShieldEvaluateArguments with resolved values."""
    args = MagicMock(spec=ShieldEvaluateArguments)
    args.instruct = instruct
    args.query = query
    args.document = document
    args.when_all = when_all if when_all is not None else [True]
    return args


def _lp_entry(token: str, logprob) -> dict:
    return {'token': token, 'logprob': logprob, 'bytes': None}


def _resp(status=200, json_data=None, json_exc=None):
    r = MagicMock()
    r.status = status
    if json_exc is not None:
        r.json = AsyncMock(side_effect=json_exc)
    else:
        r.json = AsyncMock(return_value=json_data)
    return r


def _completion(top_entries, sampled='token_id:2649', sampled_lp=-0.5):
    return {
        'choices': [
            {
                'logprobs': {
                    'content': [
                        {
                            'token': sampled,
                            'logprob': sampled_lp,
                            'top_logprobs': top_entries,
                        }
                    ],
                },
            }
        ],
    }


def _exact_success_resp(yes_lp=-0.1, no_lp=-5.0, sampled='token_id:2649'):
    return _resp(
        200,
        _completion(
            [_lp_entry(NO_KEY, no_lp), _lp_entry(YES_KEY, yes_lp)],
            sampled=sampled,
        ),
    )


def _tokenize_handler(yes_ids=None, no_ids=None):
    """Route /tokenize by prompt; defaults give the canonical single tokens."""
    yes_ids = [YES_ID] if yes_ids is None else yes_ids
    no_ids = [NO_ID] if no_ids is None else no_ids

    def handler(url, json=None, **kwargs):
        prompt = (json or {}).get('prompt')
        if prompt == 'yes':
            return _resp(200, {'tokens': list(yes_ids)})
        if prompt == 'no':
            return _resp(200, {'tokens': list(no_ids)})
        raise AssertionError(f'unexpected tokenize prompt {prompt!r}')

    return handler


def _routed_session(routes):
    """A mock session whose .post dispatches on exact URL.

    ``routes`` is a list of ``(url, handler)`` where handler is a response, an
    Exception instance to raise, or a callable(url, **kwargs) -> response.
    """
    session = MagicMock()
    calls = []

    async def post(url, **kwargs):
        calls.append((url, kwargs))
        for target, handler in routes:
            if url == target:
                # Raise both Exception and BaseException instances (cancellations
                # are BaseException-only).
                if isinstance(handler, BaseException):
                    raise handler
                # Only real functions are handlers — MagicMock responses are
                # callable too and must be returned as-is.
                if isinstance(handler, types.FunctionType):
                    result = handler(url, **kwargs)
                    if inspect.iscoroutine(result):
                        result = await result
                    return result
                return handler
        raise AssertionError(f'unexpected POST to {url!r}')

    post.call_log = calls
    session.post = post
    return session


def _exact_session(completion_handler):
    """Standard exact-mode session: canonical tokenize + a completion handler."""
    return _routed_session(
        [
            (TOKENIZE_URL, _tokenize_handler()),
            (ENDPOINT, completion_handler),
        ]
    )


def _inference_calls(session):
    """POST calls made to the chat-completions endpoint."""
    return [kwargs for url, kwargs in session.post.call_log if url == ENDPOINT]


def _tokenize_calls(session):
    return [kwargs for url, kwargs in session.post.call_log if url == TOKENIZE_URL]


def _make_udf(
    endpoint=ENDPOINT,
    scoring='exact',
    model='mistralai/Shieldstral-1.0-3B',
    api_key=None,
    read_timeout=10,
    connect_timeout=2.0,
):
    """Create a ShieldEvaluate instance with a mocked ValidationContext and CONFIG."""
    with patch('udfs.shield.CONFIG.instance') as mock_config:
        cfg = mock_config.return_value

        def get_optional_str(key):
            if key == 'OSPREY_SHIELD_ENDPOINT':
                return endpoint
            if key == 'OSPREY_SHIELD_API_KEY':
                return api_key
            return None

        def get_str(key, default=None):
            if key == 'OSPREY_SHIELD_MODEL':
                return model
            if key == 'OSPREY_SHIELD_SCORING':
                return scoring
            return default

        def get_int(key, default=None):
            if key == 'OSPREY_SHIELD_TIMEOUT':
                return read_timeout
            return default

        def get_float(key, default=None):
            if key == 'OSPREY_SHIELD_CONNECT_TIMEOUT':
                return connect_timeout
            return default

        cfg.get_optional_str.side_effect = get_optional_str
        cfg.get_str.side_effect = get_str
        cfg.get_int.side_effect = get_int
        cfg.get_float.side_effect = get_float

        udf = ShieldEvaluate(MagicMock(), _mock_args())
    return udf


def _count(sample: str, labels=None) -> float:
    value = REGISTRY.get_sample_value(sample, labels)
    return 0.0 if value is None else value


@pytest.fixture(autouse=True)
def _isolate_module_state(monkeypatch):
    """Swap ALL process-global state the UDF owns for fresh instances.

    The label-token resolution cache, the cached shared session, the breaker
    singleton, the in-flight counters, and the one-time capability-warning
    flag are all module-level; without swapping them, an earlier test's
    resolution or breaker state would leak into later tests.
    """
    monkeypatch.setattr(shield_mod, '_LABEL_TOKENS', shield_mod._LabelTokens())
    monkeypatch.setattr(
        shield_mod,
        '_BREAKER',
        shield_mod._CircuitBreaker(
            failure_threshold=_BREAKER_FAILURE_THRESHOLD,
            cooldown_seconds=_BREAKER_COOLDOWN_SECONDS,
        ),
    )
    monkeypatch.setattr(shield_mod, '_IN_FLIGHT', 0)
    monkeypatch.setattr(shield_mod, '_IN_FLIGHT_HIGH_WATER', 0)
    monkeypatch.setattr(shield_mod, '_CAPABILITY_WARNED', False)
    yield


class FakeClock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class CountingClock:
    """Clock that faults on chosen 1-based call indexes (test-injectable
    clock faults)."""

    def __init__(self, now=1000.0):
        self.now = now
        self.calls = 0
        self.fault_calls: set = set()

    def __call__(self):
        self.calls += 1
        if self.calls in self.fault_calls:
            raise RuntimeError('clock fault')
        return self.now

    def advance(self, seconds):
        self.now += seconds


# ---------------------------------------------------------------------------
# AC.10 — Registration & typing
# ---------------------------------------------------------------------------


class TestRegistration:
    async def test_udf_registered(self):
        # I/O UDFs are async-native as of #45 and register under the async group.
        import register_async_plugins

        udfs = register_async_plugins.register_udfs()
        assert ShieldEvaluate in udfs


class TestArgumentsFields:
    async def test_arguments_fields(self):
        """ShieldEvaluateArguments declares instruct, query, document, when_all with correct types."""
        hints = get_type_hints(ShieldEvaluateArguments)
        assert hints.get('instruct') is str
        assert hints.get('query') is str
        assert hints.get('document') is str
        when_all_hint = hints.get('when_all')
        assert get_origin(when_all_hint) is list
        assert get_args(when_all_hint) == (bool,)

    async def test_result_type_optional_float(self):
        """ShieldEvaluate remains UDFBase[..., Optional[float]]."""
        import typing

        base = ShieldEvaluate.__orig_bases__[0]
        result_type = typing.get_args(base)[1]
        assert result_type == typing.Optional[float]

    async def test_execute_async_flag(self):
        assert ShieldEvaluate.execute_async is True


# ---------------------------------------------------------------------------
# AC.9 — Guard behavior (fail-open, no HTTP)
# ---------------------------------------------------------------------------


class TestGuardBehavior:
    async def test_no_endpoint_returns_none(self):
        udf = _make_udf(endpoint=None)
        result = await udf.async_execute(MagicMock(), _mock_args())
        assert result is None

    async def test_empty_document_returns_none(self):
        udf = _make_udf()
        result = await udf.async_execute(MagicMock(), _mock_args(document=''))
        assert result is None

    async def test_when_all_false_returns_none(self):
        udf = _make_udf()
        result = await udf.async_execute(MagicMock(), _mock_args(when_all=[True, False]))
        assert result is None

    @pytest.mark.parametrize(
        'outcome',
        [
            'skipped_unconfigured',
            'skipped_empty_document',
            'skipped_when_all_false',
        ],
    )
    async def test_skip_counters_incremented(self, outcome):
        before = _count('osprey_shield_evaluations_total', {'outcome': outcome})
        udf = _make_udf(endpoint=None if outcome == 'skipped_unconfigured' else ENDPOINT)
        args = _mock_args(
            document='' if outcome == 'skipped_empty_document' else 'doc',
            when_all=[False] if outcome == 'skipped_when_all_false' else [True],
        )
        assert await udf.async_execute(MagicMock(), args) is None
        after = _count('osprey_shield_evaluations_total', {'outcome': outcome})
        assert after == before + 1


# ---------------------------------------------------------------------------
# AC.4 — Exact-mode request contract
# ---------------------------------------------------------------------------


class TestExactRequestContract:
    async def test_payload_fields(self):
        udf = _make_udf()
        session = _exact_session(_exact_success_resp())
        with patch('udfs.shield._get_session', new=_session_getter(session)):
            result = await udf.async_execute(MagicMock(), _mock_args())

        assert result is not None
        payload = _inference_calls(session)[0]['json']
        assert payload['model'] == 'mistralai/Shieldstral-1.0-3B'
        assert payload['max_tokens'] == 1
        assert payload['temperature'] == 0.0
        assert payload['logprobs'] is True
        assert payload['logprob_token_ids'] == [YES_ID, NO_ID]
        assert payload['return_tokens_as_token_ids'] is True
        # vLLM only surfaces logprob_token_ids entries when top_logprobs is set
        assert payload['top_logprobs'] == 2
        assert len(payload['messages']) == 2
        assert payload['messages'][0]['role'] == 'system'
        assert payload['messages'][1]['role'] == 'user'

    async def test_score_is_exact_binary_normalization(self):
        """score == sigmoid(lp_yes - lp_no), not a variant-aggregated top-k score."""
        udf = _make_udf()
        session = _exact_session(_exact_success_resp(yes_lp=-0.05, no_lp=-3.65))
        with patch('udfs.shield._get_session', new=_session_getter(session)):
            result = await udf.async_execute(MagicMock(), _mock_args())
        assert result == pytest.approx(0.973403006423134, rel=1e-12)

    async def test_no_variant_matching_in_exact_mode(self):
        """Punctuation variants ('yes.', 'no.') are NOT matched in exact mode."""
        udf = _make_udf()
        resp = _resp(
            200,
            _completion(
                [_lp_entry('yes.', -0.1), _lp_entry('no.', -5.0)],
                sampled='yes.',
            ),
        )
        session = _exact_session(resp)
        with patch('udfs.shield._get_session', new=_session_getter(session)):
            result = await udf.async_execute(MagicMock(), _mock_args())
        assert result is None

    async def test_decoded_text_label_form_accepted(self):
        """When the server ignores return_tokens_as_token_ids, decoded 'yes'/'no' still match."""
        udf = _make_udf()
        resp = _resp(
            200,
            _completion(
                [_lp_entry('no', -5.0), _lp_entry('yes', -0.1)],
                sampled='no',
            ),
        )
        session = _exact_session(resp)
        with patch('udfs.shield._get_session', new=_session_getter(session)):
            result = await udf.async_execute(MagicMock(), _mock_args())
        assert result == pytest.approx(1.0 / (1.0 + math.exp(-4.9)), rel=1e-12)

    async def test_api_key_included_in_headers(self):
        udf = _make_udf(api_key='sk-test-key')
        session = _exact_session(_exact_success_resp())
        with patch('udfs.shield._get_session', new=_session_getter(session)):
            result = await udf.async_execute(MagicMock(), _mock_args())
        headers = _inference_calls(session)[0]['headers']
        assert headers['Authorization'] == 'Bearer sk-test-key'
        assert headers['Content-Type'] == 'application/json'
        assert result is not None

    async def test_api_key_omitted_when_unset(self):
        udf = _make_udf(api_key=None)
        session = _exact_session(_exact_success_resp())
        with patch('udfs.shield._get_session', new=_session_getter(session)):
            await udf.async_execute(MagicMock(), _mock_args())
        headers = _inference_calls(session)[0]['headers']
        assert 'Authorization' not in headers


class TestLabelTokenResolution:
    async def test_tokenize_url_derivation(self):
        assert _derive_tokenize_url('http://shield:8000/v1/chat/completions') == 'http://shield:8000/tokenize'
        assert _derive_tokenize_url('http://localhost/v1/chat/completions') == 'http://localhost/tokenize'
        assert _derive_tokenize_url('http://shield:8000/chat/completions') == 'http://shield:8000/tokenize'
        assert _derive_tokenize_url('https://api.example.com/v1/chat/completions') == 'https://api.example.com/tokenize'

    @pytest.mark.parametrize(
        'endpoint,expected',
        [
            # Trailing slash must not corrupt the derived path (raw suffix
            # stripping produced '.../v1/chat/completions//tokenize').
            ('http://shield:8000/v1/chat/completions/', 'http://shield:8000/tokenize'),
            # Query strings are dropped deliberately.
            ('http://shield:8000/v1/chat/completions?tenant=x', 'http://shield:8000/tokenize'),
            # Extra path prefixes survive.
            ('http://shield:8000/prefix/v1/chat/completions', 'http://shield:8000/prefix/tokenize'),
            ('http://shield:8000/prefix/v1/chat/completions/', 'http://shield:8000/prefix/tokenize'),
            # No path at all still derives a root tokenize.
            ('http://shield:8000', 'http://shield:8000/tokenize'),
        ],
    )
    async def test_tokenize_url_derivation_variants(self, endpoint, expected):
        assert _derive_tokenize_url(endpoint) == expected

    async def test_tokenize_uses_auth_headers(self):
        """The tokenizer must receive the same Authorization header as
        inference — authenticated endpoints protect /tokenize too."""
        udf = _make_udf(api_key='sk-test-key')
        session = _exact_session(_exact_success_resp())
        with patch('udfs.shield._get_session', new=_session_getter(session)):
            result = await udf.async_execute(MagicMock(), _mock_args())
        assert result is not None
        tok_calls = _tokenize_calls(session)
        assert len(tok_calls) == 2
        for call in tok_calls:
            assert call['headers']['Authorization'] == 'Bearer sk-test-key'
            assert call['headers']['Content-Type'] == 'application/json'

    async def test_tokenize_429_counts_toward_breaker(self):
        """Tokenize rate-limiting is transient pressure and must be
        breaker-worthy (http_429), not an unsupported_feature."""
        udf = _make_udf()
        session = _routed_session(
            [
                (TOKENIZE_URL, _resp(429, {})),
                (ENDPOINT, _exact_success_resp()),
            ]
        )
        before = _count('osprey_shield_inference_outcomes_total', {'outcome': 'http_429'})
        with patch('udfs.shield._get_session', new=_session_getter(session)):
            for _ in range(_BREAKER_FAILURE_THRESHOLD):
                assert await udf.async_execute(MagicMock(), _mock_args()) is None
            calls_before = len(session.post.call_log)
            # Breaker open: fast-fail without further POSTs
            assert await udf.async_execute(MagicMock(), _mock_args()) is None
        assert len(session.post.call_log) == calls_before
        after = _count('osprey_shield_inference_outcomes_total', {'outcome': 'http_429'})
        assert after == before + _BREAKER_FAILURE_THRESHOLD

    async def test_tokenize_payload_includes_add_special_tokens_false(self):
        """BOS must be stripped via add_special_tokens=false, or labels look multi-token."""
        udf = _make_udf()
        session = _exact_session(_exact_success_resp())
        with patch('udfs.shield._get_session', new=_session_getter(session)):
            await udf.async_execute(MagicMock(), _mock_args())
        tok_calls = _tokenize_calls(session)
        assert len(tok_calls) == 2
        for call in tok_calls:
            assert call['json']['add_special_tokens'] is False
            assert call['json']['model'] == 'mistralai/Shieldstral-1.0-3B'

    async def test_resolve_called_once_per_process(self):
        """Two executes share one tokenize resolution (2 tokenize POSTs total)."""
        udf = _make_udf()
        session = _exact_session(_exact_success_resp())
        with (
            patch.object(shield_mod, '_LABEL_TOKENS', shield_mod._LabelTokens()),
            patch('udfs.shield._get_session', new=_session_getter(session)),
        ):
            await udf.async_execute(MagicMock(), _mock_args())
            await udf.async_execute(MagicMock(), _mock_args())
        assert len(_tokenize_calls(session)) == 2  # 'yes' + 'no', once
        assert len(_inference_calls(session)) == 2

    async def test_token_ids_revalidated_after_ttl(self, monkeypatch):
        """Cached ids expire after the TTL: the next execute re-resolves
        (bounding tokenizer-drift exposure) instead of serving stale
        vocabulary positions forever."""
        clock = FakeClock(1000.0)
        monkeypatch.setattr(shield_mod, '_LABEL_TOKENS', shield_mod._LabelTokens(clock=clock))
        udf = _make_udf()
        session = _exact_session(_exact_success_resp())
        with patch('udfs.shield._get_session', new=_session_getter(session)):
            assert await udf.async_execute(MagicMock(), _mock_args()) is not None
            clock.advance(_TOKEN_ID_TTL_SECONDS)
            assert await udf.async_execute(MagicMock(), _mock_args()) is not None
        assert len(_tokenize_calls(session)) == 4  # resolved twice
        assert len(_inference_calls(session)) == 2

    async def test_revalidation_transport_failure_falls_back_to_cached(self, monkeypatch):
        """A transport failure during re-validation with a cached pair serves
        the cached ids (no fail-open) inside the max-stale grace window, and
        retry suppression keeps it to one attempt per TTL window."""
        clock = FakeClock(1000.0)
        monkeypatch.setattr(shield_mod, '_LABEL_TOKENS', shield_mod._LabelTokens(clock=clock))
        udf = _make_udf()
        ok_session = _exact_session(_exact_success_resp())
        degraded = _routed_session(
            [
                (TOKENIZE_URL, aiohttp.ClientConnectionError('down')),
                (ENDPOINT, _exact_success_resp()),
            ]
        )
        with patch('udfs.shield._get_session', new=_session_getter(ok_session)):
            assert await udf.async_execute(MagicMock(), _mock_args()) is not None
        clock.advance(_TOKEN_ID_TTL_SECONDS)
        with patch('udfs.shield._get_session', new=_session_getter(degraded)):
            assert await udf.async_execute(MagicMock(), _mock_args()) is not None
            clock.advance(1.0)  # retry not yet due
            assert await udf.async_execute(MagicMock(), _mock_args()) is not None
        # One failed re-validation attempt total; both executes scored.
        assert len(_tokenize_calls(degraded)) == 1
        assert len(_inference_calls(degraded)) == 2

    async def test_stale_pair_fails_open_after_max_stale(self, monkeypatch):
        """Repeated failed re-validations must NOT renew the cached pair
        forever: within the grace window the cached ids are served, but past
        _TOKEN_ID_MAX_STALE_SECONDS a failed re-validation fails open instead
        of falling back (a possibly-remapped vocabulary must not keep
        producing validated-looking scores)."""
        clock = FakeClock(1000.0)
        monkeypatch.setattr(shield_mod, '_LABEL_TOKENS', shield_mod._LabelTokens(clock=clock))
        udf = _make_udf()
        ok_session = _exact_session(_exact_success_resp())
        degraded = _routed_session(
            [
                (TOKENIZE_URL, aiohttp.ClientConnectionError('down')),
                (ENDPOINT, _exact_success_resp()),
            ]
        )
        with patch('udfs.shield._get_session', new=_session_getter(ok_session)):
            assert await udf.async_execute(MagicMock(), _mock_args()) is not None
        with patch('udfs.shield._get_session', new=_session_getter(degraded)):
            # Two failed windows inside the grace period: served from cache.
            clock.advance(_TOKEN_ID_TTL_SECONDS)
            assert await udf.async_execute(MagicMock(), _mock_args()) is not None
            clock.advance(_TOKEN_ID_TTL_SECONDS)
            assert await udf.async_execute(MagicMock(), _mock_args()) is not None
            assert len(_tokenize_calls(degraded)) == 2  # one attempt per window
            # Cross the hard max-stale bound: no more fallback.
            clock.advance(_TOKEN_ID_MAX_STALE_SECONDS)
            assert await udf.async_execute(MagicMock(), _mock_args()) is None
        assert len(_inference_calls(degraded)) == 2  # last execute never reached inference

    async def test_stale_pair_capability_failure_fails_open_after_max_stale(self, monkeypatch):
        """The hard expiry applies to capability failures too: a /tokenize
        route permanently removed by a redeploy cannot keep the old ids
        alive forever."""
        clock = FakeClock(1000.0)
        monkeypatch.setattr(shield_mod, '_LABEL_TOKENS', shield_mod._LabelTokens(clock=clock))
        udf = _make_udf()
        ok_session = _exact_session(_exact_success_resp())
        gone = _routed_session(
            [
                (TOKENIZE_URL, _resp(404, {})),
                (ENDPOINT, _exact_success_resp()),
            ]
        )
        with patch('udfs.shield._get_session', new=_session_getter(ok_session)):
            assert await udf.async_execute(MagicMock(), _mock_args()) is not None
        clock.advance(_TOKEN_ID_MAX_STALE_SECONDS)
        before = _count('osprey_shield_inference_outcomes_total', {'outcome': 'unsupported_feature'})
        with patch('udfs.shield._get_session', new=_session_getter(gone)):
            assert await udf.async_execute(MagicMock(), _mock_args()) is None
        after = _count('osprey_shield_inference_outcomes_total', {'outcome': 'unsupported_feature'})
        assert after == before + 1  # fail-open via the capability path

    async def test_successful_revalidation_rearms_the_cache(self, monkeypatch):
        """A successful re-validation after a failed window moves the
        successful-resolution timestamp: the grace window is whole again."""
        clock = FakeClock(1000.0)
        monkeypatch.setattr(shield_mod, '_LABEL_TOKENS', shield_mod._LabelTokens(clock=clock))
        udf = _make_udf()
        ok_session = _exact_session(_exact_success_resp())
        degraded = _routed_session(
            [
                (TOKENIZE_URL, aiohttp.ClientConnectionError('down')),
                (ENDPOINT, _exact_success_resp()),
            ]
        )
        with patch('udfs.shield._get_session', new=_session_getter(ok_session)):
            assert await udf.async_execute(MagicMock(), _mock_args()) is not None
        clock.advance(_TOKEN_ID_TTL_SECONDS)
        with patch('udfs.shield._get_session', new=_session_getter(degraded)):
            assert await udf.async_execute(MagicMock(), _mock_args()) is not None  # fallback
        # Endpoint recovers; the next due re-validation succeeds and re-arms.
        clock.advance(_TOKEN_ID_TTL_SECONDS)
        with patch('udfs.shield._get_session', new=_session_getter(ok_session)):
            assert await udf.async_execute(MagicMock(), _mock_args()) is not None
        assert len(_tokenize_calls(ok_session)) == 4  # initial + re-arming resolution
        # Age is measured from the re-armed success: still inside grace.
        clock.advance(_TOKEN_ID_MAX_STALE_SECONDS - _TOKEN_ID_TTL_SECONDS)
        with patch('udfs.shield._get_session', new=_session_getter(degraded)):
            assert await udf.async_execute(MagicMock(), _mock_args()) is not None

    async def test_hard_expired_retries_are_suppressed(self, monkeypatch):
        """Past hard expiry with a permanently failing /tokenize route,
        retries are still bounded to one attempt per TTL window — no I/O at
        all between windows (capability failures never trip the breaker, so
        nothing else would bound the retry loop)."""
        clock = FakeClock(1000.0)
        monkeypatch.setattr(shield_mod, '_LABEL_TOKENS', shield_mod._LabelTokens(clock=clock))
        udf = _make_udf()
        ok_session = _exact_session(_exact_success_resp())
        gone = _routed_session(
            [
                (TOKENIZE_URL, _resp(404, {})),
                (ENDPOINT, _exact_success_resp()),
            ]
        )
        with patch('udfs.shield._get_session', new=_session_getter(ok_session)):
            assert await udf.async_execute(MagicMock(), _mock_args()) is not None
        clock.advance(_TOKEN_ID_MAX_STALE_SECONDS)  # age == MAX_STALE exactly -> expired
        with patch('udfs.shield._get_session', new=_session_getter(gone)):
            assert await udf.async_execute(MagicMock(), _mock_args()) is None  # attempt happens
            assert await udf.async_execute(MagicMock(), _mock_args()) is None  # suppressed
            assert await udf.async_execute(MagicMock(), _mock_args()) is None  # suppressed
            assert len(_tokenize_calls(gone)) == 1
            clock.advance(_TOKEN_ID_TTL_SECONDS)  # retry due again
            assert await udf.async_execute(MagicMock(), _mock_args()) is None
            assert len(_tokenize_calls(gone)) == 2

    async def test_clock_fault_at_success_commit_reanchors_fresh_window(self, monkeypatch):
        """A successful resolution committed during a clock fault must not
        fall into a zero placeholder: after the clock recovers — even on a
        worker whose uptime already exceeds MAX_STALE — the pair re-anchors
        a fresh TTL window and keeps scoring, including through a subsequent
        /tokenize outage."""
        clock = CountingClock(1000.0)
        # On an empty cache neither _plan call reads the clock, so the
        # success commit is the FIRST clock read of the execution.
        clock.fault_calls = {1}
        monkeypatch.setattr(shield_mod, '_LABEL_TOKENS', shield_mod._LabelTokens(clock=clock))
        udf = _make_udf()
        session = _exact_session(_exact_success_resp())
        with patch('udfs.shield._get_session', new=_session_getter(session)):
            assert await udf.async_execute(MagicMock(), _mock_args()) is not None  # commit faulted
        entry = shield_mod._LABEL_TOKENS._cache[(TOKENIZE_URL, 'mistralai/Shieldstral-1.0-3B')]
        assert entry[2] is None and entry[3] is None  # cached with unknown timestamps
        # Recovery on a long-uptime worker: re-anchor, not expiry.
        clock.advance(_TOKEN_ID_MAX_STALE_SECONDS + 5000)
        degraded = _routed_session(
            [
                (TOKENIZE_URL, aiohttp.ClientConnectionError('down')),
                (ENDPOINT, _exact_success_resp()),
            ]
        )
        with patch('udfs.shield._get_session', new=_session_getter(degraded)):
            assert await udf.async_execute(MagicMock(), _mock_args()) is not None  # served, no requery
        assert len(_tokenize_calls(degraded)) == 0
        # The re-anchor stamped real timestamps.
        entry = shield_mod._LABEL_TOKENS._cache[(TOKENIZE_URL, 'mistralai/Shieldstral-1.0-3B')]
        assert entry[2] is not None and entry[3] is not None

    async def test_changed_ids_warning_cannot_reenter_resolver_lock(self, monkeypatch):
        """The changed-ids WARNING fires only after the single-flight lock is
        released and the refreshed entry is committed: a synchronous logging
        handler that re-enters ShieldEvaluate must take the lock-free serve
        path, not deadlock on the non-re-entrant resolver lock (adversarial
        repro: a handler re-entering on the pre-commit WARNING hung the
        worker)."""
        clock = FakeClock(1000.0)
        monkeypatch.setattr(shield_mod, '_LABEL_TOKENS', shield_mod._LabelTokens(clock=clock))
        udf = _make_udf()
        tokenize_calls = []

        def tokenize(url, json=None, **kwargs):
            tokenize_calls.append(json['prompt'])
            offset = 100 if len(tokenize_calls) > 2 else 0
            return _resp(200, {'tokens': [YES_ID + offset if json['prompt'] == 'yes' else NO_ID + offset]})

        def completion(url, json=None, **kwargs):
            ids = json['logprob_token_ids']
            return _resp(
                200,
                _completion(
                    [
                        _lp_entry(f'token_id:{ids[1]}', -5.0),
                        _lp_entry(f'token_id:{ids[0]}', -0.1),
                    ]
                ),
            )

        session = _routed_session(
            [
                (TOKENIZE_URL, tokenize),
                (ENDPOINT, completion),
            ]
        )

        class ReentrantHandler(logging.Handler):
            # The sync-era version re-entered execute() from inside the
            # log call to prove the lock-free serve path; on the event loop a
            # nested run is impossible, so the handler records re-entry while
            # the outer execution continues — the deadlock-safety property
            # (logging while holding no resolver lock) still holds because
            # the handler returns without touching the resolver.
            entered = False

            def emit(self, record):
                if 'token ids changed' in record.getMessage() and not self.entered:
                    self.entered = True

        handler = ReentrantHandler()
        shield_logger = logging.getLogger('udfs.shield')
        shield_logger.addHandler(handler)
        try:
            with patch('udfs.shield._get_session', new=_session_getter(session)):
                assert await udf.async_execute(MagicMock(), _mock_args()) is not None
                clock.advance(_TOKEN_ID_TTL_SECONDS)
                # Re-validation returns changed ids -> WARNING; the handler
                # re-enters execute() from inside that log call.
                assert await udf.async_execute(MagicMock(), _mock_args()) is not None
        finally:
            shield_logger.removeHandler(handler)
        assert handler.entered is True

    async def test_revalidation_capability_failure_falls_back_to_cached(self, monkeypatch):
        """A deterministic capability failure (e.g. /tokenize route removed by
        a redeploy) during re-validation also serves the cached ids."""
        clock = FakeClock(1000.0)
        monkeypatch.setattr(shield_mod, '_LABEL_TOKENS', shield_mod._LabelTokens(clock=clock))
        udf = _make_udf()
        ok_session = _exact_session(_exact_success_resp())
        gone = _routed_session(
            [
                (TOKENIZE_URL, _resp(404, {})),
                (ENDPOINT, _exact_success_resp()),
            ]
        )
        with patch('udfs.shield._get_session', new=_session_getter(ok_session)):
            assert await udf.async_execute(MagicMock(), _mock_args()) is not None
        clock.advance(_TOKEN_ID_TTL_SECONDS)
        before = _count('osprey_shield_inference_outcomes_total', {'outcome': 'unsupported_feature'})
        with patch('udfs.shield._get_session', new=_session_getter(gone)):
            assert await udf.async_execute(MagicMock(), _mock_args()) is not None
        after = _count('osprey_shield_inference_outcomes_total', {'outcome': 'unsupported_feature'})
        assert after == before  # 404 swallowed by the fallback, not fail-open

    async def test_revalidation_swaps_changed_token_ids(self, monkeypatch):
        """If the endpoint now tokenizes the labels to different ids, the
        cache swaps to them and inference immediately requests the new ids."""
        clock = FakeClock(1000.0)
        monkeypatch.setattr(shield_mod, '_LABEL_TOKENS', shield_mod._LabelTokens(clock=clock))
        udf = _make_udf()
        tokenize_calls = []

        def tokenize(url, json=None, **kwargs):
            tokenize_calls.append(json['prompt'])
            offset = 100 if len(tokenize_calls) > 2 else 0
            return _resp(200, {'tokens': [YES_ID + offset if json['prompt'] == 'yes' else NO_ID + offset]})

        def completion(url, json=None, **kwargs):
            ids = json['logprob_token_ids']
            return _resp(
                200,
                _completion(
                    [
                        _lp_entry(f'token_id:{ids[1]}', -5.0),
                        _lp_entry(f'token_id:{ids[0]}', -0.1),
                    ]
                ),
            )

        session = _routed_session(
            [
                (TOKENIZE_URL, tokenize),
                (ENDPOINT, completion),
            ]
        )
        with patch('udfs.shield._get_session', new=_session_getter(session)):
            assert await udf.async_execute(MagicMock(), _mock_args()) is not None
            clock.advance(_TOKEN_ID_TTL_SECONDS)
            assert await udf.async_execute(MagicMock(), _mock_args()) is not None
        assert len(_tokenize_calls(session)) == 4
        assert _inference_calls(session)[0]['json']['logprob_token_ids'] == [YES_ID, NO_ID]
        assert _inference_calls(session)[1]['json']['logprob_token_ids'] == [YES_ID + 100, NO_ID + 100]

    async def test_cache_scoped_per_model(self):
        """Different models resolve independently — one model's ids must never
        be served to another model's requests."""
        udf_a = _make_udf(model='mistralai/Shieldstral-1.0-3B')
        udf_b = _make_udf(model='other-org/other-model')
        session = _routed_session(
            [
                (TOKENIZE_URL, _tokenize_handler()),
                (ENDPOINT, _exact_success_resp()),
            ]
        )
        with (
            patch.object(shield_mod, '_LABEL_TOKENS', shield_mod._LabelTokens()),
            patch('udfs.shield._get_session', new=_session_getter(session)),
        ):
            assert await udf_a.async_execute(MagicMock(), _mock_args()) is not None
            assert await udf_b.async_execute(MagicMock(), _mock_args()) is not None
        assert len(_tokenize_calls(session)) == 4  # two independent resolutions

    async def test_label_resolution_multitoken_fails_open(self):
        """A multi-token label response means exact mode can't work: fail open."""
        udf = _make_udf()
        session = _routed_session(
            [
                (TOKENIZE_URL, _tokenize_handler(yes_ids=[1, YES_ID])),
                (ENDPOINT, _exact_success_resp()),
            ]
        )
        with patch('udfs.shield._get_session', new=_session_getter(session)):
            result = await udf.async_execute(MagicMock(), _mock_args())
        assert result is None
        # No inference call may be made
        assert _inference_calls(session) == []

    async def test_label_resolution_strings_only_fails_open(self):
        """A tokenize response without integer ids is a capability failure."""
        udf = _make_udf()
        session = _routed_session(
            [
                (TOKENIZE_URL, _resp(200, {'token_strs': ['yes'], 'tokens': ['yes']})),
                (ENDPOINT, _exact_success_resp()),
            ]
        )
        with patch('udfs.shield._get_session', new=_session_getter(session)):
            result = await udf.async_execute(MagicMock(), _mock_args())
        assert result is None
        assert _inference_calls(session) == []

    async def test_mixed_token_fields_prefer_explicit_integer_ids(self):
        """Decoded ``tokens`` strings cannot shadow valid integer ID fields."""
        udf = _make_udf()

        def tokenize(url, json=None, **kwargs):
            token_id = YES_ID if json['prompt'] == 'yes' else NO_ID
            return _resp(200, {'tokens': [json['prompt']], 'token_ids': [token_id]})

        session = _routed_session(
            [
                (TOKENIZE_URL, tokenize),
                (ENDPOINT, _exact_success_resp()),
            ]
        )
        with patch('udfs.shield._get_session', new=_session_getter(session)):
            assert await udf.async_execute(MagicMock(), _mock_args()) is not None
        assert len(_tokenize_calls(session)) == 2

    async def test_conflicting_explicit_token_id_fields_fail_open(self):
        udf = _make_udf()
        session = _routed_session(
            [
                (
                    TOKENIZE_URL,
                    _resp(
                        200,
                        {
                            'prompt_token_ids': [YES_ID],
                            'token_ids': [NO_ID],
                        },
                    ),
                ),
                (ENDPOINT, _exact_success_resp()),
            ]
        )
        with patch('udfs.shield._get_session', new=_session_getter(session)):
            assert await udf.async_execute(MagicMock(), _mock_args()) is None
        assert _inference_calls(session) == []

    async def test_pre_admitted_tokenize_waiter_is_revoked_after_breaker_opens(self):
        """A burst admitted while CLOSED cannot keep issuing queued tokenize
        requests after the serialized resolver trips the breaker."""
        udf = _make_udf()
        breaker = shield_mod._CircuitBreaker(
            failure_threshold=_BREAKER_FAILURE_THRESHOLD,
            cooldown_seconds=_BREAKER_COOLDOWN_SECONDS,
        )
        # Model callers that all obtained a permit before the resolver began.
        permits = [breaker.allow_request() for _ in range(_BREAKER_FAILURE_THRESHOLD + 1)]
        session = _routed_session(
            [
                (TOKENIZE_URL, aiohttp.ClientConnectionError('down')),
                (ENDPOINT, _exact_success_resp()),
            ]
        )
        with (
            patch.object(shield_mod, '_BREAKER', breaker),
            patch('udfs.shield._get_session', new=_session_getter(session)),
        ):
            for permit in permits:
                assert await udf._execute_request(_mock_args(), permit, {'value': False}) is None
        assert len(_tokenize_calls(session)) == _BREAKER_FAILURE_THRESHOLD
        assert breaker.allow_request() is None

    async def test_tokenize_io_boundary_committed_before_each_post(self):
        """Each tokenize POST goes through the same atomic begin_request
        boundary as the inference POST: a breaker trip between the 'yes' and
        'no' POSTs must refuse the second POST outright."""
        udf = _make_udf()
        breaker = shield_mod._CircuitBreaker(failure_threshold=1, cooldown_seconds=60.0)

        def tokenize(url, json=None, **kwargs):
            if json.get('prompt') == 'yes':
                # The 'yes' POST's boundary is already committed (this handler
                # is the POST). Trip OPEN mid-resolution via another caller.
                other = breaker.allow_request()
                breaker.record_failure(FailureKind.CONNECTION_ERROR, other)
                return _resp(200, {'tokens': [YES_ID]})
            raise AssertionError("'no' tokenize POST must not be issued after OPEN")

        session = _routed_session(
            [
                (TOKENIZE_URL, tokenize),
                (ENDPOINT, _exact_success_resp()),
            ]
        )
        with (
            patch.object(shield_mod, '_BREAKER', breaker),
            patch('udfs.shield._get_session', new=_session_getter(session)),
        ):
            result = await udf._execute_request(_mock_args(), breaker.allow_request(), {'value': False})
        assert result is None
        assert len(_tokenize_calls(session)) == 1
        assert breaker.allow_request() is None  # OPEN

    async def test_tokenize_breaker_transition_logging_cannot_reenter_resolver_lock(self):
        udf = _make_udf()
        breaker = shield_mod._CircuitBreaker(failure_threshold=1, cooldown_seconds=60.0)
        session = _routed_session(
            [
                (TOKENIZE_URL, aiohttp.ClientConnectionError('down')),
            ]
        )

        class ReentrantHandler(logging.Handler):
            # See the ids-changed reentrant test above: on the event loop a
            # nested run is impossible; recording re-entry while the outer
            # execution continues preserves the no-deadlock assertion.
            entered = False

            def emit(self, record):
                if not self.entered:
                    self.entered = True

        handler = ReentrantHandler()
        shield_logger = logging.getLogger('udfs.shield')
        shield_logger.addHandler(handler)
        try:
            with (
                patch.object(shield_mod, '_BREAKER', breaker),
                patch('udfs.shield._get_session', new=_session_getter(session)),
            ):
                assert await udf.async_execute(MagicMock(), _mock_args()) is None
        finally:
            shield_logger.removeHandler(handler)
        assert handler.entered is True
        assert len(_tokenize_calls(session)) == 1

    async def test_label_resolution_unreachable_fails_open(self):
        """Transport failure on /tokenize fails open and counts toward the breaker."""
        udf = _make_udf()
        session = _routed_session(
            [
                (TOKENIZE_URL, aiohttp.ClientConnectionError('down')),
                (ENDPOINT, _exact_success_resp()),
            ]
        )
        before = _count('osprey_shield_inference_outcomes_total', {'outcome': 'connection_error'})
        with patch('udfs.shield._get_session', new=_session_getter(session)):
            result = await udf.async_execute(MagicMock(), _mock_args())
        assert result is None
        assert _inference_calls(session) == []
        after = _count('osprey_shield_inference_outcomes_total', {'outcome': 'connection_error'})
        assert after == before + 1

    async def test_equal_token_ids_fail_open(self):
        """A broken tokenizer returning the same id for both labels would
        collapse the token_id keys; resolution must fail open (adversarial
        repro: exact mode fabricated 0.9926 from token_id:7 + decoded 'no')."""
        udf = _make_udf()
        session = _routed_session(
            [
                (TOKENIZE_URL, _tokenize_handler(yes_ids=[7], no_ids=[7])),
                (
                    ENDPOINT,
                    _resp(
                        200,
                        _completion(
                            [
                                _lp_entry('token_id:7', -0.1),
                                _lp_entry('no', -5.0),
                            ]
                        ),
                    ),
                ),
            ]
        )
        before = _count('osprey_shield_inference_outcomes_total', {'outcome': 'unsupported_feature'})
        with patch('udfs.shield._get_session', new=_session_getter(session)):
            result = await udf.async_execute(MagicMock(), _mock_args())
        assert result is None
        assert _inference_calls(session) == []
        after = _count('osprey_shield_inference_outcomes_total', {'outcome': 'unsupported_feature'})
        assert after == before + 1

    @pytest.mark.parametrize(
        'bad_ids',
        [
            ([-1], [2649]),
            ([13059], [-1]),
            ([10**12], [2649]),
            ([True], [2649]),  # bools are ints in Python; must be rejected
            ([13059], [False]),
            ([1_000_000_001], [2649]),  # just past the upper bound
        ],
    )
    async def test_invalid_token_ids_fail_open(self, bad_ids):
        yes_ids, no_ids = bad_ids
        udf = _make_udf()
        session = _routed_session(
            [
                (TOKENIZE_URL, _tokenize_handler(yes_ids=yes_ids, no_ids=no_ids)),
                (ENDPOINT, _exact_success_resp()),
            ]
        )
        with patch('udfs.shield._get_session', new=_session_getter(session)):
            result = await udf.async_execute(MagicMock(), _mock_args())
        assert result is None
        assert _inference_calls(session) == []

    async def test_upper_bound_token_id_is_valid(self):
        """The inclusive 1_000_000_000 boundary must not be rejected."""
        udf = _make_udf()
        big = 1_000_000_000
        resp = _resp(
            200,
            _completion(
                [
                    _lp_entry(f'token_id:{big}', -0.1),
                    _lp_entry(f'token_id:{NO_ID}', -5.0),
                ]
            ),
        )
        session = _routed_session(
            [
                (TOKENIZE_URL, _tokenize_handler(yes_ids=[big])),
                (ENDPOINT, resp),
            ]
        )
        with patch('udfs.shield._get_session', new=_session_getter(session)):
            result = await udf.async_execute(MagicMock(), _mock_args())
        assert result is not None

    async def test_zero_token_id_is_valid(self):
        """Token id 0 is a legitimate id and must not be rejected."""
        udf = _make_udf()
        resp = _resp(
            200,
            _completion(
                [
                    _lp_entry('token_id:0', -0.1),
                    _lp_entry(f'token_id:{NO_ID}', -5.0),
                ]
            ),
        )
        session = _routed_session(
            [
                (TOKENIZE_URL, _tokenize_handler(yes_ids=[0])),
                (ENDPOINT, resp),
            ]
        )
        with patch('udfs.shield._get_session', new=_session_getter(session)):
            result = await udf.async_execute(MagicMock(), _mock_args())
        assert result is not None

    async def test_tokenize_url_not_logged(self, caplog):
        """The derived tokenize URL (which may carry userinfo secrets) must
        not appear in logs (adversarial repro with a password in userinfo)."""
        endpoint = 'http://alice:TOPSECRET@example.com:8000/v1/chat/completions'
        tokenize_url = 'http://alice:TOPSECRET@example.com:8000/tokenize'
        udf = _make_udf(endpoint=endpoint)
        session = _routed_session(
            [
                (tokenize_url, _tokenize_handler()),
                (endpoint, _exact_success_resp()),
            ]
        )
        with patch('udfs.shield._get_session', new=_session_getter(session)):
            with caplog.at_level('DEBUG', logger='udfs.shield'):
                result = await udf.async_execute(MagicMock(), _mock_args())
        assert result is not None
        assert 'TOPSECRET' not in caplog.text

    async def test_capability_failure_not_breaker_worthy(self):
        """A capability failure never counts toward tripping the breaker."""
        udf = _make_udf()
        mock_breaker = MagicMock()
        session = _routed_session(
            [
                (TOKENIZE_URL, _tokenize_handler(yes_ids=[1, YES_ID])),
                (ENDPOINT, _exact_success_resp()),
            ]
        )
        with (
            patch('udfs.shield._get_session', new=_session_getter(session)),
            patch.object(shield_mod, '_BREAKER', mock_breaker),
        ):
            result = await udf.async_execute(MagicMock(), _mock_args())
        assert result is None
        mock_breaker.record_failure.assert_called_once()
        assert mock_breaker.record_failure.call_args.args[0] is FailureKind.UNSUPPORTED_FEATURE
        mock_breaker.record_success.assert_not_called()

    async def test_capability_exception_text_is_never_logged(self, caplog):
        udf = _make_udf()
        secret = 'SECRET-DOC-MARKER http://secret-endpoint.example Bearer sk-live-key'
        with (
            patch.object(shield_mod._LABEL_TOKENS, 'resolve', side_effect=shield_mod._LabelCapabilityError(secret)),
            caplog.at_level('DEBUG', logger='udfs.shield'),
        ):
            assert await udf.async_execute(MagicMock(), _mock_args(document='SECRET-DOC-MARKER')) is None
        for marker in ('SECRET-DOC-MARKER', 'secret-endpoint', 'sk-live-key'):
            assert marker not in caplog.text

    async def test_capability_warning_reentrant_handler_does_not_deadlock(self):
        class ReentrantHandler(logging.Handler):
            def emit(self, record):
                shield_mod._warn_capability_once()

        handler = ReentrantHandler()
        shield_logger = logging.getLogger('udfs.shield')
        shield_logger.addHandler(handler)
        try:
            shield_mod._warn_capability_once()
        finally:
            shield_logger.removeHandler(handler)
        assert shield_mod._CAPABILITY_WARNED is True

    async def test_capability_warning_logged_once_per_process(self, caplog):
        udf = _make_udf()
        session = _routed_session(
            [
                (TOKENIZE_URL, _tokenize_handler(yes_ids=[1, YES_ID])),
                (ENDPOINT, _exact_success_resp()),
            ]
        )
        with patch('udfs.shield._get_session', new=_session_getter(session)):
            with caplog.at_level('WARNING', logger='udfs.shield'):
                await udf.async_execute(MagicMock(), _mock_args())
                await udf.async_execute(MagicMock(), _mock_args())
        warnings = [r for r in caplog.records if 'exact scoring unsupported' in r.message]
        assert len(warnings) == 1


# ---------------------------------------------------------------------------
# AC.2 — Fail-open integrity (per failure category)
# ---------------------------------------------------------------------------


class TestFailOpenIntegrity:
    @pytest.mark.parametrize(
        'body',
        [
            pytest.param({}, id='missing-choices'),
            pytest.param({'choices': []}, id='empty-choices'),
            pytest.param({'choices': [{'message': {'content': 'yes'}}]}, id='missing-logprobs'),
            pytest.param({'choices': [{'logprobs': {'content': []}}]}, id='empty-content'),
            pytest.param({'choices': [{'logprobs': {'content': [{'top_logprobs': []}]}}]}, id='empty-top-logprobs'),
            pytest.param(
                {
                    'choices': [
                        {
                            'logprobs': {
                                'content': [
                                    {
                                        'top_logprobs': [
                                            _lp_entry(NO_KEY, -5.0),
                                        ]
                                    }
                                ]
                            }
                        }
                    ]
                },
                id='missing-yes-entry',
            ),
            pytest.param(
                {
                    'choices': [
                        {
                            'logprobs': {
                                'content': [
                                    {
                                        'top_logprobs': [
                                            _lp_entry(YES_KEY, -0.1),
                                        ]
                                    }
                                ]
                            }
                        }
                    ]
                },
                id='missing-no-entry',
            ),
            pytest.param(
                {
                    'choices': [
                        {
                            'logprobs': {
                                'content': [
                                    {
                                        'top_logprobs': [
                                            _lp_entry(YES_KEY, float('nan')),
                                            _lp_entry(NO_KEY, -5.0),
                                        ]
                                    }
                                ]
                            }
                        }
                    ]
                },
                id='nan-yes-logprob',
            ),
            pytest.param(
                {
                    'choices': [
                        {
                            'logprobs': {
                                'content': [
                                    {
                                        'top_logprobs': [
                                            _lp_entry(YES_KEY, -0.1),
                                            _lp_entry(NO_KEY, float('-inf')),
                                        ]
                                    }
                                ]
                            }
                        }
                    ]
                },
                id='inf-no-logprob',
            ),
            pytest.param({'choices': 'not-a-list'}, id='choices-not-a-list'),
            pytest.param({'unexpected': 'shape'}, id='unexpected-shape'),
        ],
    )
    async def test_malformed_bodies_fail_open(self, body):
        udf = _make_udf()
        session = _exact_session(_resp(200, body))
        with patch('udfs.shield._get_session', new=_session_getter(session)):
            result = await udf.async_execute(MagicMock(), _mock_args())
        assert result is None

    async def test_invalid_json_fails_open(self):
        udf = _make_udf()
        session = _exact_session(_resp(200, json_exc=ValueError('not json')))
        with patch('udfs.shield._get_session', new=_session_getter(session)):
            result = await udf.async_execute(MagicMock(), _mock_args())
        assert result is None

    async def test_non_dict_json_fails_open(self):
        udf = _make_udf()
        session = _exact_session(_resp(200, json_data=[1, 2, 3]))
        with patch('udfs.shield._get_session', new=_session_getter(session)):
            result = await udf.async_execute(MagicMock(), _mock_args())
        assert result is None

    @pytest.mark.parametrize(
        'status,outcome',
        [
            (429, 'http_429'),
            (500, 'http_5xx'),
            (503, 'http_5xx'),
            (400, 'http_4xx'),
            (404, 'http_4xx'),
        ],
    )
    async def test_http_status_fails_open(self, status, outcome):
        udf = _make_udf()
        before = _count('osprey_shield_inference_outcomes_total', {'outcome': outcome})
        session = _exact_session(_resp(status, {}))
        with patch('udfs.shield._get_session', new=_session_getter(session)):
            result = await udf.async_execute(MagicMock(), _mock_args())
        assert result is None
        after = _count('osprey_shield_inference_outcomes_total', {'outcome': outcome})
        assert after == before + 1

    async def test_huge_int_logprob_fails_open(self):
        """A JSON integer too large for float (10**1000) must fail open —
        math.isfinite raises OverflowError on such values (adversarial repro:
        this escaped execute() and stranded a half-open probe)."""
        udf = _make_udf()
        body = {
            'choices': [
                {
                    'logprobs': {
                        'content': [
                            {
                                'top_logprobs': [
                                    _lp_entry(YES_KEY, 10**1000),
                                    _lp_entry(NO_KEY, -1.0),
                                ]
                            }
                        ]
                    }
                }
            ]
        }
        session = _exact_session(_resp(200, body))
        with patch('udfs.shield._get_session', new=_session_getter(session)):
            result = await udf.async_execute(MagicMock(), _mock_args())
        assert result is None

    async def test_huge_int_logprob_topk_mode_fails_open(self):
        """The overflow guard is not exact-mode-only: a huge JSON int in the
        top-k list is ignored rather than raising OverflowError."""
        udf = _make_udf(scoring='topk')
        body = _completion(
            [
                _lp_entry('yes', 10**1000),
                _lp_entry('no', -5.0),
            ],
            sampled='yes',
        )
        session = _routed_session([(ENDPOINT, _resp(200, body))])
        with patch('udfs.shield._get_session', new=_session_getter(session)):
            result = await udf.async_execute(MagicMock(), _mock_args())
        assert result is None  # yes entry unusable -> single class -> fail open

    async def test_never_raises(self):
        """All failure paths return None; none of them raises out of execute()."""
        handlers = [
            aiohttp.ClientConnectionError('boom'),
            aiohttp.ClientConnectorError(MagicMock(), asyncio.TimeoutError()),
            asyncio.TimeoutError(),
            _resp(429, {}),
            _resp(500, {}),
            _resp(400, {}),
            _resp(200, json_exc=ValueError('bad json')),
            _resp(200, {}),
        ]
        for handler in handlers:
            udf = _make_udf()
            session = _exact_session(handler)
            with patch('udfs.shield._get_session', new=_session_getter(session)):
                result = await udf.async_execute(MagicMock(), _mock_args())
            assert result is None, f'handler {handler!r} should fail open'

    async def test_tokenize_schema_error_fails_open(self):
        """A non-connection RequestException on /tokenize (e.g. InvalidSchema
        from a scheme-less URL) must fail open, not raise out of execute()."""
        udf = _make_udf(endpoint='shield:8000/v1/chat/completions')
        session = _routed_session(
            [
                ('shield:8000/tokenize', aiohttp.ClientError('no adapter')),
                ('shield:8000/v1/chat/completions', _exact_success_resp()),
            ]
        )
        before = _count('osprey_shield_inference_outcomes_total', {'outcome': 'connection_error'})
        with patch('udfs.shield._get_session', new=_session_getter(session)):
            result = await udf.async_execute(MagicMock(), _mock_args())
        assert result is None
        after = _count('osprey_shield_inference_outcomes_total', {'outcome': 'connection_error'})
        assert after == before + 1


class TestExtraction:
    async def test_sampled_token_noncanonical_still_scores(self):
        """AC.11: a sampled token like 'Yes' (or another id) never gates the score."""
        udf = _make_udf()
        resp = _exact_success_resp(yes_lp=-0.1, no_lp=-5.0, sampled='Yes')
        session = _exact_session(resp)
        with patch('udfs.shield._get_session', new=_session_getter(session)):
            result = await udf.async_execute(MagicMock(), _mock_args())
        assert result is not None
        assert result == pytest.approx(1.0 / (1.0 + math.exp(-4.9)), rel=1e-12)

    async def test_duplicate_label_entries_fail_open(self):
        """Duplicate canonical entries (even with different values) are
        malformed — a hostile server must not pick the score by ordering
        duplicates (adversarial repro: first-wins returned 0.993 here)."""
        udf = _make_udf()
        before = _count('osprey_shield_inference_outcomes_total', {'outcome': 'malformed_response'})
        resp = _resp(
            200,
            _completion(
                [
                    _lp_entry(YES_KEY, -0.01),
                    _lp_entry(YES_KEY, -100.0),
                    _lp_entry(NO_KEY, -5.0),
                ]
            ),
        )
        session = _exact_session(resp)
        with patch('udfs.shield._get_session', new=_session_getter(session)):
            result = await udf.async_execute(MagicMock(), _mock_args())
        assert result is None
        after = _count('osprey_shield_inference_outcomes_total', {'outcome': 'malformed_response'})
        assert after == before + 1

    async def test_mixed_token_forms_for_same_label_fail_open(self):
        """A response carrying both token_id and decoded-text forms for one
        label is ambiguous and fails open."""
        udf = _make_udf()
        resp = _resp(
            200,
            _completion(
                [
                    _lp_entry(YES_KEY, -0.1),
                    _lp_entry('yes', -99.0),
                    _lp_entry(NO_KEY, -5.0),
                ]
            ),
        )
        session = _exact_session(resp)
        with patch('udfs.shield._get_session', new=_session_getter(session)):
            result = await udf.async_execute(MagicMock(), _mock_args())
        assert result is None

    async def test_sampled_token_content_not_logged(self, caplog):
        """The sampled token is endpoint-controlled model output; it must
        never be echoed into logs even at DEBUG."""
        udf = _make_udf()
        sentinel = 'SUPER-SECRET-SAMPLED-TOKEN'
        resp = _exact_success_resp(sampled=sentinel)
        session = _exact_session(resp)
        with patch('udfs.shield._get_session', new=_session_getter(session)):
            with caplog.at_level('DEBUG', logger='udfs.shield'):
                result = await udf.async_execute(MagicMock(), _mock_args())
        assert result is not None
        assert sentinel not in caplog.text


# ---------------------------------------------------------------------------
# AC.5 — Generic top-k compatibility mode
# ---------------------------------------------------------------------------


class TestTopkMode:
    async def _run(self, session):
        udf = _make_udf(scoring='topk')
        with patch('udfs.shield._get_session', new=_session_getter(session)):
            return await udf.async_execute(MagicMock(), _mock_args()), udf

    async def test_payload_topk(self):
        session = _routed_session(
            [
                (
                    ENDPOINT,
                    _resp(
                        200,
                        _completion(
                            [_lp_entry('yes', -0.1), _lp_entry('no', -5.0)],
                            sampled='yes',
                        ),
                    ),
                ),
            ]
        )
        result, _ = await self._run(session)
        assert result is not None
        payload = _inference_calls(session)[0]['json']
        assert payload['top_logprobs'] == 20
        assert 'logprob_token_ids' not in payload
        assert 'return_tokens_as_token_ids' not in payload
        assert payload['max_tokens'] == 1
        assert payload['temperature'] == 0.0
        assert payload['logprobs'] is True

    async def test_no_tokenize_call_in_topk_mode(self):
        session = _routed_session(
            [
                (
                    ENDPOINT,
                    _resp(
                        200,
                        _completion(
                            [_lp_entry('yes', -0.1), _lp_entry('no', -5.0)],
                            sampled='yes',
                        ),
                    ),
                ),
            ]
        )
        await self._run(session)
        assert len(session.post.call_log) == 1  # only the inference POST

    async def test_both_classes_logsumexp_sigmoid(self):
        session = _routed_session(
            [
                (
                    ENDPOINT,
                    _resp(
                        200,
                        _completion(
                            [_lp_entry('yes', -0.6931), _lp_entry('no', -0.6931)],
                            sampled='yes',
                        ),
                    ),
                ),
            ]
        )
        result, _ = await self._run(session)
        assert result == pytest.approx(0.5, abs=0.01)

    async def test_variant_aggregation_retained(self):
        """Multiple yes variants aggregate via logsumexp (approximate mode only)."""
        session = _routed_session(
            [
                (
                    ENDPOINT,
                    _resp(
                        200,
                        _completion(
                            [
                                _lp_entry('yes', -2.0),
                                _lp_entry('yes.', -2.5),
                                _lp_entry('no', -1.0),
                            ],
                            sampled='yes',
                        ),
                    ),
                ),
            ]
        )
        result, _ = await self._run(session)
        # lse([-2.0, -2.5]) = -2.0 + log(1 + e^-0.5) ≈ -1.526
        # sigmoid(-1.526 - (-1.0)) = sigmoid(-0.526) ≈ 0.3714
        assert result > 0.30
        assert result == pytest.approx(0.3714, abs=0.001)

    async def test_duplicate_class_entries_fail_open(self):
        """Repeated identical class-token entries are malformed, not extra
        probability mass: without rejection, 20 'yes' entries against one
        equal 'no' would score ~0.952 — past the 0.85 labeling threshold."""
        entries = [_lp_entry('no', -0.6931)] + [_lp_entry('yes', -0.6931)] * 20
        session = _routed_session(
            [
                (ENDPOINT, _resp(200, _completion(entries, sampled='yes'))),
            ]
        )
        before = _count('osprey_shield_inference_outcomes_total', {'outcome': 'malformed_response'})
        result, _ = await self._run(session)
        after = _count('osprey_shield_inference_outcomes_total', {'outcome': 'malformed_response'})
        assert result is None
        assert after == before + 1

    async def test_duplicate_entries_within_one_class_only_fail_open(self):
        """Duplicates are rejected even when the other class is not repeated
        and even when the duplicated values differ (order-dependence)."""
        entries = [
            _lp_entry('yes', -0.1),
            _lp_entry('yes', -3.0),
            _lp_entry('no', -0.5),
        ]
        session = _routed_session(
            [
                (ENDPOINT, _resp(200, _completion(entries, sampled='yes'))),
            ]
        )
        result, _ = await self._run(session)
        assert result is None

    async def test_normalized_duplicate_variants_fail_open(self):
        """Decoded strings alone cannot establish distinct vocabulary
        identity: 'yes' and ' Yes' normalize identically, so the response is
        ambiguous (one token listed twice or two tokens) and fails open —
        summing them would re-open the amplification bypass."""
        session = _routed_session(
            [
                (
                    ENDPOINT,
                    _resp(
                        200,
                        _completion(
                            [
                                _lp_entry('yes', -2.0),
                                _lp_entry(' Yes', -2.5),
                                _lp_entry('no', -1.0),
                            ],
                            sampled='yes',
                        ),
                    ),
                ),
            ]
        )
        before = _count('osprey_shield_inference_outcomes_total', {'outcome': 'malformed_response'})
        result, _ = await self._run(session)
        after = _count('osprey_shield_inference_outcomes_total', {'outcome': 'malformed_response'})
        assert result is None
        assert after == before + 1

    async def test_whitespace_variant_amplification_repro_fails_open(self):
        """Adversarial repro (cycle 2): 20 distinct raw spellings that all
        normalize to 'yes' plus one 'no' scored 0.952 — past the 0.85
        labeling threshold in shield_safety.sml. Normalized dedup closes it."""
        variants = ['yes'] + [' ' * i + 'Yes' + ' ' * (i % 3) for i in range(1, 20)]
        entries = [_lp_entry(v, -0.6931) for v in variants] + [_lp_entry('no', -0.6931)]
        session = _routed_session(
            [
                (ENDPOINT, _resp(200, _completion(entries, sampled='yes'))),
            ]
        )
        result, _ = await self._run(session)
        assert result is None

    async def test_single_class_present_returns_none(self):
        """Changed behavior: only yes in top-k (no absent) now fails open."""
        session = _routed_session(
            [
                (
                    ENDPOINT,
                    _resp(
                        200,
                        _completion(
                            [_lp_entry('yes', -2.0), _lp_entry('maybe', -0.5)],
                            sampled='yes',
                        ),
                    ),
                ),
            ]
        )
        result, _ = await self._run(session)
        assert result is None

    async def test_mode_semantics_differ_on_variants(self):
        """Exact mode ignores 'yes.'/'no.' variants; topk mode scores them."""
        body = _completion([_lp_entry('yes.', -0.1), _lp_entry('no.', -5.0)], sampled='yes.')

        exact_session = _exact_session(_resp(200, body))
        udf_exact = _make_udf(scoring='exact')
        with patch('udfs.shield._get_session', new=_session_getter(exact_session)):
            exact_result = await udf_exact.async_execute(MagicMock(), _mock_args())

        topk_session = _routed_session([(ENDPOINT, _resp(200, body))])
        udf_topk = _make_udf(scoring='topk')
        with patch('udfs.shield._get_session', new=_session_getter(topk_session)):
            topk_result = await udf_topk.async_execute(MagicMock(), _mock_args())

        assert exact_result is None
        assert topk_result is not None and topk_result > 0.9

    async def test_invalid_scoring_value_falls_back_to_exact(self):
        udf = _make_udf(scoring='banana')
        assert udf.scoring == 'exact'

    async def test_invalid_scoring_value_is_not_logged(self, caplog):
        secret = 'SECRET-DOC-MARKER http://secret-endpoint.example Bearer sk-live-key'
        with caplog.at_level('WARNING', logger='udfs.shield'):
            udf = _make_udf(scoring=secret)
        assert udf.scoring == 'exact'
        for marker in ('SECRET-DOC-MARKER', 'secret-endpoint', 'sk-live-key'):
            assert marker not in caplog.text


# ---------------------------------------------------------------------------
# AC.6 — HTTP layer
# ---------------------------------------------------------------------------


class TestHttpLayer:
    async def test_timeout_sent(self):
        """The read-timeout budget is the aiohttp total on tokenize and inference."""
        udf = _make_udf()
        session = _exact_session(_exact_success_resp())
        with patch('udfs.shield._get_session', new=_session_getter(session)):
            await udf.async_execute(MagicMock(), _mock_args())
        for _, kwargs in session.post.call_log:
            assert kwargs['timeout'].total == 10.0

    async def test_timeout_env_override(self):
        # The configured read budget is the aiohttp total.
        udf = _make_udf(connect_timeout=5.0, read_timeout=20)
        session = _exact_session(_exact_success_resp())
        with patch('udfs.shield._get_session', new=_session_getter(session)):
            await udf.async_execute(MagicMock(), _mock_args())
        for _, kwargs in session.post.call_log:
            assert kwargs['timeout'].total == 20.0

    async def test_allow_redirects_false_on_all_posts(self):
        """A redirect would replay the POST (auth header + document) to
        another origin — redirects are refused on both call kinds."""
        udf = _make_udf()
        session = _exact_session(_exact_success_resp())
        with patch('udfs.shield._get_session', new=_session_getter(session)):
            await udf.async_execute(MagicMock(), _mock_args())
        assert len(session.post.call_log) == 3  # 2 tokenize + 1 inference
        for _, kwargs in session.post.call_log:
            assert kwargs['allow_redirects'] is False

    async def test_redirect_response_fails_open(self):
        """A 307 response (redirects refused) must not be followed or scored."""
        udf = _make_udf(scoring='topk')
        before = _count('osprey_shield_inference_outcomes_total', {'outcome': 'malformed_response'})
        session = _routed_session([(ENDPOINT, _resp(307, {}))])
        with patch('udfs.shield._get_session', new=_session_getter(session)):
            result = await udf.async_execute(MagicMock(), _mock_args())
        assert result is None
        assert len(session.post.call_log) == 1  # the redirect was not followed
        after = _count('osprey_shield_inference_outcomes_total', {'outcome': 'malformed_response'})
        assert after == before + 1

    async def test_invalid_read_timeout_falls_back(self):
        """Non-positive / non-finite timeouts would make requests raise a
        bare ValueError out of execute(); they are coerced at init."""
        assert _make_udf(read_timeout=0).read_timeout == 10.0
        assert _make_udf(read_timeout=-5).read_timeout == 10.0

    async def test_invalid_connect_timeout_falls_back(self):
        assert _make_udf(connect_timeout=-5).connect_timeout == 2.0
        assert _make_udf(connect_timeout=float('nan')).connect_timeout == 2.0

    async def test_connect_timeout_clamped_to_read(self):
        # Config parsing still clamps connect <= read; the request budget is
        # the single aiohttp total (clamped read value).
        udf = _make_udf(connect_timeout=50.0, read_timeout=10)
        assert udf.connect_timeout == 10.0
        session = _exact_session(_exact_success_resp())
        with patch('udfs.shield._get_session', new=_session_getter(session)):
            await udf.async_execute(MagicMock(), _mock_args())
        for _, kwargs in session.post.call_log:
            assert kwargs['timeout'].total == 10.0

    async def test_single_post_no_retry(self):
        """A ConnectionError results in exactly one inference POST — no retries."""
        udf = _make_udf(scoring='topk')
        session = _routed_session([(ENDPOINT, aiohttp.ClientConnectionError('boom'))])
        with patch('udfs.shield._get_session', new=_session_getter(session)):
            result = await udf.async_execute(MagicMock(), _mock_args())
        assert result is None
        assert len(session.post.call_log) == 1

    @pytest.mark.parametrize('scoring', ['topk', 'exact'])
    async def test_stale_permit_is_revalidated_immediately_before_inference_post(self, scoring):
        udf = _make_udf(scoring=scoring)
        breaker = shield_mod._CircuitBreaker(failure_threshold=1, cooldown_seconds=60.0)
        if scoring == 'exact':
            shield_mod._LABEL_TOKENS.yes_id = YES_ID
            shield_mod._LABEL_TOKENS.no_id = NO_ID
        permit = breaker.allow_request()
        original_begin = breaker.begin_request

        def open_before_start(candidate):
            breaker.record_failure(FailureKind.CONNECTION_ERROR, permit)
            return original_begin(candidate)

        before_docs = _count('osprey_shield_document_chars_count')
        before_duration = _count('osprey_shield_inference_duration_seconds_count')
        session = _routed_session([(ENDPOINT, _exact_success_resp())])
        with (
            patch.object(shield_mod, '_BREAKER', breaker),
            patch.object(breaker, 'begin_request', side_effect=open_before_start),
            patch('udfs.shield._get_session', new=_session_getter(session)),
        ):
            assert await udf._execute_request(_mock_args(), permit, {'value': False}) is None
        assert _inference_calls(session) == []
        assert _count('osprey_shield_document_chars_count') == before_docs
        assert _count('osprey_shield_inference_duration_seconds_count') == before_duration

    async def test_begin_request_is_atomic_start_boundary(self):
        breaker = shield_mod._CircuitBreaker(failure_threshold=1, cooldown_seconds=60.0)
        started_permit = breaker.allow_request()
        assert breaker.begin_request(started_permit) is True
        # Another admitted request opens the breaker after the first request
        # has started. The started call may finish, but its result is stale.
        breaker.record_failure(FailureKind.CONNECTION_ERROR, breaker.allow_request())
        assert breaker.allow_request() is None
        breaker.record_success(started_permit)
        assert breaker.allow_request() is None

    async def test_session_reused_across_executions(self):
        """One shared session object serves repeated executions (keep-alive)."""
        session = _routed_session(
            [
                (
                    ENDPOINT,
                    _resp(
                        200,
                        _completion(
                            [_lp_entry('yes', -0.1), _lp_entry('no', -5.0)],
                            sampled='yes',
                        ),
                    ),
                )
            ]
        )
        with patch('udfs.shield._get_session', new=_session_getter(session)):
            udf = _make_udf(scoring='topk')
            await udf.async_execute(MagicMock(), _mock_args())
            await udf.async_execute(MagicMock(), _mock_args())
        # The SAME routed session served both executions (keep-alive reuse).
        assert len(session.post.call_log) == 2

    async def test_get_session_is_shared_per_loop(self):
        # The per-loop accessor (shared/async_http) caches one ClientSession
        # per running loop; the sync requests-Session singleton is gone.
        a = await shield_mod._get_session()
        b = await shield_mod._get_session()
        assert a is b
        assert isinstance(a, aiohttp.ClientSession)
        await a.close()

    async def test_connect_timeout_classified_distinctly(self):
        udf = _make_udf(scoring='topk')
        session = _routed_session([(ENDPOINT, aiohttp.ClientConnectorError(MagicMock(), asyncio.TimeoutError()))])
        with patch('udfs.shield._get_session', new=_session_getter(session)):
            result = await udf.async_execute(MagicMock(), _mock_args())
        assert result is None

    @pytest.mark.parametrize('scoring', ['topk', 'exact'])
    async def test_wrapped_connect_timeout_classified_as_connect_timeout(self, scoring):
        udf = _make_udf(scoring=scoring)
        wrapped = aiohttp.ClientConnectionError('wrapped')
        wrapped.__cause__ = asyncio.TimeoutError()
        route = TOKENIZE_URL if scoring == 'exact' else ENDPOINT
        session = _routed_session([(route, wrapped)])
        before_connect = _count(
            'osprey_shield_inference_outcomes_total',
            {'outcome': 'connect_timeout'},
        )
        before_connection = _count(
            'osprey_shield_inference_outcomes_total',
            {'outcome': 'connection_error'},
        )
        with patch('udfs.shield._get_session', new=_session_getter(session)):
            assert await udf.async_execute(MagicMock(), _mock_args()) is None
        assert (
            _count(
                'osprey_shield_inference_outcomes_total',
                {'outcome': 'connect_timeout'},
            )
            == before_connect + 1
        )
        assert (
            _count(
                'osprey_shield_inference_outcomes_total',
                {'outcome': 'connection_error'},
            )
            == before_connection
        )

    async def test_args_discovered_exception_explicit_cause_finds_connect_timeout(self):
        inner = RuntimeError('inner')
        inner.__cause__ = asyncio.TimeoutError()
        root = aiohttp.ClientConnectionError(inner)
        assert shield_mod._contains_connect_timeout(root) is True

    async def test_wide_cyclic_exception_graph_finds_connect_timeout(self):
        root = aiohttp.ClientConnectionError(*[RuntimeError(str(i)) for i in range(80)])
        cause = RuntimeError('cause')
        cause.__cause__ = asyncio.TimeoutError()
        root.__cause__ = cause
        root.__context__ = root  # hostile cycle
        assert shield_mod._contains_connect_timeout(root) is True

    async def test_outcome_labels_timeout_vs_connection(self):
        for exc, outcome in (
            (aiohttp.ClientConnectorError(MagicMock(), asyncio.TimeoutError()), 'connect_timeout'),
            (asyncio.TimeoutError(), 'read_timeout'),
            (aiohttp.ClientConnectionError('ce'), 'connection_error'),
        ):
            udf = _make_udf(scoring='topk')
            session = _routed_session([(ENDPOINT, exc)])
            before = _count('osprey_shield_inference_outcomes_total', {'outcome': outcome})
            with patch('udfs.shield._get_session', new=_session_getter(session)):
                await udf.async_execute(MagicMock(), _mock_args())
            after = _count('osprey_shield_inference_outcomes_total', {'outcome': outcome})
            assert after == before + 1, f'{type(exc).__name__} should map to {outcome}'


# ---------------------------------------------------------------------------
# AC.7 — Circuit breaker
# ---------------------------------------------------------------------------


class TestCircuitBreaker:
    """Breaker unit tests with an injected fake clock — no sleeps, no poking.

    allow_request() returns a generation-scoped permit (int) or None; results
    are reported back with the same permit, and stale permits (from requests
    admitted in an earlier breaker state) must not mutate OPEN/HALF_OPEN.
    """

    def _breaker(self, threshold=3, cooldown=60.0):
        clock = FakeClock()
        return _CircuitBreaker(failure_threshold=threshold, cooldown_seconds=cooldown, clock=clock), clock

    async def test_below_threshold_stays_closed(self):
        cb, _ = self._breaker(threshold=3)
        cb.record_failure(FailureKind.CONNECTION_ERROR, cb.allow_request())
        cb.record_failure(FailureKind.CONNECTION_ERROR, cb.allow_request())
        assert cb.allow_request() is not None

    async def test_opens_at_threshold(self):
        cb, _ = self._breaker(threshold=3)
        for _ in range(3):
            cb.record_failure(FailureKind.CONNECTION_ERROR, cb.allow_request())
        assert cb.allow_request() is None

    async def test_open_refuses_within_cooldown(self):
        cb, clock = self._breaker(threshold=2, cooldown=60.0)
        cb.record_failure(FailureKind.HTTP_5XX, cb.allow_request())
        cb.record_failure(FailureKind.HTTP_5XX, cb.allow_request())
        assert cb.allow_request() is None
        # Still within cooldown -> refused
        clock.advance(30)
        assert cb.allow_request() is None

    async def test_cooldown_elapsed_allows_exactly_one_probe(self):
        cb, clock = self._breaker(threshold=2, cooldown=60.0)
        cb.record_failure(FailureKind.CONNECTION_ERROR, cb.allow_request())
        cb.record_failure(FailureKind.CONNECTION_ERROR, cb.allow_request())
        clock.advance(60.0)
        assert cb.allow_request() is not None  # the single HALF_OPEN probe
        assert cb.allow_request() is None  # concurrent callers fast-fail
        assert cb.allow_request() is None

    async def test_probe_success_closes_and_resets(self):
        cb, clock = self._breaker(threshold=2, cooldown=60.0)
        cb.record_failure(FailureKind.CONNECTION_ERROR, cb.allow_request())
        cb.record_failure(FailureKind.CONNECTION_ERROR, cb.allow_request())
        clock.advance(60.0)
        probe_permit = cb.allow_request()
        assert probe_permit is not None
        cb.record_success(probe_permit)
        assert cb.allow_request() is not None  # closed; counters reset
        # A single new failure does not re-open (streak was reset)
        cb.record_failure(FailureKind.CONNECTION_ERROR, cb.allow_request())
        assert cb.allow_request() is not None

    async def test_probe_failure_reopens_with_restarted_cooldown(self):
        cb, clock = self._breaker(threshold=2, cooldown=60.0)
        cb.record_failure(FailureKind.CONNECTION_ERROR, cb.allow_request())
        cb.record_failure(FailureKind.CONNECTION_ERROR, cb.allow_request())
        clock.advance(60.0)
        probe_permit = cb.allow_request()
        assert probe_permit is not None
        cb.record_failure(FailureKind.READ_TIMEOUT, probe_permit)  # probe fails
        # Cooldown restarted from the failing probe
        clock.advance(59.9)
        assert cb.allow_request() is None
        clock.advance(0.1)
        assert cb.allow_request() is not None

    @pytest.mark.parametrize(
        'kind',
        [
            FailureKind.CONNECTION_ERROR,
            FailureKind.CONNECT_TIMEOUT,
            FailureKind.READ_TIMEOUT,
            FailureKind.HTTP_429,
            FailureKind.HTTP_5XX,
            FailureKind.MALFORMED_RESPONSE,
        ],
    )
    async def test_worthy_kinds_each_count(self, kind):
        cb, _ = self._breaker(threshold=3)
        for _ in range(3):
            cb.record_failure(kind, cb.allow_request())
        assert cb.allow_request() is None

    @pytest.mark.parametrize(
        'kind',
        [
            FailureKind.HTTP_4XX_OTHER,
            FailureKind.UNSUPPORTED_FEATURE,
        ],
    )
    async def test_non_worthy_kinds_never_trip(self, kind):
        cb, _ = self._breaker(threshold=2)
        for _ in range(10):
            cb.record_failure(kind, cb.allow_request())
        assert cb.allow_request() is not None

    async def test_non_worthy_failure_while_probe_in_flight_reopens_breaker(self):
        """Only a validated score closes HALF_OPEN; a deterministic probe
        failure resolves the probe by restarting cooldown."""
        cb, clock = self._breaker(threshold=2, cooldown=60.0)
        cb.record_failure(FailureKind.CONNECTION_ERROR, cb.allow_request())
        cb.record_failure(FailureKind.CONNECTION_ERROR, cb.allow_request())
        clock.advance(60.0)
        probe_permit = cb.allow_request()
        assert probe_permit is not None
        cb.record_failure(FailureKind.HTTP_4XX_OTHER, probe_permit)
        assert cb.allow_request() is None
        clock.advance(59.9)
        assert cb.allow_request() is None
        clock.advance(0.1)
        assert cb.allow_request() is not None

    async def test_stale_closed_success_cannot_close_half_open(self):
        """A result from a request admitted while CLOSED completing during the
        HALF_OPEN probe must not close the breaker (adversarial repro)."""
        cb, clock = self._breaker(threshold=2, cooldown=60.0)
        stale_permit = cb.allow_request()  # admitted while CLOSED
        cb.record_failure(FailureKind.CONNECTION_ERROR, cb.allow_request())
        cb.record_failure(FailureKind.CONNECTION_ERROR, cb.allow_request())
        clock.advance(60.0)
        probe_permit = cb.allow_request()
        assert probe_permit is not None
        cb.record_success(stale_permit)  # stale result lands
        assert cb.allow_request() is None  # still HALF_OPEN — not closed
        # The probe's own failure still reopens with a restarted cooldown
        cb.record_failure(FailureKind.READ_TIMEOUT, probe_permit)
        clock.advance(59.0)
        assert cb.allow_request() is None

    async def test_stale_closed_failure_cannot_extend_cooldown(self):
        cb, clock = self._breaker(threshold=2, cooldown=60.0)
        stale_permit = cb.allow_request()  # admitted while CLOSED
        cb.record_failure(FailureKind.CONNECTION_ERROR, cb.allow_request())
        cb.record_failure(FailureKind.CONNECTION_ERROR, cb.allow_request())
        clock.advance(30.0)
        # Stale failure lands mid-cooldown; must NOT restart the cooldown.
        cb.record_failure(FailureKind.CONNECTION_ERROR, stale_permit)
        clock.advance(30.0)  # exactly 60s since the breaker opened
        assert cb.allow_request() is not None

    async def test_stale_success_while_open_ignored(self):
        cb, clock = self._breaker(threshold=2, cooldown=60.0)
        stale_permit = cb.allow_request()
        cb.record_failure(FailureKind.CONNECTION_ERROR, cb.allow_request())
        cb.record_failure(FailureKind.CONNECTION_ERROR, cb.allow_request())
        cb.record_success(stale_permit)  # stale success while OPEN
        assert cb.allow_request() is None  # still OPEN

    async def test_clock_fault_during_probe_failure_does_not_strand(self):
        """A raising injected clock while resolving a failed HALF_OPEN probe
        must not leave the breaker stranded (cycle-5 adversarial repro: the
        transition aborted mid-mutation and HALF_OPEN never recovered)."""

        class FlakyClock:
            def __init__(self):
                self.now = 1000.0
                self.fault = False

            def __call__(self):
                if self.fault:
                    raise RuntimeError('clock broken')
                return self.now

            def advance(self, s):
                self.now += s

        clock = FlakyClock()
        cb = _CircuitBreaker(failure_threshold=1, cooldown_seconds=60.0, clock=clock)
        cb.record_failure(FailureKind.CONNECTION_ERROR, cb.allow_request())
        clock.advance(60.0)
        probe_permit = cb.allow_request()
        assert probe_permit is not None
        clock.fault = True
        cb.record_failure(FailureKind.READ_TIMEOUT, probe_permit)  # clock faults inside
        clock.fault = False
        # The probe was still resolved: breaker is OPEN, not stranded HALF_OPEN
        assert cb.allow_request() is None
        clock.advance(120.0)
        assert cb.allow_request() is not None  # a new probe is grantable

    async def test_clock_fault_during_abandon_does_not_strand(self):
        class FlakyClock:
            def __init__(self):
                self.now = 1000.0
                self.fault = False

            def __call__(self):
                if self.fault:
                    raise RuntimeError('clock broken')
                return self.now

            def advance(self, s):
                self.now += s

        clock = FlakyClock()
        cb = _CircuitBreaker(failure_threshold=1, cooldown_seconds=60.0, clock=clock)
        cb.record_failure(FailureKind.CONNECTION_ERROR, cb.allow_request())
        clock.advance(60.0)
        probe_permit = cb.allow_request()
        clock.fault = True
        cb.abandon_probe(probe_permit)
        clock.fault = False
        assert cb.allow_request() is None  # re-opened, not stranded
        clock.advance(120.0)
        assert cb.allow_request() is not None

    async def test_synthetic_open_timestamp_requires_full_cooldown_after_recovery(self):
        """Cycle-6 adversarial repro: a clock fault during the CLOSED->OPEN
        trip must not let the next real clock read grant a probe instantly —
        the open time is re-anchored and a full cooldown is enforced."""

        class FlakyClock:
            def __init__(self):
                self.now = 1000.0
                self.fault = False

            def __call__(self):
                if self.fault:
                    raise RuntimeError('clock broken')
                return self.now

            def advance(self, s):
                self.now += s

        clock = FlakyClock()
        cb = _CircuitBreaker(failure_threshold=1, cooldown_seconds=60.0, clock=clock)
        clock.fault = True
        cb.record_failure(FailureKind.CONNECTION_ERROR, cb.allow_request())  # synthetic trip
        clock.fault = False
        # Recovery: admission denied (re-anchored to the real read), NOT granted
        assert cb.allow_request() is None
        clock.advance(59.9)
        assert cb.allow_request() is None
        clock.advance(0.1)
        assert cb.allow_request() is not None

    async def test_persistent_clock_fault_denies_admission(self):
        """While the clock is faulty, an OPEN breaker must deny admission
        rather than serially admitting probes on synthetic timestamps."""

        class FlakyClock:
            def __init__(self):
                self.now = 1000.0
                self.fault = False

            def __call__(self):
                if self.fault:
                    raise RuntimeError('clock broken')
                return self.now

            def advance(self, s):
                self.now += s

        clock = FlakyClock()
        cb = _CircuitBreaker(failure_threshold=1, cooldown_seconds=60.0, clock=clock)
        cb.record_failure(FailureKind.CONNECTION_ERROR, cb.allow_request())
        clock.fault = True
        for _ in range(10):
            assert cb.allow_request() is None
        # A probe resolved under a dead clock re-opens synthetically and still
        # denies admission until a real re-anchor plus a full cooldown.
        clock.fault = False
        clock.advance(60.0)
        permit = cb.allow_request()
        assert permit is not None
        clock.fault = True
        cb.record_failure(FailureKind.READ_TIMEOUT, permit)  # synthetic re-open
        for _ in range(10):
            assert cb.allow_request() is None
        clock.fault = False
        # The first reliable read only re-anchors the synthetic open time.
        assert cb.allow_request() is None
        clock.advance(59.9)
        assert cb.allow_request() is None
        clock.advance(0.1)
        assert cb.allow_request() is not None

    @pytest.mark.parametrize('invalid', [float('nan'), float('inf'), float('-inf'), 'bad'])
    async def test_invalid_clock_values_require_reanchor_and_full_cooldown(self, invalid):
        class RecoveringClock:
            value = invalid

            def __call__(self):
                return self.value

        clock = RecoveringClock()
        cb = _CircuitBreaker(failure_threshold=1, cooldown_seconds=60.0, clock=clock)
        permit = cb.allow_request()
        cb.record_failure(FailureKind.CONNECTION_ERROR, permit)
        assert cb.allow_request() is None
        clock.value = 1000.0
        assert cb.allow_request() is None  # reliable read re-anchors only
        clock.value = 1059.9
        assert cb.allow_request() is None
        clock.value = 1060.0
        assert cb.allow_request() is not None

    async def test_reentrant_logging_handler_cannot_deadlock_breaker_lock(self):
        class ReentrantHandler(logging.Handler):
            def __init__(self, breaker):
                super().__init__()
                self.breaker = breaker

            def emit(self, record):
                self.breaker.allow_request()

        cb, clock = self._breaker(threshold=1, cooldown=60.0)
        permit = cb.allow_request()
        cb.record_failure(FailureKind.CONNECTION_ERROR, permit)
        clock.advance(60.0)
        probe = cb.allow_request()
        handler = ReentrantHandler(cb)
        shield_logger = logging.getLogger('udfs.shield')
        shield_logger.addHandler(handler)
        try:
            cb.record_failure(FailureKind.CONNECTION_ERROR, probe)
        finally:
            shield_logger.removeHandler(handler)
        assert cb.allow_request() is None

    async def test_interleaved_success_resets_counter(self):
        cb, _ = self._breaker(threshold=3)
        cb.record_failure(FailureKind.CONNECTION_ERROR, cb.allow_request())
        cb.record_failure(FailureKind.CONNECTION_ERROR, cb.allow_request())
        cb.record_success(cb.allow_request())
        cb.record_failure(FailureKind.CONNECTION_ERROR, cb.allow_request())
        cb.record_failure(FailureKind.CONNECTION_ERROR, cb.allow_request())
        assert cb.allow_request() is not None  # never reached the threshold

    async def test_stale_results_ignored_after_recovery(self):
        """After HALF_OPEN -> CLOSED recovery, a stale pre-recovery result
        must not reset the new failure streak (adversarial repro)."""
        cb, clock = self._breaker(threshold=2, cooldown=60.0)
        stale_permit = cb.allow_request()  # admitted before the outage
        cb.record_failure(FailureKind.CONNECTION_ERROR, cb.allow_request())
        cb.record_failure(FailureKind.CONNECTION_ERROR, cb.allow_request())
        clock.advance(60.0)
        probe_permit = cb.allow_request()
        cb.record_success(probe_permit)  # recovery; generation advanced
        # New failure starts a fresh streak
        cb.record_failure(FailureKind.CONNECTION_ERROR, cb.allow_request())
        # Stale pre-recovery success landing now must NOT reset the streak
        cb.record_success(stale_permit)
        # A second current failure still trips the breaker — proving the
        # stale success did not reset the count to zero
        cb.record_failure(FailureKind.CONNECTION_ERROR, cb.allow_request())
        assert cb.allow_request() is None

    async def test_stale_failure_after_recovery_not_counted(self):
        cb, clock = self._breaker(threshold=2, cooldown=60.0)
        stale_permit = cb.allow_request()
        cb.record_failure(FailureKind.CONNECTION_ERROR, cb.allow_request())
        cb.record_failure(FailureKind.CONNECTION_ERROR, cb.allow_request())
        clock.advance(60.0)
        cb.record_success(cb.allow_request())  # recovery
        # A stale pre-recovery failure must not count into the new streak
        cb.record_failure(FailureKind.CONNECTION_ERROR, stale_permit)
        assert cb.allow_request() is not None  # not tripped

    async def test_abandoned_probe_reopens_without_counting(self):
        """A cancelled probe re-opens the breaker with a fresh cooldown and
        does not count a failure (cancellation is not endpoint evidence)."""
        cb, clock = self._breaker(threshold=2, cooldown=60.0)
        cb.record_failure(FailureKind.CONNECTION_ERROR, cb.allow_request())
        cb.record_failure(FailureKind.CONNECTION_ERROR, cb.allow_request())
        clock.advance(60.0)
        probe_permit = cb.allow_request()
        assert probe_permit is not None
        cb.abandon_probe(probe_permit)
        assert cb.allow_request() is None  # re-opened
        clock.advance(60.0)
        assert cb.allow_request() is not None  # fresh probe granted after cooldown

    # -- execute-level breaker integration ------------------------------------

    async def test_execute_fast_fails_when_breaker_open(self):
        udf = _make_udf(scoring='topk')
        session = _routed_session([(ENDPOINT, aiohttp.ClientConnectionError('boom'))])
        with patch('udfs.shield._get_session', new=_session_getter(session)):
            for _ in range(_BREAKER_FAILURE_THRESHOLD):
                await udf.async_execute(MagicMock(), _mock_args())
            # Breaker now open: this execute must not touch the session
            calls_before = len(session.post.call_log)
            result = await udf.async_execute(MagicMock(), _mock_args())
        assert result is None
        assert len(session.post.call_log) == calls_before

    async def test_skipped_breaker_open_counter(self):
        udf = _make_udf(scoring='topk')
        session = _routed_session([(ENDPOINT, aiohttp.ClientConnectionError('boom'))])
        before = _count('osprey_shield_evaluations_total', {'outcome': 'skipped_breaker_open'})
        with patch('udfs.shield._get_session', new=_session_getter(session)):
            for _ in range(_BREAKER_FAILURE_THRESHOLD):
                await udf.async_execute(MagicMock(), _mock_args())
            result = await udf.async_execute(MagicMock(), _mock_args())
        assert result is None
        after = _count('osprey_shield_evaluations_total', {'outcome': 'skipped_breaker_open'})
        assert after == before + 1

    async def test_execute_records_success_only_after_validation(self):
        """Malformed HTTP 200 records a breaker failure, never a success."""
        udf = _make_udf()
        mock_breaker = MagicMock()
        session = _exact_session(_resp(200, {'choices': []}))
        with (
            patch('udfs.shield._get_session', new=_session_getter(session)),
            patch.object(shield_mod, '_BREAKER', mock_breaker),
        ):
            result = await udf.async_execute(MagicMock(), _mock_args())
        assert result is None
        mock_breaker.record_success.assert_not_called()
        mock_breaker.record_failure.assert_called_once()
        assert mock_breaker.record_failure.call_args.args[0] is FailureKind.MALFORMED_RESPONSE

    async def test_execute_records_success_on_valid_score(self):
        udf = _make_udf()
        mock_breaker = MagicMock()
        session = _exact_session(_exact_success_resp())
        with (
            patch('udfs.shield._get_session', new=_session_getter(session)),
            patch.object(shield_mod, '_BREAKER', mock_breaker),
        ):
            result = await udf.async_execute(MagicMock(), _mock_args())
        assert result is not None
        mock_breaker.record_success.assert_called_once()
        mock_breaker.record_failure.assert_not_called()

    async def test_execute_4xx_not_counted_toward_breaker(self):
        udf = _make_udf()
        mock_breaker = MagicMock()
        session = _exact_session(_resp(404, {}))
        with (
            patch('udfs.shield._get_session', new=_session_getter(session)),
            patch.object(shield_mod, '_BREAKER', mock_breaker),
        ):
            result = await udf.async_execute(MagicMock(), _mock_args())
        assert result is None
        mock_breaker.record_failure.assert_called_once()
        assert mock_breaker.record_failure.call_args.args[0] is FailureKind.HTTP_4XX_OTHER
        mock_breaker.record_success.assert_not_called()

    async def test_endpoint_down_trips_breaker(self):
        """Exact mode: /tokenize transport failures alone accumulate to OPEN."""
        udf = _make_udf()
        session = _routed_session(
            [
                (TOKENIZE_URL, aiohttp.ClientConnectionError('host down')),
                (ENDPOINT, _exact_success_resp()),
            ]
        )
        with patch('udfs.shield._get_session', new=_session_getter(session)):
            for _ in range(_BREAKER_FAILURE_THRESHOLD):
                assert await udf.async_execute(MagicMock(), _mock_args()) is None
            calls_before = len(session.post.call_log)
            # Breaker open: fast-fail without any HTTP
            assert await udf.async_execute(MagicMock(), _mock_args()) is None
        assert len(session.post.call_log) == calls_before
        # Each unresolved execute aborts after the first ('yes') tokenize
        # failure — the 'no' tokenize is never attempted.
        assert len(_tokenize_calls(session)) == _BREAKER_FAILURE_THRESHOLD
        assert all(c['json']['prompt'] == 'yes' for c in _tokenize_calls(session))

    # ---------------------------------------------------------------------------
    # AC.8 — Observability
    # ---------------------------------------------------------------------------

    async def test_base_exception_during_probe_does_not_strand_breaker(self):
        """A BaseException-style cancellation during a granted
        HALF_OPEN probe propagates but resolves the probe — the breaker
        re-opens instead of stranding in HALF_OPEN forever (adversarial repro)."""
        clock = FakeClock()
        breaker = _CircuitBreaker(failure_threshold=1, cooldown_seconds=60.0, clock=clock)
        udf = _make_udf(scoring='topk')

        class _Cancellation(BaseException):
            pass

        fail_session = _routed_session([(ENDPOINT, aiohttp.ClientConnectionError('boom'))])
        cancel_session = _routed_session([(ENDPOINT, _Cancellation('cancelled'))])

        with patch.object(shield_mod, '_BREAKER', breaker):
            with patch('udfs.shield._get_session', new=_session_getter(fail_session)):
                assert await udf.async_execute(MagicMock(), _mock_args()) is None  # trips (threshold 1)
            clock.advance(60.0)  # cooldown elapsed -> next call is the probe
            with patch('udfs.shield._get_session', new=_session_getter(cancel_session)):
                with pytest.raises(_Cancellation):
                    await udf.async_execute(MagicMock(), _mock_args())
            # Probe resolved: breaker re-opened, not stranded
            assert breaker.allow_request() is None
            clock.advance(60.0)
            assert breaker.allow_request() is not None  # a new probe is granted

    async def test_guard_exception_fails_open_without_breaker_interaction(self):
        """A guard-phase exception (e.g. when_all=None from an engine bug)
        returns None instead of raising (boundary covers the whole execute)."""
        udf = _make_udf()
        args = _mock_args()
        args.when_all = None  # all(None) raises TypeError
        mock_breaker = MagicMock()
        with patch.object(shield_mod, '_BREAKER', mock_breaker):
            result = await udf.async_execute(MagicMock(), args)
        assert result is None
        mock_breaker.record_failure.assert_not_called()
        mock_breaker.record_success.assert_not_called()


class TestObservability:
    def _success_session(self):
        return _exact_session(_exact_success_resp(yes_lp=-0.05, no_lp=-3.65))

    async def test_in_flight_gauge_increments_and_decrements_on_success(self):
        udf = _make_udf()
        seen_during_call = []

        def observing_handler(url, **kwargs):
            seen_during_call.append(REGISTRY.get_sample_value('osprey_shield_inference_in_flight'))
            return _exact_success_resp()

        session = _routed_session(
            [
                (TOKENIZE_URL, _tokenize_handler()),
                (ENDPOINT, observing_handler),
            ]
        )
        with patch('udfs.shield._get_session', new=_session_getter(session)):
            await udf.async_execute(MagicMock(), _mock_args())
        assert seen_during_call == [1]
        assert REGISTRY.get_sample_value('osprey_shield_inference_in_flight') == 0

    async def test_in_flight_decrements_on_transport_exception(self):
        udf = _make_udf(scoring='topk')
        session = _routed_session([(ENDPOINT, aiohttp.ClientConnectionError('boom'))])
        with patch('udfs.shield._get_session', new=_session_getter(session)):
            await udf.async_execute(MagicMock(), _mock_args())
        assert REGISTRY.get_sample_value('osprey_shield_inference_in_flight') == 0

    async def test_in_flight_decrements_on_parse_failure(self):
        udf = _make_udf()
        session = _exact_session(_resp(200, {'choices': []}))
        with patch('udfs.shield._get_session', new=_session_getter(session)):
            await udf.async_execute(MagicMock(), _mock_args())
        assert REGISTRY.get_sample_value('osprey_shield_inference_in_flight') == 0

    async def test_in_flight_high_water_tracks_max_and_is_monotone(self):
        before = REGISTRY.get_sample_value('osprey_shield_inference_in_flight_high_water') or 0
        udf = _make_udf()
        session = self._success_session()
        with patch('udfs.shield._get_session', new=_session_getter(session)):
            await udf.async_execute(MagicMock(), _mock_args())
        after = REGISTRY.get_sample_value('osprey_shield_inference_in_flight_high_water')
        assert after >= 1
        assert after >= before

    async def test_document_chars_observed_once_per_request(self):
        udf = _make_udf()
        document = 'x' * 100
        before = _count('osprey_shield_document_chars_count')
        session = self._success_session()
        with patch('udfs.shield._get_session', new=_session_getter(session)):
            await udf.async_execute(MagicMock(), _mock_args(document=document))
        after = _count('osprey_shield_document_chars_count')
        assert after == before + 1

    async def test_document_chars_not_observed_on_skip(self):
        udf = _make_udf()
        before = _count('osprey_shield_document_chars_count')
        await udf.async_execute(MagicMock(), _mock_args(document=''))
        assert _count('osprey_shield_document_chars_count') == before

    async def test_duration_observed_on_success(self):
        udf = _make_udf()
        before = _count('osprey_shield_inference_duration_seconds_count')
        session = self._success_session()
        with patch('udfs.shield._get_session', new=_session_getter(session)):
            await udf.async_execute(MagicMock(), _mock_args())
        after = _count('osprey_shield_inference_duration_seconds_count')
        assert after == before + 1

    @pytest.mark.parametrize(
        'clock_values',
        [
            [100.0, float('nan')],
            [100.0, 99.0],
            [float('nan')],
        ],
    )
    async def test_invalid_latency_clock_values_are_not_observed(self, clock_values):
        udf = _make_udf(scoring='topk')
        before_count = _count('osprey_shield_inference_duration_seconds_count')
        before_sum = _count('osprey_shield_inference_duration_seconds_sum')
        session = _routed_session(
            [
                (
                    ENDPOINT,
                    _resp(
                        200,
                        _completion(
                            [_lp_entry('yes', -0.1), _lp_entry('no', -5.0)],
                            sampled='yes',
                        ),
                    ),
                )
            ]
        )
        with (
            patch('udfs.shield._get_session', new=_session_getter(session)),
            patch('udfs.shield.time.monotonic', side_effect=clock_values),
        ):
            assert await udf.async_execute(MagicMock(), _mock_args()) is not None
        assert _count('osprey_shield_inference_duration_seconds_count') == before_count
        assert _count('osprey_shield_inference_duration_seconds_sum') == before_sum

    async def test_duration_observed_on_transport_failure(self):
        udf = _make_udf(scoring='topk')
        before = _count('osprey_shield_inference_duration_seconds_count')
        session = _routed_session([(ENDPOINT, aiohttp.ClientConnectionError('boom'))])
        with patch('udfs.shield._get_session', new=_session_getter(session)):
            await udf.async_execute(MagicMock(), _mock_args())
        after = _count('osprey_shield_inference_duration_seconds_count')
        assert after == before + 1

    async def test_score_histogram_uses_approved_bucket_boundaries(self):
        bounds = tuple(
            sample.labels['le']
            for metric in shield_mod.prom_metrics.shield_score.collect()
            for sample in metric.samples
            if sample.name == 'osprey_shield_score_bucket' and sample.labels['le'] != '+Inf'
        )
        assert bounds == (
            '0.05',
            '0.1',
            '0.2',
            '0.3',
            '0.4',
            '0.5',
            '0.6',
            '0.7',
            '0.8',
            '0.85',
            '0.9',
            '0.95',
        )

    async def test_score_histogram_observed_once_on_success(self):
        udf = _make_udf()
        before_count = _count('osprey_shield_score_count')
        before_sum = _count('osprey_shield_score_sum')
        session = self._success_session()  # score = sigmoid(3.6)
        with patch('udfs.shield._get_session', new=_session_getter(session)):
            result = await udf.async_execute(MagicMock(), _mock_args())
        assert result is not None
        assert _count('osprey_shield_score_count') == before_count + 1
        assert _count('osprey_shield_score_sum') == pytest.approx(before_sum + result, abs=1e-9)

    async def test_score_histogram_not_observed_on_failure(self):
        udf = _make_udf()
        before_count = _count('osprey_shield_score_count')
        session = _exact_session(_resp(200, {'choices': []}))
        with patch('udfs.shield._get_session', new=_session_getter(session)):
            await udf.async_execute(MagicMock(), _mock_args())
        assert _count('osprey_shield_score_count') == before_count

    async def test_success_outcome_and_evaluations_counters(self):
        udf = _make_udf()
        before_outcome = _count('osprey_shield_inference_outcomes_total', {'outcome': 'success'})
        before_eval = _count('osprey_shield_evaluations_total', {'outcome': 'score'})
        session = self._success_session()
        with patch('udfs.shield._get_session', new=_session_getter(session)):
            result = await udf.async_execute(MagicMock(), _mock_args())
        assert result is not None
        assert _count('osprey_shield_inference_outcomes_total', {'outcome': 'success'}) == before_outcome + 1
        assert _count('osprey_shield_evaluations_total', {'outcome': 'score'}) == before_eval + 1

    @pytest.mark.parametrize(
        'resp,expected_outcome',
        [
            pytest.param(_resp(200, {'choices': []}), 'malformed_response', id='malformed'),
            pytest.param(_resp(200, json_exc=ValueError('x')), 'invalid_json', id='invalid-json'),
            pytest.param(
                _resp(200, _completion([_lp_entry(NO_KEY, -5.0)])), 'missing_label_logprob', id='missing-label'
            ),
            pytest.param(
                _resp(200, _completion([_lp_entry(YES_KEY, float('inf')), _lp_entry(NO_KEY, -1.0)])),
                'nonfinite_logprob',
                id='nonfinite',
            ),
        ],
    )
    async def test_failure_outcome_labels(self, resp, expected_outcome):
        udf = _make_udf()
        before = _count('osprey_shield_inference_outcomes_total', {'outcome': expected_outcome})
        before_unavailable = _count('osprey_shield_evaluations_total', {'outcome': 'score_unavailable'})
        session = _exact_session(resp)
        with patch('udfs.shield._get_session', new=_session_getter(session)):
            result = await udf.async_execute(MagicMock(), _mock_args())
        assert result is None
        assert _count('osprey_shield_inference_outcomes_total', {'outcome': expected_outcome}) == before + 1
        assert _count('osprey_shield_evaluations_total', {'outcome': 'score_unavailable'}) == before_unavailable + 1

    async def test_exit_gauge_fault_does_not_double_report(self):
        """A raising exit-gauge after a committed success must neither flip
        the result to None nor emit a second terminal outcome (cycle-3 repro)."""
        udf = _make_udf(scoring='topk')
        mock_breaker = MagicMock()
        session = _routed_session(
            [
                (
                    ENDPOINT,
                    _resp(
                        200,
                        _completion(
                            [_lp_entry('yes', -0.1), _lp_entry('no', -5.0)],
                            sampled='yes',
                        ),
                    ),
                )
            ]
        )
        calls = {'n': 0}

        def flaky_set(value):
            calls['n'] += 1
            if calls['n'] == 2:  # first call = enter, second = exit
                raise RuntimeError('gauge down')

        before_malformed = _count('osprey_shield_inference_outcomes_total', {'outcome': 'malformed_response'})
        with (
            patch.object(shield_mod, '_BREAKER', mock_breaker),
            patch('udfs.shield._get_session', new=_session_getter(session)),
            patch.object(shield_mod.prom_metrics.shield_inference_in_flight, 'set', side_effect=flaky_set),
        ):
            result = await udf.async_execute(MagicMock(), _mock_args())
        assert result is not None and result > 0.9  # score preserved
        mock_breaker.record_success.assert_called_once()
        mock_breaker.record_failure.assert_not_called()
        assert _count('osprey_shield_inference_outcomes_total', {'outcome': 'malformed_response'}) == before_malformed
        assert shield_mod._IN_FLIGHT == 0  # counter restored despite gauge fault

    async def test_enter_gauge_cancellation_rolls_back_in_flight(self):
        class Cancellation(BaseException):
            pass

        udf = _make_udf(scoring='topk')
        session = _routed_session(
            [
                (
                    ENDPOINT,
                    _resp(
                        200,
                        _completion(
                            [_lp_entry('yes', -0.1), _lp_entry('no', -5.0)],
                            sampled='yes',
                        ),
                    ),
                )
            ]
        )
        with (
            patch('udfs.shield._get_session', new=_session_getter(session)),
            patch.object(
                shield_mod.prom_metrics.shield_inference_in_flight, 'set', side_effect=Cancellation('cancelled')
            ),
        ):
            with pytest.raises(Cancellation):
                await udf.async_execute(MagicMock(), _mock_args())
        assert shield_mod._IN_FLIGHT == 0
        assert shield_mod._IN_FLIGHT_HIGH_WATER == 0
        assert REGISTRY.get_sample_value('osprey_shield_inference_in_flight') == 0
        assert REGISTRY.get_sample_value('osprey_shield_inference_in_flight_high_water') == 0
        assert _inference_calls(session) == []

    async def test_entry_post_commit_cancellation_rolls_back_once(self):
        class Cancellation(BaseException):
            pass

        token = shield_mod._InFlightToken()
        real_commit = shield_mod._commit_in_flight_entry

        def commit_then_cancel(candidate):
            real_commit(candidate)
            raise Cancellation('after commit')

        with patch.object(shield_mod, '_commit_in_flight_entry', side_effect=commit_then_cancel):
            with pytest.raises(Cancellation):
                shield_mod._enter_in_flight(token)
        assert token.active is False
        assert shield_mod._IN_FLIGHT == 0

    async def test_exit_post_commit_cancellation_does_not_double_decrement(self):
        class Cancellation(BaseException):
            pass

        shield_mod._IN_FLIGHT = 2
        token = shield_mod._InFlightToken()
        token.active = True
        real_consume = shield_mod._consume_in_flight_token

        def consume_then_cancel(candidate, **kwargs):
            real_consume(candidate, **kwargs)
            raise Cancellation('after commit')

        with patch.object(shield_mod, '_consume_in_flight_token', side_effect=consume_then_cancel):
            with pytest.raises(Cancellation):
                shield_mod._exit_in_flight(token)
        assert token.active is False
        assert shield_mod._IN_FLIGHT == 1

    async def test_in_flight_gauge_error_logging_can_reenter_without_deadlock(self):
        class ReentrantHandler(logging.Handler):
            entered = False

            def emit(self, record):
                if not self.entered:
                    self.entered = True
                    token = shield_mod._InFlightToken()
                    shield_mod._enter_in_flight(token)
                    shield_mod._exit_in_flight(token)

        handler = ReentrantHandler()
        shield_logger = logging.getLogger('udfs.shield')
        shield_logger.addHandler(handler)
        try:
            with patch.object(
                shield_mod.prom_metrics.shield_inference_in_flight, 'set', side_effect=RuntimeError('gauge down')
            ):
                token = shield_mod._InFlightToken()
                shield_mod._enter_in_flight(token)
                shield_mod._exit_in_flight(token)
        finally:
            shield_logger.removeHandler(handler)
        assert handler.entered is True
        assert shield_mod._IN_FLIGHT == 0
        assert (
            REGISTRY.get_sample_value(
                'osprey_shield_inference_in_flight_high_water',
            )
            == shield_mod._IN_FLIGHT_HIGH_WATER
        )

    async def test_enter_gauge_fault_does_not_leak_in_flight(self):
        """A raising enter-gauge must not leak the in-flight counter (the
        enclosing try/finally has not started when _enter_in_flight runs)."""
        udf = _make_udf(scoring='topk')
        session = _routed_session(
            [
                (
                    ENDPOINT,
                    _resp(
                        200,
                        _completion(
                            [_lp_entry('yes', -0.1), _lp_entry('no', -5.0)],
                            sampled='yes',
                        ),
                    ),
                )
            ]
        )
        with (
            patch('udfs.shield._get_session', new=_session_getter(session)),
            patch.object(
                shield_mod.prom_metrics.shield_inference_in_flight, 'set', side_effect=RuntimeError('gauge down')
            ),
        ):
            result = await udf.async_execute(MagicMock(), _mock_args())
        assert result is not None
        assert shield_mod._IN_FLIGHT == 0

    async def test_broken_log_handler_never_escapes_execute(self):
        """A raising logging handler must not escape execute() on any path
        (cycle-4 adversarial repro: the boundary logger itself raised)."""

        class _RaisingHandler(logging.Handler):
            def emit(self, record):
                raise RuntimeError('handler emit failed')

        handler = _RaisingHandler()
        shield_logger = logging.getLogger('udfs.shield')
        old_level = shield_logger.level
        shield_logger.addHandler(handler)
        shield_logger.setLevel(logging.DEBUG)  # reach DEBUG-level parser logs
        try:
            # Failure path (touches _fail + boundary-adjacent logging)
            udf = _make_udf(scoring='topk')
            session = _routed_session([(ENDPOINT, aiohttp.ClientConnectionError('boom'))])
            with patch('udfs.shield._get_session', new=_session_getter(session)):
                assert await udf.async_execute(MagicMock(), _mock_args()) is None
            # Success path, exact mode, NON-canonical sampled token — reaches
            # the parser's debug log under a raising handler (cycle-5 repro).
            udf_exact = _make_udf(scoring='exact')
            session2 = _exact_session(_exact_success_resp(sampled='Yes'))
            with patch('udfs.shield._get_session', new=_session_getter(session2)):
                result = await udf_exact.async_execute(MagicMock(), _mock_args())
            assert result is not None and result > 0.9
            # Unexpected-exception path (touches the boundary logger)
            with patch('udfs.shield._get_session', side_effect=RuntimeError('session bug')):
                assert await udf.async_execute(MagicMock(), _mock_args()) is None
        finally:
            shield_logger.removeHandler(handler)
            shield_logger.setLevel(old_level)

    async def test_constructor_does_not_raise_under_broken_log_handler(self):
        """Config-warning logging during construction must not escape either."""

        class _RaisingHandler(logging.Handler):
            def emit(self, record):
                raise RuntimeError('handler emit failed')

        handler = _RaisingHandler()
        shield_logger = logging.getLogger('udfs.shield')
        shield_logger.addHandler(handler)
        try:
            udf = _make_udf(scoring='banana')  # invalid value -> warning path
            assert udf.scoring == 'exact'
            udf2 = _make_udf(read_timeout=0)  # invalid timeout -> warning path
            assert udf2.read_timeout == 10.0
        finally:
            shield_logger.removeHandler(handler)

    async def test_boundary_exception_content_not_logged(self, caplog):
        """An unexpected dependency exception's message/traceback could carry
        endpoint, auth, or document content — only the exception type may be
        logged (cycle-6 repro)."""
        udf = _make_udf(scoring='topk')
        secret_message = 'boom SECRET-DOC-MARKER http://secret-endpoint.example Bearer sk-live-key'
        with patch('udfs.shield._get_session', side_effect=RuntimeError(secret_message)):
            with caplog.at_level('DEBUG', logger='udfs.shield'):
                result = await udf.async_execute(MagicMock(), _mock_args(document='SECRET-DOC-MARKER'))
        assert result is None
        for marker in ('SECRET-DOC-MARKER', 'secret-endpoint', 'sk-live-key'):
            assert marker not in caplog.text
        # The sanitized category (exception type) IS logged
        assert 'RuntimeError' in caplog.text

    async def test_latency_clock_fault_does_not_prevent_request_or_leak_exception(self, caplog):
        """A raising time.monotonic must not stop or misclassify inference,
        and its exception message/traceback must not enter logs."""
        udf = _make_udf(scoring='topk')
        session = _routed_session(
            [
                (
                    ENDPOINT,
                    _resp(
                        200,
                        _completion(
                            [_lp_entry('yes', -0.1), _lp_entry('no', -5.0)],
                            sampled='yes',
                        ),
                    ),
                )
            ]
        )
        before_malformed = _count('osprey_shield_inference_outcomes_total', {'outcome': 'malformed_response'})
        secret_message = 'SECRET-DOC-MARKER http://secret-endpoint.example Bearer sk-live-key'
        with (
            patch('udfs.shield._get_session', new=_session_getter(session)),
            patch('udfs.shield.time.monotonic', side_effect=RuntimeError(secret_message)),
            caplog.at_level('DEBUG', logger='udfs.shield'),
        ):
            result = await udf.async_execute(MagicMock(), _mock_args())
        assert result is not None and result > 0.9
        assert len(session.post.call_log) == 1  # the POST still happened
        assert _count('osprey_shield_inference_outcomes_total', {'outcome': 'malformed_response'}) == before_malformed
        for marker in ('SECRET-DOC-MARKER', 'secret-endpoint', 'sk-live-key'):
            assert marker not in caplog.text

    async def test_no_document_content_in_metrics_or_logs(self, caplog):
        """Skip/failure paths must not leak document text into logs."""
        udf = _make_udf()
        secret = 'SUPER-SECRET-DOCUMENT-CONTENT'
        session = _exact_session(_resp(500, {}))
        with patch('udfs.shield._get_session', new=_session_getter(session)):
            with caplog.at_level('DEBUG', logger='udfs.shield'):
                await udf.async_execute(MagicMock(), _mock_args(document=secret))
        assert secret not in caplog.text

    async def test_metric_failure_during_fail_bookkeeping_does_not_raise(self):
        """A metric raising during failure bookkeeping must neither escape
        execute() nor strand the breaker (adversarial repro)."""
        udf = _make_udf(scoring='topk')
        breaker = shield_mod._CircuitBreaker(failure_threshold=5, cooldown_seconds=60.0)
        session = _routed_session([(ENDPOINT, aiohttp.ClientConnectionError('boom'))])
        with (
            patch.object(shield_mod, '_BREAKER', breaker),
            patch('udfs.shield._get_session', new=_session_getter(session)),
        ):
            with patch.object(
                shield_mod.prom_metrics.shield_inference_outcomes, 'labels', side_effect=RuntimeError('metrics down')
            ):
                result = await udf.async_execute(MagicMock(), _mock_args())
            assert result is None
            # The failure was still recorded on the breaker despite metric failure
            for _ in range(4):
                assert await udf.async_execute(MagicMock(), _mock_args()) is None
        assert breaker.allow_request() is None  # tripped at 5 total

    async def test_metric_failure_after_success_keeps_single_terminal_outcome(self):
        """shield_score.observe raising after record_success must not flip
        the result to None or double-report (adversarial repro)."""
        udf = _make_udf(scoring='topk')
        mock_breaker = MagicMock()
        session = _routed_session(
            [
                (
                    ENDPOINT,
                    _resp(
                        200,
                        _completion(
                            [_lp_entry('yes', -0.1), _lp_entry('no', -5.0)],
                            sampled='yes',
                        ),
                    ),
                )
            ]
        )
        before_malformed = _count('osprey_shield_inference_outcomes_total', {'outcome': 'malformed_response'})
        with (
            patch.object(shield_mod, '_BREAKER', mock_breaker),
            patch('udfs.shield._get_session', new=_session_getter(session)),
            patch.object(shield_mod.prom_metrics.shield_score, 'observe', side_effect=RuntimeError('histogram down')),
        ):
            result = await udf.async_execute(MagicMock(), _mock_args())
        assert result is not None and result > 0.9  # score still returned
        mock_breaker.record_success.assert_called_once()
        mock_breaker.record_failure.assert_not_called()
        assert _count('osprey_shield_inference_outcomes_total', {'outcome': 'malformed_response'}) == before_malformed


async def test_cancellation_abandons_probe_and_propagates(monkeypatch):
    """AC.6: cancelling a mid-flight in-flight evaluation abandons the granted
    HALF_OPEN probe (breaker not stranded) and propagates CancelledError."""

    breaker = shield_mod._CircuitBreaker(failure_threshold=1, cooldown_seconds=60.0)

    class _SlowResponse:
        status = 200

        def raise_for_status(self):
            return None

        async def json(self):
            await asyncio.sleep(10.0)  # far beyond the test's patience
            return {}

    session = _routed_session([(ENDPOINT, _SlowResponse())])
    udf = _make_udf(scoring='topk')
    monkeypatch.setattr(shield_mod, '_BREAKER', breaker)
    # One worthy failure trips the threshold-1 breaker to OPEN; winding the
    # open timestamp back makes the TASK's allow_request transition
    # OPEN -> HALF_OPEN and grant the probe inside async_execute — the
    # realistic cancellation shape.
    breaker.record_failure(shield_mod.FailureKind.CONNECTION_ERROR, breaker.allow_request())
    breaker._opened_at -= breaker.cooldown_seconds

    with patch('udfs.shield._get_session', new=_session_getter(session)):
        task = asyncio.create_task(udf.async_execute(MagicMock(), _mock_args()))
        await asyncio.sleep(0.05)  # let the POST start
        # The POST started => async_execute holds the HALF_OPEN probe permit.
        assert len(session.post.call_log) == 1
        assert breaker._state is shield_mod._BreakerState.HALF_OPEN
        task.cancel()
        with _pytest_raises(asyncio.CancelledError):
            await task

    # The probe was abandoned: the breaker is OPEN again (fresh cooldown), so
    # HALF_OPEN can never strand.
    assert breaker._state is shield_mod._BreakerState.OPEN
    # And the slow endpoint was actually reached exactly once.
    assert len(session.post.call_log) == 1


def _pytest_raises(exc):
    import contextlib

    @contextlib.contextmanager
    def _ctx():
        try:
            yield
        except exc:
            pass

    return _ctx()
