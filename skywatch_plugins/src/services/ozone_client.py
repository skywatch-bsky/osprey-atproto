# pattern: Imperative Shell
import asyncio
import threading
import time
from typing import TYPE_CHECKING, Any

import aiohttp
import requests
from osprey.worker.lib.osprey_shared.labels import EntityLabels, LabelReasons, LabelState, LabelStatus
from osprey.worker.lib.osprey_shared.logging import get_logger
from services.get_repo_model import OzoneGetRepoResponse
from services.ozone_payloads import (
    label_event_payload,
    listitem_record_payload,
    ozone_subject,
    tag_event_payload,
)
from services.ozone_session import AsyncOzoneSession, OzoneSession
from shared.async_http import get_shared_session

if TYPE_CHECKING:
    from osprey.worker.lib.config import Config

logger = get_logger('ozone_session')

_REQUEST_TIMEOUT = 10
_MAX_RETRIES = 2
_RETRY_BACKOFF = 0.5


class OzoneClient:
    _instance: OzoneClient | None = None
    _init_lock = threading.Lock()

    def __init__(self, config: Config):
        self._session = OzoneSession.get_instance(config=config)
        self._pds_url = config.get_str('OSPREY_BLUESKY_PDS_URL', 'https://bsky.social')

    @classmethod
    def get_instance(cls, config: Config) -> OzoneClient:
        if cls._instance is None:
            with cls._init_lock:
                if cls._instance is None:
                    cls._instance = cls(config)
        return cls._instance

    def get_session(self):
        return self._session

    def add_or_remove_label(
        self,
        action_id: int,
        entity_id: str,
        label: str,
        neg: bool,
        comment: str | None = None,
        expiration_in_hours: int | None = None,
        cid: str | None = None,
    ):
        if self._session is None:
            logger.error('Bluesky session not initialized, cannot apply label')
            return

        payload: dict[str, Any] = label_event_payload(
            subject=ozone_subject(entity_id, cid),
            created_by=self._session.get_did(),
            label=label,
            neg=neg,
            comment=comment,
            expiration_in_hours=expiration_in_hours,
            action_id=action_id,
        )

        headers = self._session.get_headers_with_moderation()

        last_exc: Exception | None = None
        for attempt in range(_MAX_RETRIES + 1):
            try:
                response = requests.post(
                    f'{self._pds_url}/xrpc/tools.ozone.moderation.emitEvent',
                    headers=headers,
                    json=payload,
                    timeout=_REQUEST_TIMEOUT,
                )
                response.raise_for_status()
                return
            except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
                last_exc = e
                if attempt < _MAX_RETRIES:
                    time.sleep(_RETRY_BACKOFF * (attempt + 1))
                    continue

        logger.error(f'Failed to emit label event after {_MAX_RETRIES + 1} attempts: {last_exc}')
        assert last_exc is not None  # reached only when transient retries are exhausted
        raise last_exc

    def add_did_to_list(self, did: str, list_uri: str):
        if self._session is None:
            logger.error('Bluesky session not initialized, cannot add DID to list')
            return

        payload: dict[str, Any] = listitem_record_payload(
            repo_did=self._session.get_did(),
            subject_did=did,
            list_uri=list_uri,
        )

        headers = self._session.get_headers()

        last_exc: Exception | None = None
        for attempt in range(_MAX_RETRIES + 1):
            try:
                response = requests.post(
                    f'{self._pds_url}/xrpc/com.atproto.repo.createRecord',
                    headers=headers,
                    json=payload,
                    timeout=_REQUEST_TIMEOUT,
                )
                response.raise_for_status()
                return
            except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
                last_exc = e
                if attempt < _MAX_RETRIES:
                    time.sleep(_RETRY_BACKOFF * (attempt + 1))
                    continue
            except Exception as e:
                logger.error(f'Failed to create listitem record: {e}')
                return

        logger.error(f'Failed to create listitem record after {_MAX_RETRIES + 1} attempts: {last_exc}')

    def add_or_remove_tag(
        self,
        entity_id: str,
        tag: str,
        neg: bool,
        comment: str | None = None,
        cid: str | None = None,
    ):
        if self._session is None:
            logger.error('Bluesky session not initialized, cannot apply tag')
            return

        payload: dict[str, Any] = tag_event_payload(
            subject=ozone_subject(entity_id, cid),
            created_by=self._session.get_did(),
            tag=tag,
            neg=neg,
            comment=comment,
        )

        headers = self._session.get_headers_with_moderation()

        last_exc: Exception | None = None
        for attempt in range(_MAX_RETRIES + 1):
            try:
                response = requests.post(
                    f'{self._pds_url}/xrpc/tools.ozone.moderation.emitEvent',
                    headers=headers,
                    json=payload,
                    timeout=_REQUEST_TIMEOUT,
                )
                response.raise_for_status()
                return
            except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
                last_exc = e
                if attempt < _MAX_RETRIES:
                    time.sleep(_RETRY_BACKOFF * (attempt + 1))
                    continue

        logger.error(f'Failed to emit tag event after {_MAX_RETRIES + 1} attempts: {last_exc}')
        assert last_exc is not None  # reached only when transient retries are exhausted
        raise last_exc

    def get_did_labels(self, did: str) -> EntityLabels:
        """Fetches labels from the configured ozone instance for a particular DID. Uses tools.ozone.moderation.getRepo."""
        if self._session is None:
            logger.error('Bluesky session not initialized, cannot fetch labels')
            return create_empty_entity_labels()

        params: dict[str, Any] = {
            'did': did,
        }

        headers = self._session.get_headers_with_moderation()

        try:
            response = requests.get(
                f'{self._session.get_pds_url()}/xrpc/tools.ozone.moderation.getRepo',
                headers=headers,
                params=params,
                timeout=_REQUEST_TIMEOUT,
            )
            response.raise_for_status()
        except requests.exceptions.HTTPError as e:
            if e.response is not None and e.response.status_code == 400:
                logger.debug(f'Repo not found for {did}, returning empty labels')
                return create_empty_entity_labels()
            logger.error(f'Failed to get repo for {did}: {e}')
            raise
        except Exception as e:
            logger.error(f'Failed to get repo for {did}: {e}')
            raise

        try:
            repo = OzoneGetRepoResponse.parse_obj(response.json())
        except Exception as e:
            logger.error(f'Failed to parse response JSON: {e}')
            raise e

        if not repo.labels:
            return create_empty_entity_labels()

        labels: dict[str, LabelState] = {}

        if repo.labels:
            for label in repo.labels:
                if hasattr(label, 'neg') and label.neg:
                    labels[label.val] = LabelState(status=LabelStatus.REMOVED, reasons=LabelReasons())
                else:
                    labels[label.val] = LabelState(status=LabelStatus.ADDED, reasons=LabelReasons())

        return EntityLabels(labels=labels)


