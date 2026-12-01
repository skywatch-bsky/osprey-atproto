"""Tests for OzoneClient singleton and session initialization."""

from unittest.mock import MagicMock, patch

import pytest
from osprey.worker.lib.config import Config
from services.ozone_client import OzoneClient


@pytest.fixture(autouse=True)
def reset_singleton():
    """Reset OzoneClient singleton before and after each test."""
    OzoneClient._instance = None
    yield
    OzoneClient._instance = None


@pytest.fixture
def mock_config() -> Config:
    """Mock Config object for OzoneClient."""
    config = MagicMock(spec=Config)
    config.get_str = MagicMock(
        side_effect=lambda key, default=None: {
            'OSPREY_BLUESKY_PDS_URL': 'https://bsky.social',
        }.get(key, default)
    )
    return config


def test_ac5_1_singleton_not_poisoned_on_session_failure(mock_config):
    """AC5.1: OzoneClient._instance remains None if OzoneSession.get_instance() raises."""
    with patch('services.ozone_client.OzoneSession') as mock_session_class:
        mock_session_class.get_instance.side_effect = RuntimeError('Session init failed')

        with pytest.raises(RuntimeError, match='Session init failed'):
            OzoneClient.get_instance(mock_config)

        assert OzoneClient._instance is None


def test_ac5_2_retry_after_failed_init(mock_config):
    """AC5.2: After failed init, calling get_instance() again retries session creation."""
    call_count = 0

    def mock_get_instance(config):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            raise RuntimeError('Session init failed')
        # Return a mock session on the second call
        mock_session = MagicMock()
        mock_session.get_did.return_value = 'did:plc:test'
        return mock_session

    with patch('services.ozone_client.OzoneSession') as mock_session_class:
        mock_session_class.get_instance.side_effect = mock_get_instance

        # First call should fail
        with pytest.raises(RuntimeError, match='Session init failed'):
            OzoneClient.get_instance(mock_config)

        # _instance is already None here (AC5.1 guarantees this)
        # Second call should succeed
        client = OzoneClient.get_instance(mock_config)
        assert client is not None
        assert client._session is not None


def test_ac5_3_singleton_caching_after_success(mock_config):
    """AC5.3: After successful init, subsequent get_instance() calls return the same cached instance."""
    mock_session = MagicMock()
    mock_session.get_did.return_value = 'did:plc:test'

    with patch('services.ozone_client.OzoneSession') as mock_session_class:
        mock_session_class.get_instance.return_value = mock_session

        client1 = OzoneClient.get_instance(mock_config)
        client2 = OzoneClient.get_instance(mock_config)

        assert client1 is client2
        # Verify get_instance was called exactly once (singleton caching)
        assert mock_session_class.get_instance.call_count == 1


def test_ac6_1_add_did_to_list_handles_missing_session(mock_config):
    """AC6.1: add_did_to_list() logs error and returns gracefully when _session is None."""
    # Manually create a client with None session (to simulate initialization failure)
    client = OzoneClient.__new__(OzoneClient)
    client._session = None
    client._pds_url = 'https://bsky.social'

    # Should not raise AssertionError, should return gracefully
    with patch('services.ozone_client.logger') as mock_logger:
        client.add_did_to_list('did:plc:test', 'at://list_uri')
        mock_logger.error.assert_called_once_with('Bluesky session not initialized, cannot add DID to list')


# ---------------------------------------------------------------------------
# Pure payload builders (shared by sync + async clients)
# ---------------------------------------------------------------------------

from services.ozone_payloads import (  # noqa: E402
    label_event_payload,
    listitem_record_payload,
    ozone_subject,
    tag_event_payload,
)


def test_ozone_subject_did_vs_at_uri():
    did_subject = ozone_subject('did:plc:abc', None)
    assert did_subject == {'$type': 'com.atproto.admin.defs#repoRef', 'did': 'did:plc:abc'}

    uri_subject = ozone_subject('at://did:plc:abc/app.bsky.feed.post/1', 'bafy')
    assert uri_subject == {
        '$type': 'com.atproto.repo.strongRef',
        'cid': 'bafy',
        'uri': 'at://did:plc:abc/app.bsky.feed.post/1',
    }

    # Unknown scheme: empty subject (both clients then post a payload without
    # subject identity — preserved sync behavior).
    assert ozone_subject('https://example.com', None) == {}


