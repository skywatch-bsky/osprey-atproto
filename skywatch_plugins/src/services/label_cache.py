# pattern: Imperative Shell
"""Best-effort shared label rows with generation-guarded Redis fills."""

import json
import logging
from collections.abc import Sequence  # noqa: TC003  # annotation runtime-resolved (get_type_hints)
from dataclasses import asdict, dataclass
from datetime import datetime
from hashlib import sha256
from typing import TYPE_CHECKING
from uuid import uuid4

if TYPE_CHECKING:
    from shared.cache import AsyncCacheClient
logger = logging.getLogger(__name__)

READ_DEADLINE_SCRIPT = """
local now = redis.call('TIME')
return now[1] * 1000 + math.floor(now[2] / 1000) + tonumber(ARGV[1])
"""

FILL_SCRIPT = """
local cur = redis.call('GET', KEYS[1])
if not cur or cur ~= ARGV[1] then return 0 end
local now = redis.call('TIME')
local now_ms = now[1] * 1000 + math.floor(now[2] / 1000)
local deadline = tonumber(ARGV[3])
-- PTTL is -1 (no expiry) or -2 (missing): clamp only when a real TTL exists.
local existing_ttl = redis.call('PTTL', KEYS[2])
if existing_ttl >= 0 then deadline = math.min(deadline, now_ms + existing_ttl) end
if deadline <= now_ms then return 0 end
redis.call('SET', KEYS[2], ARGV[2], 'PXAT', deadline)
return 1
"""

INVALIDATE_SCRIPT = """
redis.call('SET', KEYS[1], ARGV[1], 'EX', ARGV[2])
redis.call('DEL', KEYS[2])
return 1
"""


@dataclass(frozen=True)
class CachedLabelRow:
    src: str
    val: str
    cid: str | None
    cts: datetime | None
    exp: datetime | None


def _encode_rows(rows: Sequence[CachedLabelRow]) -> bytes:
    return json.dumps(
        {
            'v': 1,
            'rows': [
                {
                    **asdict(CachedLabelRow(row.src, row.val, row.cid, row.cts, row.exp)),
                    'cts': row.cts.isoformat() if row.cts is not None else None,
                    'exp': row.exp.isoformat() if row.exp is not None else None,
                }
                for row in rows
            ],
        }
    ).encode()


def _decode_rows(payload: bytes) -> list[CachedLabelRow] | None:
    try:
        data = json.loads(payload)
        if not isinstance(data, dict) or type(data.get('v')) is not int or data['v'] != 1:
            raise ValueError('invalid label cache version')
        if not isinstance(data.get('rows'), list):
            raise ValueError('invalid label cache rows')
        rows = []
        for row in data['rows']:
            if not isinstance(row, dict) or set(row) != {'src', 'val', 'cid', 'cts', 'exp'}:
                raise ValueError('invalid label cache row')
            if not isinstance(row['src'], str) or not isinstance(row['val'], str):
                raise ValueError('invalid label cache strings')
            if row['cid'] is not None and not isinstance(row['cid'], str):
                raise ValueError('invalid label cache cid')
            dates: list[datetime | None] = []
            for name in ('cts', 'exp'):
                value = row[name]
                if value is not None and not isinstance(value, str):
                    raise ValueError('invalid label cache timestamp')
                dates.append(datetime.fromisoformat(value) if value is not None else None)
            rows.append(CachedLabelRow(row['src'], row['val'], row['cid'], dates[0], dates[1]))
        return rows
    except ValueError, TypeError, UnicodeError:
        logger.debug('invalid label cache payload; treating as a miss', exc_info=True)
        return None


class LabelCache:
    def __init__(self, client: AsyncCacheClient, ttl_seconds: int) -> None:
        self._client = client
        self._ttl_seconds = ttl_seconds

    def enabled(self) -> bool:
        return self._ttl_seconds > 0 and self._client.initialized

    @staticmethod
    def _keys(uri: str) -> tuple[str, str]:
        tag = sha256(uri.encode()).hexdigest()
        return f'osprey:labels:gen:{{{tag}}}', f'osprey:labels:rows:{{{tag}}}'

    async def get_rows(self, uri: str) -> list[CachedLabelRow] | None:
        if not self.enabled():
            return None
        try:
            payload = await self._client.get_raw(self._keys(uri)[1])
            return _decode_rows(payload) if payload is not None else None
        except Exception:
            logger.warning('failed to read label cache', exc_info=True)
            return None

    async def acquire_generation(self, uri: str) -> bytes | None:
        """Return the URI's generation token, creating one with SET NX when absent.

        Returns the current token, the newly created token, or None (Redis
        error, or the token vanished between a lost NX race and the re-read).
        None means the fill must be skipped.
        """
        if not self.enabled():
            return None
        try:
            key = self._keys(uri)[0]
            current = await self._client.get_raw(key)
            if current is not None:
                return current
            token = uuid4().hex.encode()
            result = await self._client.set_raw(key, token, self._ttl_seconds + 60, nx=True)
            if result is True:
                return token
            if result is None:
                return None
            return await self._client.get_raw(key)
        except Exception:
            logger.warning('failed to acquire label cache generation', exc_info=True)
            return None

    async def read_deadline(self, uri: str) -> int | None:
        """Obtain a Redis-clock deadline before generation acquisition and the SELECT."""
        if not self.enabled():
            return None
        try:
            deadline = await self._client.eval(
                READ_DEADLINE_SCRIPT, self._keys(uri), [self._ttl_seconds * 1000]
            )
            return deadline if type(deadline) is int else None
        except Exception:
            logger.warning('failed to acquire label cache deadline', exc_info=True)
            return None

    async def fill(
        self,
        uri: str,
        rows: Sequence[CachedLabelRow],
        expected_generation: bytes,
        *,
        deadline: int | None,
    ) -> None:
        if not self.enabled() or deadline is None:
            return
        try:
            payload = _encode_rows(rows)
            await self._client.eval(
                FILL_SCRIPT, self._keys(uri), [expected_generation, payload, deadline]
            )
        except Exception:
            logger.warning('failed to fill label cache', exc_info=True)

    async def invalidate(self, uri: str) -> None:
        if not self.enabled():
            return
        try:
            result = await self._client.eval(
                INVALIDATE_SCRIPT, self._keys(uri), [uuid4().hex.encode(), self._ttl_seconds + 60]
            )
            if result is None:
                logger.warning('failed to invalidate label cache; payload TTL is the freshness backstop')
        except Exception:
            logger.warning(
                'failed to invalidate label cache; payload TTL is the freshness backstop', exc_info=True
            )
