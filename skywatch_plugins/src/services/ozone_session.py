import asyncio
import threading
import time
from datetime import datetime, timedelta
from typing import Mapping, Optional

import aiohttp
import requests
from osprey.worker.lib.backoff import Backoff
from osprey.worker.lib.config import Config
from osprey.worker.lib.osprey_shared.logging import get_logger
from shared.async_http import get_shared_session

logger = get_logger('ozone_session')

_SESSION_TIMEOUT = 10
_RATE_LIMIT_DEFAULT_WAIT = 60.0
_RATE_LIMIT_MIN_WAIT = 1.0
_MAX_REFRESH_RETRIES = 3


def rate_limit_wait_seconds(headers: Mapping[str, str], now: float) -> float:
    """Seconds to wait for a 429, from the ``RateLimit-Reset`` header.

    Missing or malformed header → 60 s default; a reset timestamp in the past
    floors at 1 s. Pure so the sync and async sessions share one parse.
    """
    reset_value = headers.get('RateLimit-Reset')
    if reset_value is None:
        logger.warning(
            f'Rate limited but RateLimit-Reset header missing, defaulting to {_RATE_LIMIT_DEFAULT_WAIT}s wait'
        )
        return _RATE_LIMIT_DEFAULT_WAIT

    try:
        reset_timestamp = float(reset_value)
    except ValueError, TypeError:
        logger.warning(
            f'Rate limited but RateLimit-Reset header malformed: {reset_value!r}, '
            f'defaulting to {_RATE_LIMIT_DEFAULT_WAIT}s wait'
        )
        return _RATE_LIMIT_DEFAULT_WAIT

    wait_seconds = reset_timestamp - now
    if wait_seconds < _RATE_LIMIT_MIN_WAIT:
        return _RATE_LIMIT_MIN_WAIT

    return wait_seconds