def test_label_event_payload_shape():
    payload = label_event_payload(
        subject=ozone_subject('did:plc:abc', None),
        created_by='did:plc:me',
        label='spam',
        neg=False,
        comment='rule match',
        expiration_in_hours=5,
        action_id=42,
    )
    assert payload['event']['$type'] == 'tools.ozone.moderation.defs#modEventLabel'
    assert payload['event']['createLabelVals'] == ['spam']
    assert payload['event']['negateLabelVals'] == []
    assert payload['event']['durationInHours'] == 5
    assert payload['modTool'] == {'name': 'osprey', 'meta': {'actionId': '42'}}

    negated = label_event_payload(
        subject=ozone_subject('did:plc:abc', None),
        created_by='did:plc:me',
        label='spam',
        neg=True,
        comment=None,
        expiration_in_hours=None,
        action_id=1,
    )
    assert negated['event']['createLabelVals'] == []
    assert negated['event']['negateLabelVals'] == ['spam']
    assert negated['event']['comment'] == ''
    assert negated['event']['durationInHours'] == 0


def test_tag_event_payload_shape():
    payload = tag_event_payload(
        subject=ozone_subject('did:plc:abc', None),
        created_by='did:plc:me',
        tag='impersonation',
        neg=False,
        comment='c',
    )
    assert payload['event']['$type'] == 'tools.ozone.moderation.defs#modEventTag'
    assert payload['event']['add'] == ['impersonation']
    assert payload['event']['remove'] == []


def test_listitem_record_payload_shape():
    payload = listitem_record_payload(repo_did='did:plc:me', subject_did='did:plc:them', list_uri='at://list')
    assert payload['repo'] == 'did:plc:me'
    assert payload['collection'] == 'app.bsky.graph.listitem'
    assert payload['record'] == {
        'subject': 'did:plc:them',
        'list': 'at://list',
        'createdAt': payload['record']['createdAt'],
    }


# ---------------------------------------------------------------------------
# AsyncOzoneClient (issue #45)
# ---------------------------------------------------------------------------

import asyncio  # noqa: E402

import aiohttp  # noqa: E402


def _fake_request_info() -> aiohttp.RequestInfo:
    """Typed RequestInfo for raised fake ClientResponseErrors."""
    url = aiohttp.client.URL('http://test.local/x')
    return aiohttp.RequestInfo(url=url, method='GET', headers={'Content-Type': 'application/json'}, real_url=url)


import services.ozone_client as ozone_client_mod  # noqa: E402
from services.ozone_client import AsyncOzoneClient  # noqa: E402
from services.ozone_session import AsyncOzoneSession  # noqa: E402

_EMIT_EVENT_PATH = '/xrpc/tools.ozone.moderation.emitEvent'
_CREATE_RECORD_PATH = '/xrpc/com.atproto.repo.createRecord'


class _FakeClientResponse:
    def __init__(self, status=200):
        self.status = status

    def raise_for_status(self):
        if self.status >= 400:
            raise aiohttp.ClientResponseError(
                request_info=_fake_request_info(), history=(), status=self.status, message='', headers={}
            )


def _make_async_client(mock_config, monkeypatch):
    AsyncOzoneSession._instance = None
    session = AsyncOzoneSession(mock_config)
    session._did = 'did:plc:me'
    session._access_jwt = 'access'
    session._last_refresh = __import__('datetime').datetime.now()
    monkeypatch.setattr(AsyncOzoneSession, 'get_instance', classmethod(lambda cls, config: session))
    return AsyncOzoneClient(mock_config)


@pytest.fixture(autouse=True)
def reset_async_client_singleton():
    AsyncOzoneClient._instance = None
    yield
    AsyncOzoneClient._instance = None
    AsyncOzoneSession._instance = None


async def test_async_client_singleton_not_poisoned_on_failure(mock_config, monkeypatch):
    def _boom(config):
        raise RuntimeError('Session init failed')

    monkeypatch.setattr(
        ozone_client_mod.AsyncOzoneSession, 'get_instance', classmethod(lambda cls, config: _boom(config))
    )
    with pytest.raises(RuntimeError, match='Session init failed'):
        AsyncOzoneClient.get_instance(mock_config)
    assert AsyncOzoneClient._instance is None


