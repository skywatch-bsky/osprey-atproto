"""Tests for the ``llm`` classifier backend (plan ticket #10, Phase 3).

Ported from ``tests/udfs/test_shield.py`` + ``test_shield_scoring.py``: exact
score math, the byte-exact prompt contract, URL derivation (including the
vLLM ``/tokenize`` regression for plain and reverse-proxied deployments),
label-token resolution (TTL re-validation, grace-window fallback, hard
expiry, retry suppression), fail-open integrity, top-k mode, the HTTP layer,
circuit-breaker transitions, and cancellation. New here: the memo /
single-flight contract at backend level — sibling kinds deliberately get
their own requests (``kind_specific_key``), same-kind siblings share one,
failures are never memoized — and the caller-owned result contract
(``LlmScoreResult`` with outcome/score/duration).

No network: aiohttp sessions are mock objects routed by exact URL at the
``session_getter`` seam; the label-token cache and memo clocks are injected.
"""

import asyncio
import dataclasses
import inspect
import logging
import math
import types
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
import udfs.classifiers.backends.llm as llm_mod
from udfs.classifiers.backends.llm import (
    _SYSTEM_PROMPT,
    _TOKEN_ID_MAX_STALE_SECONDS,
    _TOKEN_ID_TTL_SECONDS,
    LlmBackend,
    LlmScoreResult,
    _build_messages,
    _build_user_message,
    _compute_binary_score,
    _derive_tokenize_url,
)
from udfs.classifiers.breaker import BreakerState, CircuitBreaker, FailureKind
from udfs.classifiers.config import LlmClassifierSpec
from udfs.classifiers.shared_fetch import ScoreMemo, SingleFlight, text_sha256

# ---------------------------------------------------------------------------
# Shared fixtures / helpers (ported from test_shield.py)
# ---------------------------------------------------------------------------

BASE_URL = 'http://shield:8000/v1'
ENDPOINT = 'http://shield:8000/v1/chat/completions'
TOKENIZE_URL = 'http://shield:8000/tokenize'
YES_ID = 13059
NO_ID = 2649

YES_KEY = f'token_id:{YES_ID}'
NO_KEY = f'token_id:{NO_ID}'

INSTRUCT = 'You are a safety moderator reviewing social media posts.'
QUERY_INTOLERANCE = 'Is this promoting hate or discrimination against a protected group?'
QUERY_RAUDE = 'Is this fraudulent or deceptive?'
DOCUMENT = 'Test document'


class FakeClock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def _spec(**overrides) -> LlmClassifierSpec:
    base = dict(
        classifier_id='shield-test',
        base_url=BASE_URL,
        model='mistralai/Shieldstral-1.0-3B',
        instruct=INSTRUCT,
        kinds={'intolerance': QUERY_INTOLERANCE, 'raude': QUERY_RAUDE},
        primary='intolerance',
        api_key_env='OSPREY_TEST_LLM_KEY',
    )
    base.update(overrides)
    return LlmClassifierSpec(**base)


def _session_getter(session):
    async def _get():
        return session

    return _get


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