class OzoneSession:
    """Auth-token lifecycle for the sync ``OzoneClient``: session creation
    retries indefinitely on 429 and transient failures; refresh retries up to
    three transient failures (429 waits excluded), then falls back to full
    creation.
    """

    _instance: Optional['OzoneSession'] = None
    _init_lock = threading.Lock()

    def __init__(self, config: Config):
        self._session_lock = threading.RLock()
        self._access_jwt: Optional[str] = None
        self._refresh_jwt: Optional[str] = None
        self._did: Optional[str] = None
        self._last_refresh = None
        self._refresh_interval = timedelta(minutes=30)
        self._identifier = config.get_optional_str('OSPREY_BLUESKY_IDENTIFIER')
        self._password = config.get_optional_str('OSPREY_BLUESKY_PASSWORD')
        self._pds_url = config.get_str('OSPREY_BLUESKY_PDS_URL', 'https://bsky.social')
        self._labeler_did = config.get_optional_str('OSPREY_BLUESKY_LABELER_DID')
        if not self._identifier or not self._password:
            raise ValueError(
                'OSPREY_BLUESKY_IDENTIFIER and OSPREY_BLUESKY_PASSWORD must be set in environment variables'
            )
        self._create_session()

    @classmethod
    def get_instance(cls, config: Config) -> 'OzoneSession':
        if cls._instance is None:
            with cls._init_lock:
                if cls._instance is None:
                    cls._instance = cls(config)
        return cls._instance

    def _create_session(self):
        """Create a new session by authenticating against the PDS.

        Retries indefinitely on rate limits (429) and transient errors.
        Raises immediately on non-retryable errors (4xx except 429).
        """
        with self._session_lock:
            backoff = Backoff(min_delay=1.0, max_delay=30.0, jitter=True)

            while True:
                try:
                    response = requests.post(
                        f'{self._pds_url}/xrpc/com.atproto.server.createSession',
                        json={
                            'identifier': self._identifier,
                            'password': self._password,
                        },
                        timeout=_SESSION_TIMEOUT,
                    )

                    if response.status_code == 429:
                        wait_seconds = self._parse_rate_limit_reset(response)
                        remaining = response.headers.get('RateLimit-Remaining')
                        logger.warning(
                            f'Rate limited during session creation, '
                            f'waiting {wait_seconds:.1f}s until reset'
                            f'{f", remaining: {remaining}" if remaining is not None else ""}'
                        )
                        time.sleep(wait_seconds)
                        # Reset transient error backoff — rate limit waiting is a separate
                        # concern, and successful rate limit recovery means the server is healthy
                        backoff.succeed()
                        continue

                    if response.status_code >= 500:
                        delay = backoff.fail()
                        logger.warning(
                            f'Server error {response.status_code} during session creation, '
                            f'retrying in {delay:.1f}s (attempt {backoff.fails})'
                        )
                        time.sleep(delay)
                        continue

                    response.raise_for_status()

                    data = response.json()
                    self._access_jwt = data['accessJwt']
                    self._refresh_jwt = data['refreshJwt']
                    self._did = data['did']
                    self._last_refresh = datetime.now()

                    backoff.succeed()
                    logger.info(f'Bluesky session created for DID: {self._did}')
                    return

                except requests.exceptions.HTTPError:
                    # Non-retryable client error (4xx except 429, which is handled above)
                    logger.error(f'Non-retryable error during session creation: {response.status_code}')
                    raise

                except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
                    delay = backoff.fail()
                    logger.warning(
                        f'Transient error during session creation: {e}, '
                        f'retrying in {delay:.1f}s (attempt {backoff.fails})'
                    )
                    time.sleep(delay)
                    continue

    def _refresh_session(self):
        """Refresh the current session using the refresh token.

        Retries up to 3 times on transient errors with exponential backoff.
        Rate limit (429) waits do not count against the retry budget.
        Falls back to _create_session() on auth errors (401/403) or after
        exhausting transient retries.
        """
        with self._session_lock:
            backoff = Backoff(min_delay=1.0, max_delay=30.0, jitter=True)
            transient_failures = 0

            while transient_failures < _MAX_REFRESH_RETRIES:
                try:
                    response = requests.post(
                        f'{self._pds_url}/xrpc/com.atproto.server.refreshSession',
                        headers={'authorization': f'Bearer {self._refresh_jwt}'},
                        timeout=_SESSION_TIMEOUT,
                    )

                    if response.status_code == 429:
                        # 429 waits don't consume transient retry budget — consistent
                        # with _create_session() where 429 retries are infinite
                        wait_seconds = self._parse_rate_limit_reset(response)
                        logger.warning(f'Rate limited during session refresh, waiting {wait_seconds:.1f}s until reset')
                        time.sleep(wait_seconds)
                        backoff.succeed()
                        continue

                    if response.status_code in (401, 403):
                        logger.warning(
                            f'Auth error {response.status_code} during session refresh '
                            f'(refresh token likely expired), falling back to create_session'
                        )
                        self._create_session()
                        return

                    if response.status_code >= 500:
                        transient_failures += 1
                        delay = backoff.fail()
                        logger.warning(
                            f'Server error {response.status_code} during session refresh, '
                            f'retrying in {delay:.1f}s '
                            f'(transient failure {transient_failures}/{_MAX_REFRESH_RETRIES})'
                        )
                        time.sleep(delay)
                        continue

                    response.raise_for_status()

                    data = response.json()
                    self._access_jwt = data['accessJwt']
                    self._refresh_jwt = data['refreshJwt']
                    self._last_refresh = datetime.now()
                    return

                except requests.exceptions.HTTPError:
                    # Non-429, non-401/403 client error — fall back to create
                    logger.warning(
                        f'Unexpected HTTP error {response.status_code} during session refresh, '
                        f'falling back to create_session'
                    )
                    self._create_session()
                    return

                except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
                    transient_failures += 1
                    delay = backoff.fail()
                    logger.warning(
                        f'Transient error during session refresh: {e}, '
                        f'retrying in {delay:.1f}s '
                        f'(transient failure {transient_failures}/{_MAX_REFRESH_RETRIES})'
                    )
                    time.sleep(delay)
                    continue

            # All transient retries exhausted
            logger.warning(
                f'Session refresh failed after {_MAX_REFRESH_RETRIES} transient failures, '
                f'falling back to create_session'
            )
            self._create_session()

    @staticmethod
    def _parse_rate_limit_reset(response: requests.Response) -> float:
        """Parse the RateLimit-Reset header and return seconds to wait."""
        return rate_limit_wait_seconds(response.headers, time.time())

    def get_did(self):
        return self._did

    def get_pds_url(self):
        return self._pds_url

    def get_headers(self):
        """Get the headers, refreshing if necessary"""
        with self._session_lock:
            if self._last_refresh is None or datetime.now() - self._last_refresh >= self._refresh_interval:
                self._refresh_session()

            return {
                'accept': '*/*',
                'content-type': 'application/json',
                'authorization': f'Bearer {self._access_jwt}',
            }

    def get_headers_with_moderation(self):
        """Get the headers, refreshing if necessary. Includes the proxy headers required for talking to Ozone"""
        with self._session_lock:
            if self._last_refresh is None or datetime.now() - self._last_refresh >= self._refresh_interval:
                self._refresh_session()

            labeler_did = self._labeler_did
            if labeler_did is None:
                labeler_did = self._did

            return {
                'accept': '*/*',
                'content-type': 'application/json',
                'authorization': f'Bearer {self._access_jwt}',
                'atproto-accept-labelers': f'{labeler_did};redact',
                'atproto-proxy': f'{labeler_did}#atproto_labeler',
            }