async def test_async_client_add_or_remove_label_posts_builder_payload(mock_config, monkeypatch):
    client = _make_async_client(mock_config, monkeypatch)
    posted = []

    class _RecordingSession:
        async def post(self, url, **kwargs):
            posted.append((url, kwargs))
            return _FakeClientResponse(200)

    async def _get_session():
        return _RecordingSession()

    monkeypatch.setattr(ozone_client_mod, 'get_shared_session', _get_session)

    await client.add_or_remove_label(
        action_id=7, entity_id='did:plc:target', label='spam', neg=False, comment='c', cid=None
    )

    url, kwargs = posted[0]
    assert url.endswith(_EMIT_EVENT_PATH)
    assert kwargs['timeout'].total == 10
    payload = kwargs['json']
    assert payload['createdBy'] == 'did:plc:me'
    assert payload['event']['createLabelVals'] == ['spam']
    assert payload['modTool']['meta']['actionId'] == '7'


async def test_async_client_retries_transient_then_succeeds(mock_config, monkeypatch):
    client = _make_async_client(mock_config, monkeypatch)
    posted = []
    sleeps = []

    class _RecordingSession:
        attempts = 0

        async def post(self, url, **kwargs):
            posted.append(url)
            _RecordingSession.attempts += 1
            if _RecordingSession.attempts < 3:
                raise aiohttp.ClientConnectionError('down')
            return _FakeClientResponse(200)

    async def _get_session():
        return _RecordingSession()

    real_sleep = asyncio.sleep

    async def _fake_sleep(delay, *a, **k):
        sleeps.append(delay)
        await real_sleep(0)

    monkeypatch.setattr(ozone_client_mod, 'get_shared_session', _get_session)
    monkeypatch.setattr(asyncio, 'sleep', _fake_sleep)

    await client.add_or_remove_label(action_id=1, entity_id='did:plc:t', label='x', neg=False)

    assert len(posted) == 3  # initial + 2 retries
    assert sleeps == [0.5, 1.0]  # backoff shape preserved


async def test_async_client_tag_record_subject_carries_cid(mock_config, monkeypatch):
    """AC.3: record-subject tag emitEvent payloads carry the passed cid (valid strongRef)."""
    client = _make_async_client(mock_config, monkeypatch)
    posted = []

    class _RecordingSession:
        async def post(self, url, **kwargs):
            posted.append((url, kwargs))
            return _FakeClientResponse(200)

    async def _get_session():
        return _RecordingSession()

    monkeypatch.setattr(ozone_client_mod, 'get_shared_session', _get_session)

    await client.add_or_remove_tag(
        entity_id='at://did:plc:x/app.bsky.feed.post/1', tag='sw:test', neg=False, comment='c', cid='bafy'
    )

    url, kwargs = posted[0]
    assert url.endswith(_EMIT_EVENT_PATH)
    assert kwargs['json']['subject'] == {
        '$type': 'com.atproto.repo.strongRef',
        'cid': 'bafy',
        'uri': 'at://did:plc:x/app.bsky.feed.post/1',
    }


async def test_async_client_add_did_to_list_uses_create_record(mock_config, monkeypatch):
    client = _make_async_client(mock_config, monkeypatch)
    posted = []

    class _RecordingSession:
        async def post(self, url, **kwargs):
            posted.append((url, kwargs))
            return _FakeClientResponse(200)

    async def _get_session():
        return _RecordingSession()

    monkeypatch.setattr(ozone_client_mod, 'get_shared_session', _get_session)

    await client.add_did_to_list('did:plc:new', 'at://list')
    url, kwargs = posted[0]
    assert url.endswith(_CREATE_RECORD_PATH)
    assert kwargs['json']['record']['subject'] == 'did:plc:new'
    assert kwargs['json']['repo'] == 'did:plc:me'


# ---------------------------------------------------------------------------
# Deferred first-auth ordering (regression for issue #67)
# ---------------------------------------------------------------------------


class _DeferredAuthSession:
    """Fake ``AsyncOzoneSession`` modeling the real deferred-auth contract.

    ``get_did()`` returns None until one of the header getters has been
    awaited — exactly where ``_ensure_authenticated()`` runs on the real
    session, whose constructor deliberately does not authenticate.
    """

    def __init__(self):
        self._did = None
        self.header_getter_calls = 0

    async def get_headers(self):
        self.header_getter_calls += 1
        self._did = 'did:plc:authenticated'
        return {'authorization': 'Bearer test'}

    async def get_headers_with_moderation(self):
        self.header_getter_calls += 1
        self._did = 'did:plc:authenticated'
        return {'authorization': 'Bearer test', 'atproto-proxy': 'did:plc:labeler#atproto_labeler'}

    def get_did(self):
        return self._did


