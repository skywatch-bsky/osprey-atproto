"""Tests for the SkywatchPiiScore async UDF (remote PII classifier scorer).

Mirrors tests/udfs/test_toxicity.py: no live network (the endpoint is a
stubbed shared session), every guard is asserted to skip before any HTTP,
and the fail-open contract (failures return ``None`` instead of raising,
mirroring SkywatchHateScore rather than AnalyzeToxicity's propagation) is
asserted through the same recording context shape. The memo/single-flight
layer additionally gets dedicated tests: the operator contract is ONE HTTP
call per post across the three sibling score_kind invocations.
"""

import asyncio
from unittest.mock import MagicMock

import pytest
import udfs.pii_score as pii_mod

PII_SCORES = {'asking_pii': 0.73, 'giving_pii': 0.42, 'off_platform': 0.03}

ENDPOINT = 'http://inference:9/score'
API_KEY = 'test-bearer-token'


class _FakeResponse:
    def __init__(self, status=200, payload=None):
        self.status = status
        self._payload = payload

    async def json(self):
        return self._payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _SessionStub:
    def __init__(self, response_factory):
        self._response_factory = response_factory
        self.calls = []

    def post(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self._response_factory(url, kwargs)


def _args(**attrs):
    args = MagicMock(spec=pii_mod.SkywatchPiiScoreArguments)
    args.text = attrs.get('text', 'hello')
    args.score_kind = attrs.get('score_kind', 'asking')
    args.when_all = attrs.get('when_all', [True])
    return args


def _udf(**attrs):
    udf = pii_mod.SkywatchPiiScore(MagicMock(), _args())
    udf.endpoint = attrs.get('endpoint', ENDPOINT)
    udf.api_key = attrs.get('api_key', API_KEY)
    return udf


@pytest.fixture(autouse=True)
def _clean_memo():
    pii_mod._memo.clear()
    pii_mod._INFLIGHT.clear()
    yield
    pii_mod._memo.clear()
    pii_mod._INFLIGHT.clear()


def _patch_session(monkeypatch, session):
    async def _get_session():
        return session

    monkeypatch.setattr(pii_mod, 'get_shared_session', _get_session)


async def test_returns_selected_kind_and_request_shape(monkeypatch):
    session = _SessionStub(lambda url, kwargs: _FakeResponse(200, PII_SCORES))
    _patch_session(monkeypatch, session)

    score = await _udf().async_execute(MagicMock(), _args(score_kind='giving'))

    assert score == pytest.approx(0.42)
    assert len(session.calls) == 1
    url, kwargs = session.calls[0]
    assert url == ENDPOINT
    assert kwargs['json'] == {'text': 'hello'}
    assert kwargs['headers']['Authorization'] == f'Bearer {API_KEY}'
    assert kwargs['timeout'].total == 10.0


async def test_one_http_call_for_all_three_kinds(monkeypatch):
    """The operator contract: the three sibling invocations share one HTTP call,
    whether the executor schedules them sequentially or concurrently."""
    session = _SessionStub(lambda url, kwargs: _FakeResponse(200, PII_SCORES))
    _patch_session(monkeypatch, session)

    results = await asyncio.gather(
        _udf().async_execute(MagicMock(), _args(score_kind='asking')),
        _udf().async_execute(MagicMock(), _args(score_kind='giving')),
        _udf().async_execute(MagicMock(), _args(score_kind='off_platform')),
    )

    assert [r for r in results] == pytest.approx([0.73, 0.42, 0.03])
    assert len(session.calls) == 1

    # Sequential follow-ups hit the memo, not the network.
    again = await _udf().async_execute(MagicMock(), _args(score_kind='asking'))
    assert again == pytest.approx(0.73)
    assert len(session.calls) == 1


async def test_no_authorization_header_without_api_key(monkeypatch):
    session = _SessionStub(lambda url, kwargs: _FakeResponse(200, PII_SCORES))
    _patch_session(monkeypatch, session)

    await _udf(api_key=None).async_execute(MagicMock(), _args())

    _, kwargs = session.calls[0]
    assert 'Authorization' not in kwargs['headers']


async def test_guards_skip_without_http(monkeypatch):
    def _fail(url, kwargs):
        raise AssertionError('must not be called')

    _patch_session(monkeypatch, _SessionStub(_fail))

    unconfigured = _udf()
    unconfigured.endpoint = None
    assert await unconfigured.async_execute(MagicMock(), _args()) is None

    assert await _udf().async_execute(MagicMock(), _args(text='')) is None
    assert await _udf().async_execute(MagicMock(), _args(when_all=[False])) is None
    assert await _udf().async_execute(MagicMock(), _args(score_kind='nope')) is None


async def test_fetch_scores_returns_none_when_unconfigured(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fail_get_session() -> None:
        pytest.fail('must not acquire a session when unconfigured')

    monkeypatch.setattr(pii_mod, 'get_shared_session', fail_get_session)

    assert await _udf(endpoint=None)._fetch_scores('hello') is None


async def test_http_error_fails_open(monkeypatch):
    """Deviation from AnalyzeToxicity (which propagates ClientResponseError):
    the hate/toxicity post path must stay live while the shadow endpoint is
    unstable, so failures return None."""
    session = _SessionStub(lambda url, kwargs: _FakeResponse(503, {}))
    _patch_session(monkeypatch, session)

    assert await _udf().async_execute(MagicMock(), _args()) is None
    # Failures are never memoized: the sibling invocation retries the HTTP call.
    assert await _udf().async_execute(MagicMock(), _args(score_kind='giving')) is None
    assert len(session.calls) == 2


async def test_invalid_payload_fails_open(monkeypatch):
    for payload in ({}, {'asking_pii': 'high'}, {'asking_pii': 2.0}, {'asking_pii': True}, [0.1, 0.2, 0.3]):
        session = _SessionStub(lambda url, kwargs, p=payload: _FakeResponse(200, p))
        _patch_session(monkeypatch, session)
        assert await _udf().async_execute(MagicMock(), _args()) is None, payload


async def test_loop_responsiveness_under_io(monkeypatch, responsive_runner):
    session = _SessionStub(lambda url, kwargs: _FakeResponse(200, PII_SCORES))
    _patch_session(monkeypatch, session)

    score = await responsive_runner(_udf().async_execute(MagicMock(), _args()), timeout=1.0)
    assert score is not None