class AsyncOzoneSession:
    """aiohttp session for the Bluesky PDS: auth-token lifecycle for the
    async runtime (issue #45).

    Contracts match ``OzoneSession``: creation retries indefinitely on 429 and
    transient transport errors (never gives up); refresh retries at most three
    transient failures (429 waits excluded from that budget) then falls back to
    full creation; auth errors (401/403) during refresh fall back to creation;
    every request carries a 10 s timeout; rate-limit waits come from
    ``RateLimit-Reset`` and reset the transient backoff.

    Deliberate deviation from the sync session: the constructor does not
    authenticate. Sinks are constructed inside the sync hookimpl before the
    event loop exists, so the first ``await get_headers()`` or
    ``await get_headers_with_moderation()`` performs the (re)authentication
    instead of ``__init__``.
    One loop per process (issue #44 runtime) keeps the singleton safe; the
    auth/refresh critical section is an ``asyncio.Lock`` created lazily so
    construction never needs a running loop.
    """

    _instance: Optional['AsyncOzoneSession'] = None
    _init_lock = threading.Lock()

    def __init__(self, config: Config):
        self._access_jwt: Optional[str] = None
        self._refresh_jwt: Optional[str] = None
        self._did: Optional[str] = None
        self._last_refresh: Optional[datetime] = None
        self._refresh_interval = timedelta(minutes=30)
        self._identifier = config.get_optional_str('OSPREY_BLUESKY_IDENTIFIER')
        self._password = config.get_optional_str('OSPREY_BLUESKY_PASSWORD')
        self._pds_url = config.get_str('OSPREY_BLUESKY_PDS_URL', 'https://bsky.social')
        self._labeler_did = config.get_optional_str('OSPREY_BLUESKY_LABELER_DID')
        if not self._identifier or not self._password:
            raise ValueError(
                'OSPREY_BLUESKY_IDENTIFIER and OSPREY_BLUESKY_PASSWORD must be set in environment variables'
            )
        # Created lazily on first use: asyncio.Lock binds to the running loop,
        # which does not exist at hookimpl time.
        self._session_lock: Optional[asyncio.Lock] = None

    @classmethod
    def get_instance(cls, config: Config) -> 'AsyncOzoneSession':
        if cls._instance is None:
            with cls._init_lock:
                if cls._instance is None:
                    cls._instance = cls(config)
        return cls._instance

    def _lock(self) -> asyncio.Lock:
        if self._session_lock is None:
            self._session_lock = asyncio.Lock()
        return self._session_lock

    async def _post(
        self, path: str, *, json_body: dict | None = None, headers: dict | None = None
    ) -> aiohttp.ClientResponse:
        """POST to the PDS with the shared 10 s budget."""
        session = await get_shared_session()
        return await session.post(
            f'{self._pds_url}{path}',
            json=json_body,
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=_SESSION_TIMEOUT),
            allow_redirects=False,
        )

    async def _create_session(self) -> None:
        """Authenticate against the PDS; retries indefinitely on 429/transient.

        The retry loop lives in ``_create_session_inner`` so the refresh
        fallback path (which already holds the session lock) can reuse it.
        """
        async with self._lock():
            await self._create_session_inner()

    async def _refresh_session(self) -> None:
        """Refresh via the refresh token; bounded transient retries then
        full re-creation (a stale refresh token is indistinguishable from a
        dead one). 429 waits do not consume the retry budget."""
        async with self._lock():
            backoff = Backoff(min_delay=1.0, max_delay=30.0, jitter=True)
            transient_failures = 0

            while transient_failures < _MAX_REFRESH_RETRIES:
                try:
                    response = await self._post(
                        '/xrpc/com.atproto.server.refreshSession',
                        headers={'authorization': f'Bearer {self._refresh_jwt}'},
                    )

                    if response.status == 429:
                        wait_seconds = rate_limit_wait_seconds(response.headers, time.time())
                        logger.warning(f'Rate limited during session refresh, waiting {wait_seconds:.1f}s until reset')
                        await asyncio.sleep(wait_seconds)
                        backoff.succeed()
                        continue

                    if response.status in (401, 403):
                        logger.warning(
                            f'Auth error {response.status} during session refresh '
                            f'(refresh token likely expired), falling back to create_session'
                        )
                        self._access_jwt = None
                        await self._create_session_inner()
                        return

                    if response.status >= 500:
                        transient_failures += 1
                        delay = backoff.fail()
                        logger.warning(
                            f'Server error {response.status} during session refresh, '
                            f'retrying in {delay:.1f}s '
                            f'(transient failure {transient_failures}/{_MAX_REFRESH_RETRIES})'
                        )
                        await asyncio.sleep(delay)
                        continue

                    response.raise_for_status()

                    data = await response.json()
                    self._access_jwt = data['accessJwt']
                    self._refresh_jwt = data['refreshJwt']
                    self._last_refresh = datetime.now()
                    return

                except aiohttp.ClientResponseError:
                    logger.warning(
                        f'Unexpected HTTP error {response.status} during session refresh, '
                        f'falling back to create_session'
                    )
                    self._access_jwt = None
                    await self._create_session_inner()
                    return

                except (aiohttp.ClientConnectionError, asyncio.TimeoutError) as e:
                    transient_failures += 1
                    delay = backoff.fail()
                    logger.warning(
                        f'Transient error during session refresh: {e}, '
                        f'retrying in {delay:.1f}s '
                        f'(transient failure {transient_failures}/{_MAX_REFRESH_RETRIES})'
                    )
                    await asyncio.sleep(delay)
                    continue

            logger.warning(
                f'Session refresh failed after {_MAX_REFRESH_RETRIES} transient failures, '
                f'falling back to create_session'
            )
            self._access_jwt = None
            await self._create_session_inner()

    async def _create_session_inner(self) -> None:
        """Creation retry loop without lock acquisition.

        Callers: ``_create_session`` (lock acquired) and the refresh fallback
        (already holding the lock; asyncio.Lock is not re-entrant).
        """
        backoff = Backoff(min_delay=1.0, max_delay=30.0, jitter=True)

        while True:
            try:
                response = await self._post(
                    '/xrpc/com.atproto.server.createSession',
                    json_body={
                        'identifier': self._identifier,
                        'password': self._password,
                    },
                )

                if response.status == 429:
                    wait_seconds = rate_limit_wait_seconds(response.headers, time.time())
                    remaining = response.headers.get('RateLimit-Remaining')
                    logger.warning(
                        f'Rate limited during session creation, '
                        f'waiting {wait_seconds:.1f}s until reset'
                        f'{f", remaining: {remaining}" if remaining is not None else ""}'
                    )
                    await asyncio.sleep(wait_seconds)
                    # Rate-limit recovery is a separate concern from transient
                    # failures; a healthy reset re-arms the backoff.
                    backoff.succeed()
                    continue

                if response.status >= 500:
                    delay = backoff.fail()
                    logger.warning(
                        f'Server error {response.status} during session creation, '
                        f'retrying in {delay:.1f}s (attempt {backoff.fails})'
                    )
                    await asyncio.sleep(delay)
                    continue

                response.raise_for_status()

                data = await response.json()
                self._access_jwt = data['accessJwt']
                self._refresh_jwt = data['refreshJwt']
                self._did = data['did']
                self._last_refresh = datetime.now()

                backoff.succeed()
                logger.info(f'Bluesky session created for DID: {self._did}')
                return

            except aiohttp.ClientResponseError:
                # Non-retryable client error (4xx except 429, handled above).
                logger.error(f'Non-retryable error during session creation: {response.status}')
                raise

            except (aiohttp.ClientConnectionError, asyncio.TimeoutError) as e:
                delay = backoff.fail()
                logger.warning(
                    f'Transient error during session creation: {e}, retrying in {delay:.1f}s (attempt {backoff.fails})'
                )
                await asyncio.sleep(delay)
                continue

    async def _ensure_authenticated(self) -> None:
        if self._access_jwt is None:
            await self._create_session()
            return
        if self._last_refresh is None or datetime.now() - self._last_refresh >= self._refresh_interval:
            await self._refresh_session()

    def get_did(self):
        return self._did

    def get_pds_url(self):
        return self._pds_url

    async def get_headers(self) -> dict:
        """Headers with auth, refreshing first when the interval elapsed."""
        await self._ensure_authenticated()
        return {
            'accept': '*/*',
            'content-type': 'application/json',
            'authorization': f'Bearer {self._access_jwt}',
        }

    async def get_headers_with_moderation(self) -> dict:
        """Headers with auth plus the Ozone proxy headers."""
        await self._ensure_authenticated()
        labeler_did = self._labeler_did
        if labeler_did is None:
            labeler_did = self._did

        return {
            'accept': '*/*',
            'content-type': 'application/json',
            'authorization': f'Bearer {self._access_jwt}',
            'atproto-accept-labelers': f'{labeler_did};redact',
            'atproto-proxy': f'{labeler_did}#atproto_labeler',
        }