class _CapturingTransport:
    """Recording ``get_shared_session`` double: captures every POST body."""

    def __init__(self):
        self.posts = []

    async def post(self, url, **kwargs):
        self.posts.append((url, kwargs))
        return _FakeClientResponse(200)


def _make_unauthenticated_async_client(mock_config, monkeypatch):
    """AsyncOzoneClient wired to a session that has never authenticated."""
    fake_session = _DeferredAuthSession()
    monkeypatch.setattr(AsyncOzoneSession, 'get_instance', classmethod(lambda cls, config: fake_session))
    return AsyncOzoneClient(mock_config), fake_session


@pytest.mark.parametrize(
    ('method_name', 'call_kwargs', 'identity_key'),
    [
        pytest.param(
            'add_or_remove_label',
            dict(action_id=7, entity_id='did:plc:target', label='sw:spam', neg=False, comment='c'),
            'createdBy',
            id='label',
        ),
        pytest.param(
            'add_or_remove_tag',
            dict(entity_id='did:plc:target', tag='sw:spam', neg=False, comment='c'),
            'createdBy',
            id='tag',
        ),
        pytest.param(
            'add_did_to_list',
            dict(did='did:plc:newcomer', list_uri='at://did:plc:me/app.bsky.graph.list/3'),
            'repo',
            id='list',
        ),
    ],
)
async def test_first_emission_authenticates_before_building_payload(
    mock_config, monkeypatch, method_name, call_kwargs, identity_key
):
    """The deferred first auth must run before the payload is built (issue #67).

    On a fresh worker the first emission used to read ``get_did()`` before any
    header getter had authenticated, sending ``createdBy``/``repo`` as null;
    Ozone rejects that payload with 400 and ``_post_emit_event`` drops the
    event. The fake session reproduces the production contract: no did until
    a header getter triggers authentication.
    """
    client, fake_session = _make_unauthenticated_async_client(mock_config, monkeypatch)
    transport = _CapturingTransport()

    async def _get_session():
        return transport

    monkeypatch.setattr(ozone_client_mod, 'get_shared_session', _get_session)

    await getattr(client, method_name)(**call_kwargs)

    assert fake_session.header_getter_calls == 1
    url, post_kwargs = transport.posts[0]
    payload = post_kwargs['json']
    assert payload[identity_key] is not None
    assert payload[identity_key] == 'did:plc:authenticated'


# ---------------------------------------------------------------------------
# Sync transport + emit-failure surfacing (tag cid, AC.3/AC.4)
# ---------------------------------------------------------------------------

import logging  # noqa: E402
import time  # noqa: E402

import requests  # noqa: E402

_OZONE_SESSION_LOGGER = 'ozone_session'


class _FakeRequestsResponse:
    def __init__(self, status=200):
        self.status = status

    def raise_for_status(self):
        if self.status >= 400:
            raise requests.exceptions.HTTPError(f'{self.status} error', response=MagicMock(status_code=self.status))


def _make_sync_client():
    """Sync OzoneClient with a MagicMock session; tests patch requests.post directly."""
    session = MagicMock()
    session.get_did.return_value = 'did:plc:me'
    session.get_headers_with_moderation.return_value = {'Authorization': 'Bearer test'}
    client = OzoneClient.__new__(OzoneClient)
    client._session = session
    client._pds_url = 'https://bsky.social'
    return client


def test_sync_client_tag_record_subject_carries_cid(monkeypatch):
    """AC.3: sync record-subject tag payload is a valid strongRef carrying the cid."""
    client = _make_sync_client()
    posted = []

    def _fake_post(url, **kwargs):
        posted.append(kwargs)
        return _FakeRequestsResponse(200)

    monkeypatch.setattr(requests, 'post', _fake_post)

    client.add_or_remove_tag(
        entity_id='at://did:plc:x/app.bsky.feed.post/1', tag='sw:test', neg=False, comment='c', cid='bafy'
    )

    assert posted[0]['json']['subject'] == {
        '$type': 'com.atproto.repo.strongRef',
        'cid': 'bafy',
        'uri': 'at://did:plc:x/app.bsky.feed.post/1',
    }


