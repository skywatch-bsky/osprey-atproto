"""Tests for the async sentiment inference UDF (issue #45).

The inference endpoint HTTP is faked at the shared-session seam; CAF
side-effects are asserted through a recording execution context. No live
network, no local torch (the endpoint is remote HTTP).
"""

from unittest.mock import MagicMock

import aiohttp
import pytest
import udfs.sentiment as sentiment_mod

SENTIMENT_SCORES = {
    'very_negative': 0.1,
    'negative': 0.2,
    'neutral': 0.4,
    'positive': 0.2,
    'very_positive': 0.1,
}

ENDPOINT = 'http://inference:9/sentiment'


class _FakeResponse:
    def __init__(self, status=200, payload=None):
        self.status = status
        self._payload = payload

    def raise_for_status(self):
        if self.status >= 400:
            raise aiohttp.ClientResponseError(
                request_info=_fake_request_info(), history=(), status=self.status, message='', headers={}
            )

    async def json(self):
        return self._payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _RecordingContext:
    def __init__(self):
        self.features = []

    def add_custom_extracted_features(self, custom_extracted_features):
        self.features.extend(custom_extracted_features)


def _patch_session(monkeypatch, responder):
    calls = []

    class _SessionStub:
        def post(self, url, **kwargs):
            calls.append((url, kwargs))
            return responder(url, kwargs)

    async def _get_session():
        return _SessionStub()

    monkeypatch.setattr(sentiment_mod, 'get_shared_session', _get_session)
    return calls


def _args(**attrs):
    args = MagicMock(spec=sentiment_mod.AnalyzeSentimentArguments)
    args.text = attrs.get('text', 'hello')
    args.when_all = attrs.get('when_all', [True])
    return args


def _udf():
    udf = sentiment_mod.AnalyzeSentiment(MagicMock(), _args())
    udf.analyze_endpoint = ENDPOINT
    return udf


async def test_scores_cafs_and_polarity(monkeypatch):
    _patch_session(monkeypatch, lambda url, kwargs: _FakeResponse(200, SENTIMENT_SCORES))
    udf = _udf()

    ctx = _RecordingContext()
    score = await udf.async_execute(ctx, _args())

    expected = (0.1 * 2.0 + 0.2 * 1.0 + 0.4 * 0.0 + 0.2 * -1.0 + 0.1 * -2.0) / 2.0
    assert score == pytest.approx(expected)
    by_name = {f.feature_name(): f.score for f in ctx.features}
    assert by_name['very_positive_sentiment_score'] == 0.1
    assert by_name['negative_sentiment_score'] == 0.2
    assert len(by_name) == 5


async def test_guards_skip_without_http(monkeypatch):
    def _no_http(url, kwargs):
        raise AssertionError('must not be called')

    _patch_session(monkeypatch, _no_http)
    ctx = _RecordingContext()

    unconfigured = _udf()
    unconfigured.analyze_endpoint = None
    assert await unconfigured.async_execute(ctx, _args()) is None

    assert await _udf().async_execute(ctx, _args(text='')) is None
    assert await _udf().async_execute(ctx, _args(when_all=[True, False])) is None


async def test_http_error_propagates(monkeypatch):
    _patch_session(monkeypatch, lambda url, kwargs: _FakeResponse(500, {}))
    with pytest.raises(aiohttp.ClientResponseError):
        await _udf().async_execute(_RecordingContext(), _args())


async def test_request_has_explicit_timeout(monkeypatch):
    calls = _patch_session(monkeypatch, lambda url, kwargs: _FakeResponse(200, SENTIMENT_SCORES))
    await _udf().async_execute(_RecordingContext(), _args())
    _, kwargs = calls[0]
    assert kwargs['timeout'].total == 10.0


async def test_non_dict_payload_returns_none(monkeypatch):
    _patch_session(monkeypatch, lambda url, kwargs: _FakeResponse(200, ['not', 'a', 'dict']))
    assert await _udf().async_execute(_RecordingContext(), _args()) is None


def _fake_request_info() -> aiohttp.RequestInfo:
    """Typed RequestInfo for raised fake ClientResponseErrors."""
    url = aiohttp.client.URL('http://test.local/x')
    return aiohttp.RequestInfo(url=url, method='GET', headers={'Content-Type': 'application/json'}, real_url=url)