def create_empty_entity_labels():
    labels: dict[str, LabelState] = {}
    return EntityLabels(labels=labels)


class AsyncOzoneClient:
    """aiohttp Ozone client mirroring ``OzoneClient`` for the async runtime.

    Same retry counts (2 transient retries), backoff shape (0.5 s x attempt),
    10 s request timeout; non-retryable failures and retry exhaustion raise to
    the caller (sinks catch and log with effect context). Payloads come from
    the shared pure builders so both transports stay in lockstep. Transient
    classification: connect/read failures are ``ClientConnectionError`` and
    ``asyncio.TimeoutError`` on aiohttp. The singleton gate stays a threading
    lock because construction happens in the sync hookimpl.
    """

    _instance: AsyncOzoneClient | None = None
    _init_lock = threading.Lock()

    def __init__(self, config: Config):
        self._session = AsyncOzoneSession.get_instance(config=config)
        self._pds_url = config.get_str('OSPREY_BLUESKY_PDS_URL', 'https://bsky.social')

    @classmethod
    def get_instance(cls, config: Config) -> AsyncOzoneClient:
        if cls._instance is None:
            with cls._init_lock:
                if cls._instance is None:
                    cls._instance = cls(config)
        return cls._instance

    def get_session(self):
        return self._session

    async def _post_emit_event(self, headers: dict, payload: dict[str, Any]) -> None:
        """POST one emitEvent payload with the transient-retry contract.

        Non-retryable failures and retry exhaustion raise; the caller (the
        sink) owns error logging with effect context.
        """
        session = await get_shared_session()
        last_exc: Exception | None = None
        for attempt in range(_MAX_RETRIES + 1):
            try:
                response = await session.post(
                    f'{self._pds_url}/xrpc/tools.ozone.moderation.emitEvent',
                    headers=headers,
                    json=payload,
                    timeout=aiohttp.ClientTimeout(total=_REQUEST_TIMEOUT),
                    allow_redirects=False,
                )
                response.raise_for_status()
                return
            except (TimeoutError, aiohttp.ClientConnectionError) as e:
                last_exc = e
                if attempt < _MAX_RETRIES:
                    await asyncio.sleep(_RETRY_BACKOFF * (attempt + 1))
                    continue

        logger.error(f'Failed to emit Ozone event after {_MAX_RETRIES + 1} attempts: {last_exc}')
        assert last_exc is not None  # reached only when transient retries are exhausted
        raise last_exc

    async def add_or_remove_label(
        self,
        action_id: int,
        entity_id: str,
        label: str,
        neg: bool,
        comment: str | None = None,
        expiration_in_hours: int | None = None,
        cid: str | None = None,
    ) -> None:
        headers = await self._session.get_headers_with_moderation()

        payload: dict[str, Any] = label_event_payload(
            subject=ozone_subject(entity_id, cid),
            created_by=self._session.get_did(),
            label=label,
            neg=neg,
            comment=comment,
            expiration_in_hours=expiration_in_hours,
            action_id=action_id,
        )
        await self._post_emit_event(headers, payload)

    async def add_or_remove_tag(
        self,
        entity_id: str,
        tag: str,
        neg: bool,
        comment: str | None = None,
        cid: str | None = None,
    ) -> None:
        headers = await self._session.get_headers_with_moderation()

        payload: dict[str, Any] = tag_event_payload(
            subject=ozone_subject(entity_id, cid),
            created_by=self._session.get_did(),
            tag=tag,
            neg=neg,
            comment=comment,
        )
        await self._post_emit_event(headers, payload)

    async def add_did_to_list(self, did: str, list_uri: str) -> None:
        headers = await self._session.get_headers()

        payload: dict[str, Any] = listitem_record_payload(
            repo_did=self._session.get_did(),
            subject_did=did,
            list_uri=list_uri,
        )

        session = await get_shared_session()
        last_exc: Exception | None = None
        for attempt in range(_MAX_RETRIES + 1):
            try:
                response = await session.post(
                    f'{self._pds_url}/xrpc/com.atproto.repo.createRecord',
                    headers=headers,
                    json=payload,
                    timeout=aiohttp.ClientTimeout(total=_REQUEST_TIMEOUT),
                    allow_redirects=False,
                )
                response.raise_for_status()
                return
            except (TimeoutError, aiohttp.ClientConnectionError) as e:
                last_exc = e
                if attempt < _MAX_RETRIES:
                    await asyncio.sleep(_RETRY_BACKOFF * (attempt + 1))
                    continue
            except Exception as e:
                logger.error(f'Failed to create listitem record: {e}')
                return

        logger.error(f'Failed to create listitem record after {_MAX_RETRIES + 1} attempts: {last_exc}')