def test_client_tag_did_subject_unchanged(monkeypatch):
    """AC.3: DID subjects stay repoRef with no cid key, even when a cid is passed."""
    client = _make_sync_client()
    posted = []

    def _fake_post(url, **kwargs):
        posted.append(kwargs)
        return _FakeRequestsResponse(200)

    monkeypatch.setattr(requests, 'post', _fake_post)

    client.add_or_remove_tag(
        entity_id='did:plc:target', tag='sw:test', neg=False, comment='c', cid='bafy-ignored-for-dids'
    )

    assert posted[0]['json']['subject'] == {'$type': 'com.atproto.admin.defs#repoRef', 'did': 'did:plc:target'}


@pytest.mark.parametrize('emit_kind', ['label', 'tag'])
@pytest.mark.parametrize('failure', ['4xx', 'transient_exhausted'])
async def test_async_client_emit_failure_raises(mock_config, monkeypatch, caplog, emit_kind, failure):
    """AC.4 (client half): non-retryable 4xx and retry exhaustion both raise out of the async client."""
    client = _make_async_client(mock_config, monkeypatch)
    posted = []

    class _RecordingSession:
        async def post(self, url, **kwargs):
            posted.append(url)
            if failure == '4xx':
                return _FakeClientResponse(400)
            raise aiohttp.ClientConnectionError('down')

    async def _get_session():
        return _RecordingSession()

    real_sleep = asyncio.sleep

    async def _fake_sleep(delay, *a, **k):
        await real_sleep(0)

    monkeypatch.setattr(ozone_client_mod, 'get_shared_session', _get_session)
    if failure == 'transient_exhausted':
        monkeypatch.setattr(asyncio, 'sleep', _fake_sleep)

    if emit_kind == 'label':
        call = client.add_or_remove_label(action_id=1, entity_id='did:plc:t', label='x', neg=False)
    else:
        call = client.add_or_remove_tag(
            entity_id='at://did:plc:x/app.bsky.feed.post/1', tag='sw:test', neg=False, cid='bafy'
        )

    with caplog.at_level(logging.ERROR, logger=_OZONE_SESSION_LOGGER), pytest.raises(Exception) as excinfo:
        await call

    if failure == '4xx':
        assert isinstance(excinfo.value, aiohttp.ClientResponseError)
        assert len(posted) == 1  # non-retryable: single attempt, no client-side log
    else:
        assert isinstance(excinfo.value, aiohttp.ClientConnectionError)
        assert len(posted) == 3  # initial + 2 retries, then exhaustion raises
        exhaustion_logs = [r for r in caplog.records if 'after 3 attempts' in r.getMessage()]
        assert len(exhaustion_logs) == 1


@pytest.mark.parametrize('emit_kind', ['label', 'tag'])
@pytest.mark.parametrize('failure', ['4xx', 'transient_exhausted'])
def test_sync_client_emit_failure_raises(monkeypatch, caplog, emit_kind, failure):
    """AC.4 (client half): non-retryable 4xx and retry exhaustion both raise out of the sync client."""
    client = _make_sync_client()
    posted = []

    def _fake_post(url, **kwargs):
        posted.append(url)
        if failure == '4xx':
            return _FakeRequestsResponse(400)
        raise requests.exceptions.ConnectionError('down')

    monkeypatch.setattr(requests, 'post', _fake_post)
    monkeypatch.setattr(time, 'sleep', lambda *_: None)

    if emit_kind == 'label':

        def call():
            client.add_or_remove_label(action_id=1, entity_id='did:plc:t', label='x', neg=False)

    else:

        def call():
            client.add_or_remove_tag(
                entity_id='at://did:plc:x/app.bsky.feed.post/1', tag='sw:test', neg=False, cid='bafy'
            )

    with caplog.at_level(logging.ERROR, logger=_OZONE_SESSION_LOGGER), pytest.raises(Exception) as excinfo:
        call()

    if failure == '4xx':
        assert isinstance(excinfo.value, requests.exceptions.HTTPError)
        assert len(posted) == 1  # HTTPError is not retried
    else:
        assert isinstance(excinfo.value, requests.exceptions.ConnectionError)
        assert len(posted) == 3  # initial + 2 retries, then exhaustion raises
        exhaustion_logs = [r for r in caplog.records if 'after 3 attempts' in r.getMessage()]
        assert len(exhaustion_logs) == 1
