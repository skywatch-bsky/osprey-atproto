"""Tests for the async toxicity inference UDF (issue #45).

The inference endpoint HTTP is faked at the shared-session seam; CAF
side-effects are asserted through a recording execution context. No live
network, no local torch (the endpoint is remote HTTP).
"""

from unittest.mock import MagicMock

import aiohttp
import pytest
import udfs.toxicity as toxicity_mod

TOXICITY_SCORES = {'toxic': 0.7, 'neutral': 0.3}

ENDPOINT = 'http://inference:9/toxicity'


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


def _args(**attrs):
    args = MagicMock(spec=toxicity_mod.ToxicityScoreArguments)
    args.text = attrs.get('text', 'hello')
    args.when_all = attrs.get('when_all', [True])
    return args


def _udf():
    udf = toxicity_mod.AnalyzeToxicity(MagicMock(), _args())
    udf.analyze_endpoint = ENDPOINT
    return udf


async def test_scores_cafs_and_polarity(monkeypatch):
    calls = []

    def responder(url, kwargs):
        calls.append((url, kwargs))
        return _FakeResponse(200, TOXICITY_SCORES)

    class _SessionStub:
        def post(self, url, **kwargs):
            return responder(url, kwargs)

    async def _get_session():
        return _SessionStub()

    monkeypatch.setattr(toxicity_mod, 'get_shared_session', _get_session)

    ctx = _RecordingContext()
    score = await _udf().async_execute(ctx, _args())

    assert score == pytest.approx(0.3 * 1.0 + 0.7 * -1.0)
    by_name = {f.feature_name(): f.score for f in ctx.features}
    assert by_name['toxicity_toxic_score'] == 0.7
    assert by_name['toxicity_neutral_score'] == 0.3
    _, kwargs = calls[0]
    assert kwargs['json'] == {'text': 'hello'}
    assert kwargs['timeout'].total == 10.0


async def test_guards_skip_without_http(monkeypatch):
    def _no_http(url, kwargs):
        raise AssertionError('must not be called')

    class _SessionStub:
        def post(self, url, **kwargs):
            _no_http(url, kwargs)

    async def _get_session():
        return _SessionStub()

    monkeypatch.setattr(toxicity_mod, 'get_shared_session', _get_session)
    ctx = _RecordingContext()

    unconfigured = _udf()
    unconfigured.analyze_endpoint = None
    assert await unconfigured.async_execute(ctx, _args()) is None

    assert await _udf().async_execute(ctx, _args(text='')) is None
    assert await _udf().async_execute(ctx, _args(when_all=[False])) is None


async def test_http_error_propagates(monkeypatch):
    class _SessionStub:
        def post(self, url, **kwargs):
            return _FakeResponse(400, {})

    async def _get_session():
        return _SessionStub()

    monkeypatch.setattr(toxicity_mod, 'get_shared_session', _get_session)
    with pytest.raises(aiohttp.ClientResponseError):
        await _udf().async_execute(_RecordingContext(), _args())


async def test_loop_responsiveness_under_io(monkeypatch, responsive_runner):
    class _SessionStub:
        def post(self, url, **kwargs):
            return _FakeResponse(200, TOXICITY_SCORES)

    async def _get_session():
        return _SessionStub()

    monkeypatch.setattr(toxicity_mod, 'get_shared_session', _get_session)
    args = _args()
    score = await responsive_runner(_udf().async_execute(_RecordingContext(), args), timeout=1.0)
    assert score is not None


def _fake_request_info() -> aiohttp.RequestInfo:
    """Typed RequestInfo for raised fake ClientResponseErrors."""
    url = aiohttp.client.URL('http://test.local/x')
    return aiohttp.RequestInfo(url=url, method='GET', headers={'Content-Type': 'application/json'}, real_url=url)