def _topk_success_resp(yes_lp=-0.1, no_lp=-5.0, sampled='yes'):
    """A topk-mode success body: decoded 'yes'/'no' entries (topk matching
    ignores token_id: keys)."""
    return _resp(
        200,
        _completion(
            [_lp_entry('no', no_lp), _lp_entry('yes', yes_lp)],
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


def _inference_calls(session):
    return [kwargs for url, kwargs in session.post.call_log if url == ENDPOINT]


def _tokenize_calls(session):
    return [kwargs for url, kwargs in session.post.call_log if url == TOKENIZE_URL]


def _make_backend(
    spec=None,
    session=None,
    *,
    scoring=None,
    api_key=None,
    read_timeout=None,
    connect_timeout=None,
    breaker=None,
    memo=None,
    single_flight=None,
    label_tokens='fresh',
    clock=None,
    publish_in_flight=None,
    config_error=False,
):
    """Build an LlmBackend with test seams: mocked config, a routed session,
    and fresh per-instance label-token/memo state unless overridden."""
    if spec is None:
        spec = _spec(scoring=scoring, read_timeout=read_timeout, connect_timeout=connect_timeout)
    config = MagicMock()
    if config_error:
        config.get_optional_str.side_effect = RuntimeError('config backend down')
    else:
        config.get_optional_str.return_value = api_key
    if session is None:
        session = _routed_session([])
    kwargs = dict(
        config_provider=lambda: config,
        session_getter=_session_getter(session),
        breaker=breaker,
        memo=memo,
        single_flight=single_flight,
        clock=clock,
        publish_in_flight=publish_in_flight,
    )
    if label_tokens == 'fresh':
        kwargs['label_tokens'] = llm_mod._LabelTokens(clock=clock) if clock else llm_mod._LabelTokens()
    elif label_tokens is not None:
        kwargs['label_tokens'] = label_tokens
    return LlmBackend(spec, **kwargs)


def _exact_session(completion_handler, **backend_kwargs):
    """Standard exact-mode backend+session: canonical tokenize + a completion.
    Extra keyword arguments forward to :func:`_make_backend`."""
    session = _routed_session(
        [
            (TOKENIZE_URL, _tokenize_handler()),
            (ENDPOINT, completion_handler),
        ]
    )
    backend = _make_backend(session=session, **backend_kwargs)
    return backend, session


@pytest.fixture(autouse=True)
def _isolate_module_state(monkeypatch):
    """Swap the process-global label-token cache for a fresh instance so an
    earlier test's resolution can never leak into later tests. Every other
    piece of state (breaker, memo, single-flight, capability warning) is
    per-backend-instance in the framework."""
    monkeypatch.setattr(llm_mod, '_LABEL_TOKENS', llm_mod._LabelTokens())
    yield


# ---------------------------------------------------------------------------
# Pure score math (ported from test_shield_scoring.py)
# ---------------------------------------------------------------------------


def _sigmoid(diff: float) -> float:
    return 1.0 / (1.0 + math.exp(-diff))


class TestComputeBinaryScore:
    def test_equal_logprobs_0_5(self):
        assert _compute_binary_score(0.0, 0.0) == 0.5
        assert _compute_binary_score(-2.3, -2.3) == 0.5

    def test_yes_favored_exact_value(self):
        assert _compute_binary_score(1.0, 0.0) == pytest.approx(0.7310585786300049, rel=1e-15)
        assert _compute_binary_score(2.0, 0.0) == pytest.approx(0.8807970779778823, rel=1e-15)

    def test_no_favored_exact_value(self):
        assert _compute_binary_score(0.0, 1.0) == pytest.approx(0.2689414213699951, rel=1e-15)
        assert _compute_binary_score(0.0, 2.0) == pytest.approx(0.11920292202211755, rel=1e-15)

    def test_realistic_inference_shaped_values(self):
        assert _compute_binary_score(-0.05, -3.65) == pytest.approx(0.973403006423134, rel=1e-15)
        assert _compute_binary_score(-3.65, -0.05) == pytest.approx(0.02659699357686585, rel=1e-15)

    def test_matches_reference_formula_exactly(self):
        for y in (-8.0, -2.0, -0.5, 0.0, 0.7, 3.0, 12.0):
            for n in (-9.0, -1.0, 0.0, 0.25, 4.0, 15.0):
                assert _compute_binary_score(y, n) == pytest.approx(_sigmoid(y - n), rel=1e-15)

    def test_symmetry(self):
        for y in (-5.0, -1.5, 0.0, 0.9, 2.0, 7.0):
            for n in (-6.0, -0.3, 0.0, 1.1, 3.0, 9.0):
                s = _compute_binary_score(y, n)
                t = _compute_binary_score(n, y)
                assert s + t == pytest.approx(1.0, abs=1e-12)

    def test_monotonicity_sweep(self):
        points = [x * 0.5 for x in range(-20, 21)]
        for n in (-2.0, 0.0, 3.0):
            scores = [_compute_binary_score(y, n) for y in points]
            assert all(a <= b for a, b in zip(scores, scores[1:]))
        for y in (-2.0, 0.0, 3.0):
            scores = [_compute_binary_score(y, n) for n in points]
            assert all(a >= b for a, b in zip(scores, scores[1:]))

    def test_large_positive_diff(self):
        assert _compute_binary_score(0.0, -800.0) == 1.0

    def test_large_negative_diff(self):
        assert _compute_binary_score(-800.0, 0.0) == 0.0

    def test_no_overflow_underflow(self):
        for y, n in ((1000.0, 0.0), (-1000.0, 0.0), (0.0, 1000.0), (0.0, -1000.0)):
            score = _compute_binary_score(y, n)
            assert score is not None
            assert math.isfinite(score)
            assert 0.0 <= score <= 1.0

    def test_nan_input_none(self):
        assert _compute_binary_score(float('nan'), -1.0) is None
        assert _compute_binary_score(-1.0, float('nan')) is None
        assert _compute_binary_score(float('nan'), float('nan')) is None

    def test_inf_input_none(self):
        assert _compute_binary_score(float('inf'), -1.0) is None
        assert _compute_binary_score(-1.0, float('inf')) is None


class TestPromptContract:
    """The Shieldstral 1.0 prompt format, locked byte-for-byte."""

    def test_system_prompt_byte_exact(self):
        assert _SYSTEM_PROMPT == (
            'Judge whether the Document meets the requirements based on the Query '
            'and the Instruction provided. Note that the answer can only be "yes" or "no".'
        )

    def test_user_message_byte_exact(self):
        msg = _build_user_message(INSTRUCT, QUERY_INTOLERANCE, DOCUMENT)
        assert msg == (
            f'<Instruct>: {INSTRUCT}\n'
            '\n'
            f'<Query>: {QUERY_INTOLERANCE}\n'
            '\n'
            f'<Document>: {DOCUMENT}'
        )

    def test_document_last(self):
        msg = _build_user_message(INSTRUCT, QUERY_INTOLERANCE, DOCUMENT)
        last_segment = msg.rsplit('\n\n', 1)[-1]
        assert last_segment == f'<Document>: {DOCUMENT}'

    def test_deterministic(self):
        assert _build_user_message(INSTRUCT, QUERY_INTOLERANCE, DOCUMENT) == _build_user_message(
            INSTRUCT, QUERY_INTOLERANCE, DOCUMENT
        )

    def test_build_messages_structure(self):
        messages = _build_messages(INSTRUCT, QUERY_INTOLERANCE, DOCUMENT)
        assert len(messages) == 2
        assert messages[0]['role'] == 'system'
        assert messages[0]['content'] == _SYSTEM_PROMPT
        assert messages[1]['role'] == 'user'
        assert messages[1]['content'] == _build_user_message(INSTRUCT, QUERY_INTOLERANCE, DOCUMENT)


# ---------------------------------------------------------------------------
# Guards, result contract, inert-by-default
# ---------------------------------------------------------------------------


class TestGuardBehavior:
    async def test_empty_base_url_is_inert(self):
        session = _routed_session([(ENDPOINT, _exact_success_resp())])
        backend = _make_backend(_spec(base_url=''), session=session)
        result = await backend.evaluate(DOCUMENT)
        assert result == LlmScoreResult('skipped_unconfigured')
        assert session.post.call_log == []  # zero I/O

    async def test_unknown_kind_is_skipped(self):
        session = _routed_session([(ENDPOINT, _exact_success_resp())])
        backend = _make_backend(session=session)
        result = await backend.evaluate(DOCUMENT, kind='nope')
        assert result == LlmScoreResult('skipped_invalid_kind')
        assert session.post.call_log == []

    async def test_empty_text_is_skipped(self):
        session = _routed_session([(ENDPOINT, _exact_success_resp())])
        backend = _make_backend(session=session)
        result = await backend.evaluate('')
        assert result == LlmScoreResult('skipped_empty_text')
        assert session.post.call_log == []

    async def test_none_kind_uses_primary_query(self):
        backend, session = _exact_session(_exact_success_resp())
        result = await backend.evaluate(DOCUMENT)
        assert result.score is not None
        payload = _inference_calls(session)[0]['json']
        assert QUERY_INTOLERANCE in payload['messages'][1]['content']
        assert QUERY_RAUDE not in payload['messages'][1]['content']

    async def test_explicit_kind_uses_its_query(self):
        backend, session = _exact_session(_exact_success_resp())
        result = await backend.evaluate(DOCUMENT, kind='raude')
        assert result.score is not None
        payload = _inference_calls(session)[0]['json']
        assert QUERY_RAUDE in payload['messages'][1]['content']

    async def test_result_is_frozen_dataclass(self):
        result = LlmScoreResult('score', 0.5, 0.01)
        with pytest.raises(dataclasses.FrozenInstanceError):
            result.score = 0.9

    async def test_unexpected_guard_failure_fails_open(self):
        """A hostile memo clock must not raise out of evaluate (the ultimate
        fail-open belt)."""
        class ExplodingClock:
            def __call__(self):
                raise RuntimeError('clock down')

        memo = ScoreMemo(clock=ExplodingClock())
        backend = _make_backend(session=None, memo=memo)
        result = await backend.evaluate(DOCUMENT)
        assert result.outcome == 'score_unavailable'
        assert result.score is None


# ---------------------------------------------------------------------------
# Exact-mode request contract (ported)
# ---------------------------------------------------------------------------


class TestExactRequestContract:
    async def test_payload_fields(self):
        backend, session = _exact_session(_exact_success_resp())
        result = await backend.evaluate(DOCUMENT)
        assert result.score is not None
        payload = _inference_calls(session)[0]['json']
        assert payload['model'] == 'mistralai/Shieldstral-1.0-3B'
        assert payload['max_tokens'] == 1
        assert payload['temperature'] == 0.0
        assert payload['logprobs'] is True
        assert payload['logprob_token_ids'] == [YES_ID, NO_ID]
        assert payload['return_tokens_as_token_ids'] is True
        assert payload['top_logprobs'] == 2
        assert len(payload['messages']) == 2
        assert payload['messages'][0]['role'] == 'system'
        assert payload['messages'][1]['role'] == 'user'

    async def test_score_is_exact_binary_normalization(self):
        backend, _ = _exact_session(_exact_success_resp(yes_lp=-0.05, no_lp=-3.65))
        result = await backend.evaluate(DOCUMENT)
        assert result.score == pytest.approx(0.973403006423134, rel=1e-12)

    async def test_no_variant_matching_in_exact_mode(self):
        resp = _resp(
            200,
            _completion([_lp_entry('yes.', -0.1), _lp_entry('no.', -5.0)], sampled='yes.'),
        )
        backend, _ = _exact_session(resp)
        result = await backend.evaluate(DOCUMENT)
        assert result.score is None
        assert result.outcome == 'missing_label_logprob'

    async def test_decoded_text_label_form_accepted(self):
        resp = _resp(
            200,
            _completion([_lp_entry('no', -5.0), _lp_entry('yes', -0.1)], sampled='no'),
        )
        backend, _ = _exact_session(resp)
        result = await backend.evaluate(DOCUMENT)
        assert result.score == pytest.approx(1.0 / (1.0 + math.exp(-4.9)), rel=1e-12)

    async def test_api_key_included_in_headers(self):
        session = _routed_session(
            [
                (TOKENIZE_URL, _tokenize_handler()),
                (ENDPOINT, _exact_success_resp()),
            ]
        )
        backend = _make_backend(session=session, api_key='sk-test-key')
        result = await backend.evaluate(DOCUMENT)
        assert result.score is not None
        headers = _inference_calls(session)[0]['headers']
        assert headers['Authorization'] == 'Bearer sk-test-key'
        assert headers['Content-Type'] == 'application/json'

    async def test_api_key_omitted_when_unset(self):
        backend, session = _exact_session(_exact_success_resp())
        await backend.evaluate(DOCUMENT)
        assert 'Authorization' not in _inference_calls(session)[0]['headers']

    async def test_config_failure_omits_header_and_still_scores(self):
        """A CONFIG outage at construction degrades to "no Authorization
        header" — the classifier keeps working against keyless endpoints."""
        session = _routed_session(
            [
                (TOKENIZE_URL, _tokenize_handler()),
                (ENDPOINT, _exact_success_resp()),
            ]
        )
        backend = _make_backend(session=session, api_key='never-resolved', config_error=True)
        result = await backend.evaluate(DOCUMENT)
        assert result.score is not None
        assert 'Authorization' not in _inference_calls(session)[0]['headers']


# ---------------------------------------------------------------------------
# URL derivation (plan-required regressions)
# ---------------------------------------------------------------------------


class TestUrlDerivation:
    async def test_chat_url_is_base_url_plus_chat_completions(self):
        backend, session = _exact_session(_exact_success_resp())
        await backend.evaluate(DOCUMENT)
        assert [url for url, _ in session.post.call_log].count(ENDPOINT) == 1

    async def test_tokenize_url_is_derived_to_server_root(self):
        """exact mode on a plain ``http://host:8000/v1`` deployment must POST
        /tokenize at the server root — ``base_url + '/tokenize'`` would
        produce /v1/tokenize and break vLLM exact mode."""
        seen_tokenize = []

        def tokenize_spy(url, json=None, **kwargs):
            seen_tokenize.append(url)
            return _tokenize_handler()(url, json=json, **kwargs)

        session = _routed_session(
            [
                (TOKENIZE_URL, tokenize_spy),
                (ENDPOINT, _exact_success_resp()),
            ]
        )
        backend = _make_backend(session=session)
        result = await backend.evaluate(DOCUMENT)
        assert result.score is not None
        assert seen_tokenize == [TOKENIZE_URL, TOKENIZE_URL]  # yes + no
        # And no request ever went to the broken /v1/tokenize path.
        assert all(not url.endswith('/v1/tokenize') for url, _ in session.post.call_log)

    async def test_reverse_proxied_deployment_keeps_prefix(self):
        """A /prefix/v1 reverse-proxy deployment: chat under the prefix,
        tokenize at prefix root (vLLM mounts /tokenize at the server root)."""
        proxied_chat = 'http://host:8000/prefix/v1/chat/completions'
        proxied_tokenize = 'http://host:8000/prefix/tokenize'
        session = _routed_session(
            [
                (proxied_tokenize, _tokenize_handler()),
                (proxied_chat, _exact_success_resp()),
            ]
        )
        backend = _make_backend(_spec(base_url='http://host:8000/prefix/v1'), session=session)
        result = await backend.evaluate(DOCUMENT)
        assert result.score is not None
        urls = [url for url, _ in session.post.call_log]
        assert urls == [proxied_tokenize, proxied_tokenize, proxied_chat]

    async def test_trailing_slash_base_url_normalized(self):
        base = 'http://host:8000/v1/'
        session = _routed_session(
            [
                ('http://host:8000/tokenize', _tokenize_handler()),
                ('http://host:8000/v1/chat/completions', _exact_success_resp()),
            ]
        )
        backend = _make_backend(_spec(base_url=base), session=session)
        result = await backend.evaluate(DOCUMENT)
        assert result.score is not None
        assert all('//' not in url.split('://', 1)[1] for url, _ in session.post.call_log)

    @pytest.mark.parametrize(
        'endpoint,expected',
        [
            ('http://shield:8000/v1/chat/completions', 'http://shield:8000/tokenize'),
            ('http://localhost/v1/chat/completions', 'http://localhost/tokenize'),
            ('http://shield:8000/chat/completions', 'http://shield:8000/tokenize'),
            ('https://api.example.com/v1/chat/completions', 'https://api.example.com/tokenize'),
            ('http://shield:8000/v1/chat/completions/', 'http://shield:8000/tokenize'),
            ('http://shield:8000/v1/chat/completions?tenant=x', 'http://shield:8000/tokenize'),
            ('http://shield:8000/prefix/v1/chat/completions', 'http://shield:8000/prefix/tokenize'),
            ('http://shield:8000/prefix/v1/chat/completions/', 'http://shield:8000/prefix/tokenize'),
            ('http://shield:8000', 'http://shield:8000/tokenize'),
        ],
    )
    def test_tokenize_url_derivation_variants(self, endpoint, expected):
        assert _derive_tokenize_url(endpoint) == expected


# ---------------------------------------------------------------------------
# Label-token resolution (ported from TestLabelTokenResolution)
# ---------------------------------------------------------------------------


class TestLabelTokenResolution:
    async def test_tokenize_payload_includes_add_special_tokens_false(self):
        backend, session = _exact_session(_exact_success_resp())
        await backend.evaluate(DOCUMENT)
        for kwargs in _tokenize_calls(session):
            assert kwargs['json']['add_special_tokens'] is False
            assert kwargs['json']['prompt'] in ('yes', 'no')
            assert kwargs['json']['model'] == 'mistralai/Shieldstral-1.0-3B'

    async def test_tokenize_uses_auth_headers(self):
        session = _routed_session(
            [
                (TOKENIZE_URL, _tokenize_handler()),
                (ENDPOINT, _exact_success_resp()),
            ]
        )
        backend = _make_backend(session=session, api_key='sk-test-key')
        await backend.evaluate(DOCUMENT)
        for kwargs in _tokenize_calls(session):
            assert kwargs['headers']['Authorization'] == 'Bearer sk-test-key'

    async def test_resolve_called_once_per_process(self):
        """Two evaluations (distinct texts, so the memo does not collapse
        them) share one tokenize resolution (2 tokenize POSTs total)."""
        backend, session = _exact_session(_exact_success_resp())
        await backend.evaluate(DOCUMENT)
        await backend.evaluate(DOCUMENT + ' v2')
        assert len(_tokenize_calls(session)) == 2  # 'yes' + 'no', once
        assert len(_inference_calls(session)) == 2

    async def test_token_ids_revalidated_after_ttl(self):
        clock = FakeClock(1000.0)
        tokens = llm_mod._LabelTokens(clock=clock)
        backend, session = _exact_session(_exact_success_resp(), label_tokens=tokens, clock=clock)
        assert (await backend.evaluate(DOCUMENT)).score is not None
        clock.advance(_TOKEN_ID_TTL_SECONDS)
        assert (await backend.evaluate(DOCUMENT)).score is not None
        assert len(_tokenize_calls(session)) == 4  # resolved twice
        assert len(_inference_calls(session)) == 2

    async def test_revalidation_transport_failure_falls_back_to_cached(self):
        clock = FakeClock(1000.0)
        tokens = llm_mod._LabelTokens(clock=clock)
        ok_session = _routed_session(
            [
                (TOKENIZE_URL, _tokenize_handler()),
                (ENDPOINT, _exact_success_resp()),
            ]
        )
        backend = _make_backend(session=ok_session, label_tokens=tokens, clock=clock)
        assert (await backend.evaluate('text one')).score is not None
        degraded = _routed_session(
            [
                (TOKENIZE_URL, aiohttp.ClientConnectionError('down')),
                (ENDPOINT, _exact_success_resp()),
            ]
        )
        backend._session_getter = _session_getter(degraded)
        clock.advance(_TOKEN_ID_TTL_SECONDS)
        # Distinct texts: the memo must not mask the re-validation attempts.
        assert (await backend.evaluate('text two')).score is not None  # fallback
        clock.advance(1.0)  # retry not yet due
        assert (await backend.evaluate('text three')).score is not None
        assert len(_tokenize_calls(degraded)) == 1  # one failed attempt total
        assert len(_inference_calls(degraded)) == 2

    async def test_stale_pair_fails_open_after_max_stale(self):
        clock = FakeClock(1000.0)
        tokens = llm_mod._LabelTokens(clock=clock)
        ok_session = _routed_session(
            [
                (TOKENIZE_URL, _tokenize_handler()),
                (ENDPOINT, _exact_success_resp()),
            ]
        )
        backend = _make_backend(session=ok_session, label_tokens=tokens, clock=clock)
        assert (await backend.evaluate(DOCUMENT)).score is not None
        degraded = _routed_session(
            [
                (TOKENIZE_URL, aiohttp.ClientConnectionError('down')),
                (ENDPOINT, _exact_success_resp()),
            ]
        )
        backend._session_getter = _session_getter(degraded)
        clock.advance(_TOKEN_ID_TTL_SECONDS)
        assert (await backend.evaluate(DOCUMENT)).score is not None
        clock.advance(_TOKEN_ID_TTL_SECONDS)
        assert (await backend.evaluate(DOCUMENT)).score is not None
        assert len(_tokenize_calls(degraded)) == 2  # one attempt per window
        clock.advance(_TOKEN_ID_MAX_STALE_SECONDS)
        result = await backend.evaluate(DOCUMENT)
        assert result.score is None  # no more fallback past the hard bound
        assert len(_inference_calls(degraded)) == 2  # last evaluate never reached inference

    async def test_stale_pair_capability_failure_fails_open_after_max_stale(self):
        clock = FakeClock(1000.0)
        tokens = llm_mod._LabelTokens(clock=clock)
        ok_session = _routed_session(
            [
                (TOKENIZE_URL, _tokenize_handler()),
                (ENDPOINT, _exact_success_resp()),
            ]
        )
        backend = _make_backend(session=ok_session, label_tokens=tokens, clock=clock)
        assert (await backend.evaluate(DOCUMENT)).score is not None
        gone = _routed_session(
            [
                (TOKENIZE_URL, _resp(404, {})),
                (ENDPOINT, _exact_success_resp()),
            ]
        )
        backend._session_getter = _session_getter(gone)
        clock.advance(_TOKEN_ID_MAX_STALE_SECONDS)
        result = await backend.evaluate(DOCUMENT)
        assert result.score is None
        assert result.outcome == 'unsupported_feature'  # fail-open via the capability path

    async def test_successful_revalidation_rearms_the_cache(self):
        clock = FakeClock(1000.0)
        tokens = llm_mod._LabelTokens(clock=clock)
        ok_session = _routed_session(
            [
                (TOKENIZE_URL, _tokenize_handler()),
                (ENDPOINT, _exact_success_resp()),
            ]
        )
        backend = _make_backend(session=ok_session, label_tokens=tokens, clock=clock)
        assert (await backend.evaluate(DOCUMENT)).score is not None
        degraded = _routed_session(
            [
                (TOKENIZE_URL, aiohttp.ClientConnectionError('down')),
                (ENDPOINT, _exact_success_resp()),
            ]
        )
        backend._session_getter = _session_getter(degraded)
        clock.advance(_TOKEN_ID_TTL_SECONDS)
        assert (await backend.evaluate(DOCUMENT)).score is not None  # fallback
        clock.advance(_TOKEN_ID_TTL_SECONDS)
        backend._session_getter = _session_getter(ok_session)
        assert (await backend.evaluate(DOCUMENT)).score is not None  # re-arm succeeded
        assert len(_tokenize_calls(ok_session)) == 4  # initial + re-arming resolution
        clock.advance(_TOKEN_ID_MAX_STALE_SECONDS - _TOKEN_ID_TTL_SECONDS)
        backend._session_getter = _session_getter(degraded)
        assert (await backend.evaluate(DOCUMENT)).score is not None  # still inside grace

    async def test_hard_expired_retries_are_suppressed(self):
        clock = FakeClock(1000.0)
        tokens = llm_mod._LabelTokens(clock=clock)
        ok_session = _routed_session(
            [
                (TOKENIZE_URL, _tokenize_handler()),
                (ENDPOINT, _exact_success_resp()),
            ]
        )
        backend = _make_backend(session=ok_session, label_tokens=tokens, clock=clock)
        assert (await backend.evaluate(DOCUMENT)).score is not None
        gone = _routed_session([(TOKENIZE_URL, _resp(404, {}))])
        backend._session_getter = _session_getter(gone)
        clock.advance(_TOKEN_ID_MAX_STALE_SECONDS)
        assert (await backend.evaluate(DOCUMENT)).score is None  # attempt due: fails open
        assert len(gone.post.call_log) == 1  # exactly one re-validation attempt
        clock.advance(1.0)  # retry not yet due
        result = await backend.evaluate(DOCUMENT + ' v2')
        assert result.score is None
        assert result.outcome == 'unsupported_feature'  # expired_wait: fail open without I/O
        assert len(gone.post.call_log) == 1  # no I/O between windows

    async def test_cache_scoped_per_model(self):
        tokens = llm_mod._LabelTokens()
        session_a = _routed_session(
            [
                (TOKENIZE_URL, _tokenize_handler()),
                (ENDPOINT, _exact_success_resp()),
            ]
        )
        backend_a = _make_backend(session=session_a, label_tokens=tokens)
        session_b = _routed_session(
            [
                (TOKENIZE_URL, _tokenize_handler()),
                (ENDPOINT, _exact_success_resp()),
            ]
        )
        backend_b = _make_backend(_spec(model='other/model'), session=session_b, label_tokens=tokens)
        assert (await backend_a.evaluate(DOCUMENT)).score is not None
        assert (await backend_b.evaluate(DOCUMENT)).score is not None
        assert len(_tokenize_calls(session_a)) == 2
        assert len(_tokenize_calls(session_b)) == 2  # separate cache key: re-resolved
        # A second evaluation on A is served from the cache again.
        assert (await backend_a.evaluate(DOCUMENT)).score is not None
        assert len(_tokenize_calls(session_a)) == 2

    async def test_shared_cache_dedupes_same_endpoint_and_model(self):
        """Two classifiers on the same endpoint+model resolve tokens once."""
        tokens = llm_mod._LabelTokens()
        session = _routed_session(
            [
                (TOKENIZE_URL, _tokenize_handler()),
                (ENDPOINT, _exact_success_resp()),
            ]
        )
        backend_a = _make_backend(session=session, label_tokens=tokens)
        backend_b = _make_backend(session=session, label_tokens=tokens)
        assert (await backend_a.evaluate(DOCUMENT)).score is not None
        assert (await backend_b.evaluate(DOCUMENT)).score is not None
        assert len(_tokenize_calls(session)) == 2  # 'yes' + 'no', once for both
        assert len(_inference_calls(session)) == 2

    async def test_label_resolution_multitoken_fails_open(self):
        gone = _routed_session(
            [
                (TOKENIZE_URL, _tokenize_handler(yes_ids=[1, 2])),
                (ENDPOINT, _exact_success_resp()),
            ]
        )
        backend = _make_backend(session=gone)
        result = await backend.evaluate(DOCUMENT)
        assert result.score is None
        assert result.outcome == 'unsupported_feature'
        assert _inference_calls(gone) == []

    async def test_label_resolution_strings_only_fails_open(self):
        session = _routed_session(
            [
                (TOKENIZE_URL, _tokenize_handler(yes_ids=['yes'])),
                (ENDPOINT, _exact_success_resp()),
            ]
        )
        backend = _make_backend(session=session)
        result = await backend.evaluate(DOCUMENT)
        assert result.score is None
        assert result.outcome == 'unsupported_feature'

    async def test_mixed_token_fields_prefer_explicit_integer_ids(self):
        def handler(url, json=None, **kwargs):
            prompt = (json or {}).get('prompt')
            if prompt == 'yes':
                return _resp(200, {'tokens': ['yes'], 'prompt_token_ids': [YES_ID]})
            if prompt == 'no':
                return _resp(200, {'tokens': ['no'], 'prompt_token_ids': [NO_ID]})
            raise AssertionError(prompt)

        session = _routed_session(
            [
                (TOKENIZE_URL, handler),
                (ENDPOINT, _exact_success_resp()),
            ]
        )
        backend = _make_backend(session=session)
        result = await backend.evaluate(DOCUMENT)
        assert result.score is not None
        assert _inference_calls(session)[0]['json']['logprob_token_ids'] == [YES_ID, NO_ID]

    async def test_conflicting_explicit_token_id_fields_fail_open(self):
        def handler(url, json=None, **kwargs):
            prompt = (json or {}).get('prompt')
            if prompt == 'yes':
                return _resp(200, {'prompt_token_ids': [YES_ID], 'token_ids': [YES_ID + 1]})
            if prompt == 'no':
                return _resp(200, {'prompt_token_ids': [NO_ID], 'token_ids': [NO_ID]})
            raise AssertionError(prompt)

        session = _routed_session(
            [
                (TOKENIZE_URL, handler),
                (ENDPOINT, _exact_success_resp()),
            ]
        )
        backend = _make_backend(session=session)
        result = await backend.evaluate(DOCUMENT)
        assert result.score is None
        assert result.outcome == 'unsupported_feature'

    async def test_equal_token_ids_fail_open(self):
        session = _routed_session(
            [
                (TOKENIZE_URL, _tokenize_handler(yes_ids=[7], no_ids=[7])),
                (ENDPOINT, _exact_success_resp()),
            ]
        )
        backend = _make_backend(session=session)
        result = await backend.evaluate(DOCUMENT)
        assert result.score is None
        assert result.outcome == 'unsupported_feature'

    @pytest.mark.parametrize('bad_ids', [[-1], [2_000_000_000], [1.5], [True]])
    async def test_invalid_token_ids_fail_open(self, bad_ids):
        session = _routed_session(
            [
                (TOKENIZE_URL, _tokenize_handler(yes_ids=bad_ids)),
                (ENDPOINT, _exact_success_resp()),
            ]
        )
        backend = _make_backend(session=session)
        result = await backend.evaluate(DOCUMENT)
        assert result.score is None
        assert result.outcome == 'unsupported_feature'

    async def test_boundary_token_ids_are_valid(self):
        for valid_ids in ([0], [1_000_000_000]):
            yes_key = f'token_id:{valid_ids[0]}'
            completion = _completion([_lp_entry(yes_key, -0.1), _lp_entry(NO_KEY, -5.0)])
            session = _routed_session(
                [
                    (TOKENIZE_URL, _tokenize_handler(yes_ids=valid_ids)),
                    (ENDPOINT, _resp(200, completion)),
                ]
            )
            backend = _make_backend(session=session)
            result = await backend.evaluate(DOCUMENT)
            assert result.score is not None

    async def test_tokenize_unreachable_fails_open_with_transport_outcome(self):
        session = _routed_session(
            [
                (TOKENIZE_URL, aiohttp.ClientConnectionError('down')),
                (ENDPOINT, _exact_success_resp()),
            ]
        )
        backend = _make_backend(session=session)
        result = await backend.evaluate(DOCUMENT)
        assert result.score is None
        assert result.outcome == 'connection_error'
        assert _inference_calls(session) == []

    async def test_tokenize_429_counts_toward_breaker(self):
        breaker = CircuitBreaker(failure_threshold=1, cooldown_seconds=60.0)
        session = _routed_session(
            [
                (TOKENIZE_URL, _resp(429, {})),
                (ENDPOINT, _exact_success_resp()),
            ]
        )
        backend = _make_backend(session=session, breaker=breaker)
        assert (await backend.evaluate(DOCUMENT)).outcome == 'http_429'
        # The breaker tripped on the tokenize transport failure: the next
        # evaluation fast-fails without any I/O.
        result = await backend.evaluate(DOCUMENT)
        assert result.outcome == 'skipped_breaker_open'
        # Only the one tokenize POST happened (no inference, no re-attempts).
        assert [url for url, _ in session.post.call_log] == [TOKENIZE_URL]

    async def test_capability_failure_not_breaker_worthy(self):
        breaker = CircuitBreaker(failure_threshold=1, cooldown_seconds=60.0)
        session = _routed_session(
            [
                (TOKENIZE_URL, _resp(404, {})),
                (ENDPOINT, _exact_success_resp()),
            ]
        )
        backend = _make_backend(session=session, breaker=breaker)
        assert (await backend.evaluate(DOCUMENT)).outcome == 'unsupported_feature'
        # The capability failure did NOT trip the breaker: the next evaluation
        # still issues requests (and fails open the same way). Each evaluation
        # aborts after the 'yes' tokenize POST returns 404.
        result = await backend.evaluate(DOCUMENT)
        assert result.outcome == 'unsupported_feature'
        assert len(session.post.call_log) == 2  # one aborted tokenize per evaluate

    async def test_pre_admitted_tokenize_waiter_is_revoked_after_breaker_opens(self):
        """A permit granted before an outage must not issue tokenize I/O after
        the breaker opens: begin_request revalidation revokes it."""
        breaker = CircuitBreaker(failure_threshold=1, cooldown_seconds=60.0)
        bystander = breaker.allow_request()
        original_begin = breaker.begin_request

        def open_before_start(candidate):
            breaker.record_failure(FailureKind.CONNECTION_ERROR, bystander)
            return original_begin(candidate)

        session = _routed_session(
            [
                (TOKENIZE_URL, _tokenize_handler()),
                (ENDPOINT, _exact_success_resp()),
            ]
        )
        backend = _make_backend(session=session, breaker=breaker)
        with patch.object(breaker, 'begin_request', side_effect=open_before_start):
            result = await backend.evaluate(DOCUMENT)
        assert result.outcome == 'skipped_breaker_open'
        assert session.post.call_log == []


# ---------------------------------------------------------------------------
# Fail-open integrity (ported from TestFailOpenIntegrity)
# ---------------------------------------------------------------------------


class TestFailOpenIntegrity:
    @pytest.mark.parametrize(
        'body,expected_outcome',
        [
            pytest.param({}, 'malformed_response', id='missing-choices'),
            pytest.param({'choices': []}, 'malformed_response', id='empty-choices'),
            pytest.param(
                {'choices': [{'message': {'content': 'yes'}}]}, 'malformed_response', id='missing-logprobs'
            ),
            pytest.param({'choices': [{'logprobs': {'content': []}}]}, 'malformed_response', id='empty-content'),
            pytest.param(
                {'choices': [{'logprobs': {'content': [{'top_logprobs': []}]}}]},
                'missing_label_logprob',
                id='empty-top-logprobs',
            ),
            pytest.param({'choices': 'not-a-list'}, 'malformed_response', id='choices-not-a-list'),
            pytest.param({'unexpected': 'shape'}, 'malformed_response', id='unexpected-shape'),
        ],
    )
    async def test_malformed_bodies_fail_open(self, body, expected_outcome):
        backend, _ = _exact_session(_resp(200, body))
        result = await backend.evaluate(DOCUMENT)
        assert result.score is None
        assert result.outcome == expected_outcome

    async def test_missing_and_duplicate_label_entries_fail_open(self):
        missing_yes = _resp(200, _completion([_lp_entry(NO_KEY, -5.0)]))
        backend, _ = _exact_session(missing_yes)
        assert (await backend.evaluate(DOCUMENT)).outcome == 'missing_label_logprob'

        duplicate = _resp(
            200,
            _completion([_lp_entry(YES_KEY, -0.1), _lp_entry(YES_KEY, -0.2), _lp_entry(NO_KEY, -5.0)]),
        )
        backend, _ = _exact_session(duplicate)
        assert (await backend.evaluate(DOCUMENT)).outcome == 'malformed_response'

    async def test_nonfinite_logprobs_fail_open(self):
        nan = _resp(200, _completion([_lp_entry(YES_KEY, float('nan')), _lp_entry(NO_KEY, -5.0)]))
        backend, _ = _exact_session(nan)
        assert (await backend.evaluate(DOCUMENT)).outcome == 'nonfinite_logprob'

        inf = _resp(200, _completion([_lp_entry(YES_KEY, -0.1), _lp_entry(NO_KEY, float('-inf'))]))
        backend, _ = _exact_session(inf)
        assert (await backend.evaluate(DOCUMENT)).outcome == 'nonfinite_logprob'

    async def test_invalid_json_fails_open(self):
        backend, _ = _exact_session(_resp(200, json_exc=ValueError('not json')))
        result = await backend.evaluate(DOCUMENT)
        assert result.score is None
        assert result.outcome == 'invalid_json'

    async def test_non_dict_json_fails_open(self):
        backend, _ = _exact_session(_resp(200, json_data=[1, 2, 3]))
        assert (await backend.evaluate(DOCUMENT)).outcome == 'invalid_json'

    @pytest.mark.parametrize(
        'status,outcome',
        [
            (429, 'http_429'),
            (500, 'http_5xx'),
            (503, 'http_5xx'),
            (400, 'http_4xx'),
            (404, 'http_4xx'),
            (307, 'malformed_response'),
        ],
    )
    async def test_http_status_fails_open_with_classified_outcome(self, status, outcome):
        backend, _ = _exact_session(_resp(status, {}))
        result = await backend.evaluate(DOCUMENT)
        assert result.score is None
        assert result.outcome == outcome

    async def test_huge_int_logprob_fails_open(self):
        huge = 10**1000
        exact = _resp(200, _completion([_lp_entry(YES_KEY, huge), _lp_entry(NO_KEY, -5.0)]))
        backend, _ = _exact_session(exact)
        assert (await backend.evaluate(DOCUMENT)).outcome == 'nonfinite_logprob'

    async def test_huge_int_logprob_topk_mode_fails_open(self):
        huge = 10**1000
        topk = _resp(200, _completion([_lp_entry('yes', huge), _lp_entry('no', -5.0)]))
        session = _routed_session([(ENDPOINT, topk)])
        backend = _make_backend(session=session, scoring='topk')
        assert (await backend.evaluate(DOCUMENT)).outcome == 'missing_label_logprob'

    @pytest.mark.parametrize(
        'handler_exc',
        [
            RuntimeError('boom'),
            KeyError('k'),
            OSError('disk'),
            asyncio.CancelledError(),  # covered by the cancellation suite; here it must propagate
        ],
    )
    async def test_never_raises_unexpected_exceptions(self, handler_exc):
        session = _routed_session([(ENDPOINT, handler_exc)])
        backend = _make_backend(session=session, scoring='topk')
        if isinstance(handler_exc, asyncio.CancelledError):
            with pytest.raises(asyncio.CancelledError):
                await backend.evaluate(DOCUMENT)
            return
        result = await backend.evaluate(DOCUMENT)
        assert result.score is None
        assert result.outcome in ('connection_error', 'score_unavailable', 'malformed_response')

    async def test_tokenize_schema_error_fails_open(self):
        session = _routed_session(
            [
                (TOKENIZE_URL, _resp(200, {'nonsense': True})),
                (ENDPOINT, _exact_success_resp()),
            ]
        )
        backend = _make_backend(session=session)
        result = await backend.evaluate(DOCUMENT)
        assert result.score is None
        assert result.outcome == 'unsupported_feature'


# ---------------------------------------------------------------------------
# Top-k mode (ported from TestTopkMode)
# ---------------------------------------------------------------------------


class TestTopkMode:
    def _topk_backend(self, completion):
        session = _routed_session([(ENDPOINT, completion)])
        return _make_backend(session=session, scoring='topk'), session

    async def test_payload_topk(self):
        backend, session = self._topk_backend(_topk_success_resp())
        assert (await backend.evaluate(DOCUMENT)).score is not None
        payload = _inference_calls(session)[0]['json']
        assert payload['top_logprobs'] == 20
        assert 'logprob_token_ids' not in payload
        assert 'return_tokens_as_token_ids' not in payload

    async def test_no_tokenize_call_in_topk_mode(self):
        backend, session = self._topk_backend(_topk_success_resp())
        assert (await backend.evaluate(DOCUMENT)).score is not None
        assert _tokenize_calls(session) == []
        assert len(_inference_calls(session)) == 1

    async def test_both_classes_logsumexp_sigmoid(self):
        # 'yes' and 'yes.' normalize DIFFERENTLY — distinct class entries that
        # aggregate via logsumexp against the single 'no' variant.
        top = [_lp_entry('yes', -0.5), _lp_entry('yes.', -2.0), _lp_entry('no', -3.0)]
        backend, _ = self._topk_backend(_resp(200, _completion(top, sampled='yes')))
        expected = _compute_binary_score(llm_mod._logsumexp([-0.5, -2.0]), llm_mod._logsumexp([-3.0]))
        result = await backend.evaluate(DOCUMENT)
        assert result.score == pytest.approx(expected, rel=1e-12)

    async def test_single_class_present_fails_open(self):
        top = [_lp_entry('yes', -0.5), _lp_entry('other', -6.0)]
        backend, _ = self._topk_backend(_resp(200, _completion(top)))
        result = await backend.evaluate(DOCUMENT)
        assert result.score is None
        assert result.outcome == 'missing_label_logprob'

    async def test_duplicate_class_entries_fail_open(self):
        top = [_lp_entry('yes', -0.5), _lp_entry('yes', -0.6), _lp_entry('no', -3.0)]
        backend, _ = self._topk_backend(_resp(200, _completion(top)))
        result = await backend.evaluate(DOCUMENT)
        assert result.score is None
        assert result.outcome == 'malformed_response'

    async def test_normalized_duplicate_variants_fail_open(self):
        """'yes' and ' Yes' normalize identically — a duplicate spelling is
        hostile (amplification), not two independent variants."""
        top = [_lp_entry('yes', -0.5), _lp_entry(' Yes', -2.0), _lp_entry('no', -3.0), _lp_entry('No', -4.0)]
        backend, _ = self._topk_backend(_resp(200, _completion(top)))
        result = await backend.evaluate(DOCUMENT)
        assert result.score is None
        assert result.outcome == 'malformed_response'

    async def test_whitespace_amplification_repro_fails_open(self):
        """20 repeated yes-equivalent entries against one no would score
        ~0.952 if summed as independent mass — must fail open instead."""
        top = [_lp_entry('yes', -0.1)] * 20 + [_lp_entry('no', -5.0)]
        backend, _ = self._topk_backend(_resp(200, _completion(top)))
        result = await backend.evaluate(DOCUMENT)
        assert result.score is None
        assert result.outcome == 'malformed_response'

    async def test_distinct_surface_variants_aggregate(self):
        """'yes' vs 'yes.' normalize differently — distinct class entries."""
        top = [_lp_entry('yes', -0.5), _lp_entry('yes.', -2.5), _lp_entry('no.', -3.0)]
        backend, _ = self._topk_backend(_resp(200, _completion(top)))
        expected = _compute_binary_score(llm_mod._logsumexp([-0.5, -2.5]), llm_mod._logsumexp([-3.0]))
        result = await backend.evaluate(DOCUMENT)
        assert result.score == pytest.approx(expected, rel=1e-12)

    async def test_mode_semantics_differ_on_variants(self):
        """The same response scores differently in exact vs topk mode: exact
        matches only the canonical token ids; topk aggregates variants."""
        top = [_lp_entry('yes.', -0.1), _lp_entry(NO_KEY, -5.0), _lp_entry(YES_KEY, -0.1)]
        exact_backend, _ = _exact_session(_resp(200, _completion(top)))
        assert (await exact_backend.evaluate(DOCUMENT)).score == pytest.approx(
            _compute_binary_score(-0.1, -5.0), rel=1e-12
        )
        # Topk on a variant-bearing decoded body: 'yes.' aggregates with 'yes'.
        topk_top = [_lp_entry('yes.', -0.1), _lp_entry('no', -5.0), _lp_entry('yes', -2.0)]
        topk_backend, _ = self._topk_backend(_resp(200, _completion(topk_top)))
        expected_topk = _compute_binary_score(llm_mod._logsumexp([-0.1, -2.0]), llm_mod._logsumexp([-5.0]))
        assert (await topk_backend.evaluate(DOCUMENT)).score == pytest.approx(expected_topk, rel=1e-12)

    async def test_invalid_scoring_value_falls_back_to_exact(self):
        backend = _make_backend(session=_routed_session([]), scoring='bogus')
        assert backend.scoring == 'exact'


# ---------------------------------------------------------------------------
# HTTP layer + timeout degradation (ported from TestHttpLayer)
# ---------------------------------------------------------------------------


class TestHttpLayer:
    async def test_timeout_sent_on_all_posts(self):
        backend, session = _exact_session(_exact_success_resp())
        await backend.evaluate(DOCUMENT)
        for _, kwargs in session.post.call_log:
            assert kwargs['timeout'].total == 10.0

    async def test_read_timeout_override(self):
        session = _routed_session([(ENDPOINT, _topk_success_resp())])
        backend = _make_backend(session=session, scoring='topk', read_timeout=20)
        await backend.evaluate(DOCUMENT)
        assert _inference_calls(session)[0]['timeout'].total == 20.0

    async def test_allow_redirects_false_on_all_posts(self):
        backend, session = _exact_session(_exact_success_resp())
        await backend.evaluate(DOCUMENT)
        assert len(session.post.call_log) == 3  # 2 tokenize + 1 inference
        for _, kwargs in session.post.call_log:
            assert kwargs['allow_redirects'] is False

    async def test_redirect_response_fails_open_and_is_not_followed(self):
        session = _routed_session([(ENDPOINT, _resp(307, {}))])
        backend = _make_backend(session=session, scoring='topk')
        result = await backend.evaluate(DOCUMENT)
        assert result.score is None
        assert result.outcome == 'malformed_response'
        assert len(session.post.call_log) == 1  # the redirect was not followed

    async def test_invalid_read_timeout_falls_back(self):
        for bad in (0, -5, 'junk', float('nan'), 60, 120, 10**1000, float('inf')):
            backend = _make_backend(session=_routed_session([]), read_timeout=bad)
            assert backend.read_timeout == 10.0

    async def test_invalid_connect_timeout_falls_back(self):
        for bad in (-5, float('nan'), 'junk', 60, 120, 10**1000):
            backend = _make_backend(session=_routed_session([]), connect_timeout=bad)
            assert backend.connect_timeout == 2.0

    async def test_timeouts_at_or_past_the_class_budget_warn(self, caplog):
        """A >= 60 s operator budget would let the ClassifierScore UDF's
        60 s backstop override this backend's own fail-open classification,
        so each timeout degrades to its default WITH a warning."""
        with caplog.at_level(logging.WARNING, logger='udfs.classifiers.backends.llm'):
            backend = _make_backend(session=_routed_session([]), read_timeout=60)
            assert backend.read_timeout == 10.0
            assert 'read_timeout' in caplog.text
            backend = _make_backend(session=_routed_session([]), connect_timeout=61.5)
            assert backend.connect_timeout == 2.0
            assert 'connect_timeout' in caplog.text

    async def test_timeouts_just_under_the_class_budget_are_kept(self):
        backend = _make_backend(session=_routed_session([]), read_timeout=59.9, connect_timeout=59.5)
        assert backend.read_timeout == 59.9
        assert backend.connect_timeout == 59.5

    async def test_read_and_connect_timeouts_degrade_independently(self):
        # A malformed read_timeout must not drag the connect_timeout with it
        # (and vice versa) — each field degrades on its own.
        backend = _make_backend(session=_routed_session([]), read_timeout=120, connect_timeout=5)
        assert backend.read_timeout == 10.0  # degraded to default
        assert backend.connect_timeout == 5.0  # kept, not contaminated

        backend = _make_backend(session=_routed_session([]), read_timeout=5, connect_timeout=120)
        assert backend.read_timeout == 5.0  # kept
        assert backend.connect_timeout == 2.0  # degraded to default, clamped to read

    async def test_class_budget_read_timeout_enforces_default_on_the_wire(self):
        session = _routed_session([(ENDPOINT, _topk_success_resp())])
        backend = _make_backend(session=session, scoring='topk', read_timeout=120)
        await backend.evaluate(DOCUMENT)
        # The request carries the degraded default, never the >= 60 budget.
        assert _inference_calls(session)[0]['timeout'].total == 10.0

    async def test_connect_timeout_clamped_to_read(self):
        backend = _make_backend(session=_routed_session([]), connect_timeout=50.0, read_timeout=10)
        assert backend.connect_timeout == 10.0

    async def test_single_post_no_retry(self):
        session = _routed_session([(ENDPOINT, aiohttp.ClientConnectionError('boom'))])
        backend = _make_backend(session=session, scoring='topk')
        result = await backend.evaluate(DOCUMENT)
        assert result.score is None
        assert result.outcome == 'connection_error'
        assert len(session.post.call_log) == 1

    async def test_connect_timeout_classified_distinctly(self):
        session = _routed_session(
            [(ENDPOINT, aiohttp.ClientConnectorError(MagicMock(), asyncio.TimeoutError()))]
        )
        backend = _make_backend(session=session, scoring='topk')
        result = await backend.evaluate(DOCUMENT)
        assert result.outcome == 'connect_timeout'

    async def test_plain_timeout_classified_as_read_timeout(self):
        session = _routed_session([(ENDPOINT, asyncio.TimeoutError())])
        backend = _make_backend(session=session, scoring='topk')
        assert (await backend.evaluate(DOCUMENT)).outcome == 'read_timeout'

    async def test_session_reused_across_evaluations(self):
        session = _routed_session([(ENDPOINT, _topk_success_resp())])
        backend = _make_backend(session=session, scoring='topk')
        await backend.evaluate(DOCUMENT)
        await backend.evaluate(DOCUMENT)  # memo hit — no new POST
        assert len(session.post.call_log) == 1
        # A different text forces a second POST through the SAME session.
        await backend.evaluate(DOCUMENT + ' v2')
        assert len(session.post.call_log) == 2


# ---------------------------------------------------------------------------
# Memo + single-flight contract (Phase 3 requirement)
# ---------------------------------------------------------------------------


class TestMemoAndSingleFlight:
    async def test_second_identical_evaluation_is_memoized(self):
        backend, session = _exact_session(_exact_success_resp())
        first = await backend.evaluate(DOCUMENT)
        second = await backend.evaluate(DOCUMENT)
        assert len(_inference_calls(session)) == 1  # one request, two answers
        assert second.score == first.score
        assert second.outcome == 'score'

    async def test_sibling_kinds_deliberately_get_their_own_requests(self):
        """The llm contract: each kind is its own question. Two kinds on the
        same text produce two requests with deliberately different answers."""
        responses = {
            QUERY_INTOLERANCE: _exact_success_resp(yes_lp=-0.05, no_lp=-3.65),  # ~0.97
            QUERY_RAUDE: _exact_success_resp(yes_lp=-3.65, no_lp=-0.05),  # ~0.03
        }

        def completion(url, json=None, **kwargs):
            query = json['messages'][1]['content'].split('<Query>: ')[1].split('\n')[0]
            return responses[query]

        session = _routed_session(
            [
                (TOKENIZE_URL, _tokenize_handler()),
                (ENDPOINT, completion),
            ]
        )
        backend = _make_backend(session=session)
        intolerance = await backend.evaluate(DOCUMENT, kind='intolerance')
        raude = await backend.evaluate(DOCUMENT, kind='raude')
        assert len(_inference_calls(session)) == 2
        assert intolerance.score == pytest.approx(0.973403006423134, rel=1e-9)
        assert raude.score == pytest.approx(0.02659699357686585, rel=1e-9)

    async def test_same_kind_different_text_gets_its_own_request(self):
        backend, session = _exact_session(_exact_success_resp())
        await backend.evaluate(DOCUMENT)
        await backend.evaluate(DOCUMENT + ' v2')
        assert len(_inference_calls(session)) == 2

    async def test_memo_ttl_expiry_triggers_a_fresh_request(self):
        clock = FakeClock(1000.0)
        memo = ScoreMemo(clock=clock)
        backend, session = _exact_session(_exact_success_resp(), clock=clock)
        # Rebuild the single-flight with the injected memo clock.
        backend._memo = memo
        backend._single_flight = SingleFlight(memo=memo, log_name=backend._log_name)
        await backend.evaluate(DOCUMENT)
        clock.advance(31.0)  # past the 30 s memo TTL
        await backend.evaluate(DOCUMENT)
        assert len(_inference_calls(session)) == 2

    async def test_failures_are_never_memoized(self):
        failing = _routed_session([(ENDPOINT, aiohttp.ClientConnectionError('down'))])
        backend = _make_backend(session=failing, scoring='topk')
        assert (await backend.evaluate(DOCUMENT)).outcome == 'connection_error'
        ok = _routed_session([(ENDPOINT, _topk_success_resp())])
        backend._session_getter = _session_getter(ok)
        recovered = await backend.evaluate(DOCUMENT)
        assert recovered.score is not None  # a fresh request was made
        assert len(ok.post.call_log) == 1

    async def test_concurrent_same_kind_siblings_share_one_request(self):
        resp = MagicMock()
        resp.status = 200
        base_json = AsyncMock(return_value=_completion([_lp_entry(YES_KEY, -0.1), _lp_entry(NO_KEY, -5.0)]))

        async def delayed_json():
            await asyncio.sleep(0.05)  # keep the request open so siblings pile up
            return await base_json()

        resp.json = delayed_json
        session = _routed_session(
            [
                (TOKENIZE_URL, _tokenize_handler()),
                (ENDPOINT, resp),
            ]
        )
        backend = _make_backend(session=session)
        results = await asyncio.gather(
            backend.evaluate(DOCUMENT),
            backend.evaluate(DOCUMENT),
            backend.evaluate(DOCUMENT),
        )
        assert len(_inference_calls(session)) == 1  # single-flight collapse
        assert len({r.score for r in results}) == 1
        assert all(r.score is not None for r in results)
        # Exactly ONE sibling carries the fresh duration; memo/future hits do not.
        assert sum(1 for r in results if r.duration is not None) == 1

    async def test_concurrent_different_kind_siblings_get_separate_answers(self):
        def completion(url, json=None, **kwargs):
            query = json['messages'][1]['content'].split('<Query>: ')[1].split('\n')[0]
            if query == QUERY_INTOLERANCE:
                return _exact_success_resp(yes_lp=-0.05, no_lp=-3.65)
            return _exact_success_resp(yes_lp=-3.65, no_lp=-0.05)

        session = _routed_session(
            [
                (TOKENIZE_URL, _tokenize_handler()),
                (ENDPOINT, completion),
            ]
        )
        backend = _make_backend(session=session)
        intolerance, raude = await asyncio.gather(
            backend.evaluate(DOCUMENT, kind='intolerance'),
            backend.evaluate(DOCUMENT, kind='raude'),
        )
        assert len(_inference_calls(session)) == 2
        assert intolerance.score > 0.9
        assert raude.score < 0.1

    async def test_cancelled_sibling_does_not_break_the_owner(self):
        resp = MagicMock()
        resp.status = 200

        async def delayed_json():
            await asyncio.sleep(0.2)
            return _completion([_lp_entry('yes', -0.1), _lp_entry('no', -5.0)])

        resp.json = delayed_json
        session = _routed_session(
            [
                (TOKENIZE_URL, _tokenize_handler()),
                (ENDPOINT, resp),
            ]
        )
        backend = _make_backend(session=session, scoring='topk')
        owner = asyncio.create_task(backend.evaluate(DOCUMENT))
        await asyncio.sleep(0.02)  # owner registered the in-flight future
        sibling = asyncio.create_task(backend.evaluate(DOCUMENT))
        await asyncio.sleep(0.02)  # sibling awaiting the shared future
        sibling.cancel()
        with pytest.raises(asyncio.CancelledError):
            await sibling
        score = (await owner).score
        assert score is not None
        assert len(_inference_calls(session)) == 1
        # A later sibling is served from the memo the owner populated.
        assert (await backend.evaluate(DOCUMENT)).score == score

    async def test_memo_keys_never_carry_raw_text(self):
        backend, _ = _exact_session(_exact_success_resp())
        await backend.evaluate(DOCUMENT)
        sha = text_sha256(DOCUMENT)
        for key in backend._memo._entries:
            assert key == ('shield-test', 'intolerance', sha)
            assert DOCUMENT not in key

    async def test_memo_isolated_between_classifiers(self):
        """Even sharing one memo object, different classifier ids never
        collide (the key carries the classifier id)."""
        memo = ScoreMemo()
        flight = SingleFlight(memo=memo)
        session_a = _routed_session(
            [
                (TOKENIZE_URL, _tokenize_handler()),
                (ENDPOINT, _exact_success_resp()),
            ]
        )
        backend_a = _make_backend(session=session_a)
        backend_b = _make_backend(_spec(classifier_id='other-shield'), session=session_a)
        # Force the SHARED memo/flight and label-token cache onto both.
        backend_a._memo = memo
        backend_a._single_flight = flight
        backend_b._memo = memo
        backend_b._single_flight = flight
        backend_b._label_tokens = backend_a._label_tokens
        await backend_a.evaluate(DOCUMENT)
        await backend_b.evaluate(DOCUMENT)
        # Two requests: the memo key differs by classifier id.
        assert len(_inference_calls(session_a)) == 2


# ---------------------------------------------------------------------------
# Circuit-breaker interaction (ported from TestCircuitBreaker)
# ---------------------------------------------------------------------------


class TestCircuitBreakerInteraction:
    async def test_fast_fails_when_breaker_open(self):
        breaker = CircuitBreaker(failure_threshold=1, cooldown_seconds=60.0)
        breaker.record_failure(FailureKind.CONNECTION_ERROR, breaker.allow_request())
        session = _routed_session([(ENDPOINT, _exact_success_resp())])
        backend = _make_backend(session=session, breaker=breaker)
        result = await backend.evaluate(DOCUMENT)
        assert result.outcome == 'skipped_breaker_open'
        assert session.post.call_log == []

    async def test_endpoint_down_trips_breaker(self):
        breaker = CircuitBreaker(failure_threshold=2, cooldown_seconds=60.0)
        session = _routed_session([(ENDPOINT, aiohttp.ClientConnectionError('down'))])
        backend = _make_backend(session=session, scoring='topk', breaker=breaker)
        assert (await backend.evaluate('a')).outcome == 'connection_error'
        assert (await backend.evaluate('b')).outcome == 'connection_error'
        assert (await backend.evaluate('c')).outcome == 'skipped_breaker_open'

    async def test_4xx_never_trips_breaker(self):
        breaker = CircuitBreaker(failure_threshold=2, cooldown_seconds=60.0)
        session = _routed_session([(ENDPOINT, _resp(400, {}))])
        backend = _make_backend(session=session, scoring='topk', breaker=breaker)
        for i in range(5):
            assert (await backend.evaluate(f'text {i}')).outcome == 'http_4xx'
        # Still CLOSED after five deterministic capability failures.
        assert breaker.allow_request() is not None

    async def test_success_recorded_only_after_full_validation(self):
        breaker = CircuitBreaker(failure_threshold=1, cooldown_seconds=60.0)
        session = _routed_session([(ENDPOINT, _resp(200, {}))])  # malformed body
        backend = _make_backend(session=session, breaker=breaker)
        assert (await backend.evaluate(DOCUMENT)).outcome == 'malformed_response'
        assert (await backend.evaluate(DOCUMENT)).outcome == 'skipped_breaker_open'

    async def test_probe_success_closes_breaker(self):
        breaker = CircuitBreaker(failure_threshold=1, cooldown_seconds=60.0)
        failing = _routed_session([(ENDPOINT, aiohttp.ClientConnectionError('down'))])
        backend = _make_backend(session=failing, scoring='topk', breaker=breaker)
        assert (await backend.evaluate('a')).outcome == 'connection_error'
        ok = _routed_session([(ENDPOINT, _topk_success_resp())])
        backend._session_getter = _session_getter(ok)
        # Cooldown elapsed -> exactly one probe; its success closes the breaker.
        breaker._opened_at -= breaker.cooldown_seconds
        probe = await backend.evaluate('b')
        assert probe.score is not None
        assert breaker.allow_request() is not None  # CLOSED again

    async def test_stale_permit_revalidated_before_inference_post(self):
        breaker = CircuitBreaker(failure_threshold=1, cooldown_seconds=60.0)
        bystander = breaker.allow_request()
        original_begin = breaker.begin_request

        def open_before_start(candidate):
            breaker.record_failure(FailureKind.CONNECTION_ERROR, bystander)
            return original_begin(candidate)

        session = _routed_session([(ENDPOINT, _exact_success_resp())])
        backend = _make_backend(session=session, scoring='topk', breaker=breaker)
        with patch.object(breaker, 'begin_request', side_effect=open_before_start):
            result = await backend.evaluate(DOCUMENT)
        assert result.outcome == 'skipped_breaker_open'
        assert _inference_calls(session) == []

    async def test_cancellation_abandons_probe_and_propagates(self):
        """Cancelling a mid-flight evaluation abandons the granted HALF_OPEN
        probe (breaker not stranded) and propagates CancelledError."""
        breaker = CircuitBreaker(failure_threshold=1, cooldown_seconds=60.0)

        class SlowResponse:
            status = 200

            async def json(self):
                await asyncio.sleep(10.0)  # far beyond the test's patience
                return {}

        session = _routed_session([(ENDPOINT, SlowResponse())])
        backend = _make_backend(session=session, scoring='topk', breaker=breaker)
        # Trip to OPEN, then wind the open timestamp back so the task's
        # allow_request transitions OPEN -> HALF_OPEN and grants the probe.
        breaker.record_failure(FailureKind.CONNECTION_ERROR, breaker.allow_request())
        breaker._opened_at -= breaker.cooldown_seconds

        task = asyncio.create_task(backend.evaluate(DOCUMENT))
        await asyncio.sleep(0.05)  # let the POST start
        assert len(session.post.call_log) == 1
        assert breaker._state is BreakerState.HALF_OPEN
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        # The probe was abandoned: OPEN again with a fresh cooldown.
        assert breaker._state is BreakerState.OPEN
        assert len(session.post.call_log) == 1  # the slow endpoint was reached once

    async def test_interleaved_success_resets_failure_streak(self):
        breaker = CircuitBreaker(failure_threshold=2, cooldown_seconds=60.0)
        failing = _routed_session([(ENDPOINT, aiohttp.ClientConnectionError('down'))])
        backend = _make_backend(session=failing, scoring='topk', breaker=breaker)
        assert (await backend.evaluate('a')).outcome == 'connection_error'
        ok = _routed_session([(ENDPOINT, _topk_success_resp())])
        backend._session_getter = _session_getter(ok)
        assert (await backend.evaluate('b')).score is not None  # resets the streak
        backend._session_getter = _session_getter(failing)
        assert (await backend.evaluate('c')).outcome == 'connection_error'
        # Streak is only 1: the breaker stays closed.
        assert breaker.allow_request() is not None


# ---------------------------------------------------------------------------
# In-flight accounting + result duration contract
# ---------------------------------------------------------------------------


class TestInFlightAndDuration:
    async def test_in_flight_tracks_enter_exit_and_high_water(self):
        samples = []
        backend, _ = _exact_session(_exact_success_resp(), publish_in_flight=lambda c, h: samples.append((c, h)))
        result = await backend.evaluate(DOCUMENT)
        assert result.score is not None
        current, high = backend._in_flight.snapshot()
        assert (current, high) == (0, 1)
        assert (1, 1) in samples  # entered
        assert (0, 1) in samples  # exited

    async def test_in_flight_decrements_on_transport_failure(self):
        session = _routed_session([(ENDPOINT, aiohttp.ClientConnectionError('down'))])
        backend = _make_backend(session=session, scoring='topk')
        await backend.evaluate(DOCUMENT)
        assert backend._in_flight.snapshot() == (0, 1)

    async def test_in_flight_decrements_on_parse_failure(self):
        backend, session = _exact_session(_resp(200, {}))
        await backend.evaluate(DOCUMENT)
        assert backend._in_flight.snapshot() == (0, 1)

    async def test_publish_fault_never_breakes_scoring(self):
        def exploding_publish(current, high_water):
            raise RuntimeError('gauge registry down')

        backend, _ = _exact_session(_exact_success_resp(), publish_in_flight=exploding_publish)
        result = await backend.evaluate(DOCUMENT)
        assert result.score is not None
        assert backend._in_flight.snapshot() == (0, 1)

    async def test_duration_set_only_on_fresh_success(self):
        backend, session = _exact_session(_exact_success_resp())
        fresh = await backend.evaluate(DOCUMENT)
        assert fresh.duration is not None
        assert fresh.duration >= 0
        memoized = await backend.evaluate(DOCUMENT)
        assert memoized.score == fresh.score
        assert memoized.duration is None  # memo hits never fake latency

    async def test_duration_none_on_failure(self):
        session = _routed_session([(ENDPOINT, aiohttp.ClientConnectionError('down'))])
        backend = _make_backend(session=session, scoring='topk')
        result = await backend.evaluate(DOCUMENT)
        assert result.duration is None

    async def test_latency_clock_fault_does_not_break_success(self, monkeypatch):
        monkeypatch.setattr(llm_mod, '_now', lambda: float('nan'))
        backend, _ = _exact_session(_exact_success_resp())
        result = await backend.evaluate(DOCUMENT)
        assert result.score is not None
        assert result.duration is None


# ---------------------------------------------------------------------------
# Outcome-value contract (what the UDF will publish)
# ---------------------------------------------------------------------------


class TestOutcomeContract:
    @pytest.mark.parametrize(
        'outcome_value',
        [
            'success',
            'connection_error',
            'connect_timeout',
            'read_timeout',
            'http_429',
            'http_5xx',
            'http_4xx',
            'invalid_json',
            'malformed_response',
            'missing_label_logprob',
            'nonfinite_logprob',
            'unsupported_feature',
        ],
    )
    def test_failure_outcomes_come_from_the_breaker_taxonomy(self, outcome_value):
        from udfs.classifiers.breaker import Outcome

        assert Outcome(outcome_value).value == outcome_value

    async def test_score_result_shape(self):
        backend, _ = _exact_session(_exact_success_resp())
        result = await backend.evaluate(DOCUMENT)
        assert isinstance(result, LlmScoreResult)
        assert result.outcome == 'score'
        assert 0.0 <= result.score <= 1.0
        assert isinstance(result.duration, float)
