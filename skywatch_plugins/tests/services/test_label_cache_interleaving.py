import asyncio
import json
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest
from redis.cluster import key_slot
from services.label_cache import FILL_SCRIPT, CachedLabelRow, LabelCache

pytestmark = pytest.mark.asyncio
URI = 'at://did:plc:test/app.bsky.feed.post/test'
ROWS = [CachedLabelRow('did:plc:source', 'spam', None, datetime(2026, 1, 1, tzinfo=timezone.utc), None)]


@pytest.mark.parametrize('uri', [URI, 'did:plc:test', f'{URI}/{{untrusted-tag}}'])
async def test_keys_share_stable_uri_hash_tag(uri: str) -> None:
    generation, rows = LabelCache._keys(uri)
    assert generation != rows
    assert key_slot(generation.encode()) == key_slot(rows.encode())
    tag = generation.split('{', 1)[1].split('}', 1)[0]
    assert len(tag) == 64
    assert all(char in '0123456789abcdef' for char in tag)
    assert f'{{{tag}}}' in rows
    assert LabelCache._keys(uri) == (generation, rows)
    assert LabelCache._keys(uri + '/other') != (generation, rows)


async def test_invalidation_prevents_pending_stale_fill(fake_async_cache, monkeypatch) -> None:
    started = asyncio.Event()
    release = asyncio.Event()
    original_eval = fake_async_cache.eval

    async def gated_eval(script, keys, args):
        if script == FILL_SCRIPT:
            started.set()
            await release.wait()
        return await original_eval(script, keys, args)

    monkeypatch.setattr(fake_async_cache, 'eval', gated_eval)
    cache = LabelCache(fake_async_cache, 60)
    generation = await cache.acquire_generation(URI)
    pending = asyncio.create_task(
        cache.fill(URI, ROWS, generation, deadline=await cache.read_deadline(URI))
    )
    await asyncio.wait_for(started.wait(), 2)
    try:
        await cache.invalidate(URI)
    finally:
        release.set()
        await pending
    assert await cache.get_rows(URI) is None
    fresh_generation = await cache.acquire_generation(URI)
    assert fresh_generation != generation
    await cache.fill(URI, [], fresh_generation, deadline=await cache.read_deadline(URI))
    assert await cache.get_rows(URI) == []


@pytest.mark.parametrize('release_at', [59.0, 60.0, 61.0])
async def test_queued_eval_cannot_extend_read_deadline(
    fake_async_cache, monkeypatch, release_at
) -> None:
    now = [0.0]
    fake_async_cache._now = lambda: now[0]
    cache = LabelCache(fake_async_cache, 60)
    deadline = await cache.read_deadline(URI)
    generation = await cache.acquire_generation(URI)
    started, release = asyncio.Event(), asyncio.Event()
    original_eval = fake_async_cache.eval

    async def gated_eval(script, keys, args):
        if script == FILL_SCRIPT:
            started.set()
            await release.wait()
        return await original_eval(script, keys, args)

    monkeypatch.setattr(fake_async_cache, 'eval', gated_eval)
    pending = asyncio.create_task(cache.fill(URI, ROWS, generation, deadline=deadline))
    try:
        await asyncio.wait_for(started.wait(), 2)
        now[0] = release_at
    finally:
        release.set()
        await pending
    assert await cache.get_rows(URI) == (ROWS if release_at < 60 else None)
    now[0] = max(60.0, release_at)
    assert await cache.get_rows(URI) is None


async def test_invalidation_removes_fill_already_installed(fake_async_cache) -> None:
    cache = LabelCache(fake_async_cache, 60)
    generation = await cache.acquire_generation(URI)
    await cache.fill(URI, ROWS, generation, deadline=await cache.read_deadline(URI))
    assert await cache.get_rows(URI) == ROWS
    await cache.invalidate(URI)
    assert await cache.get_rows(URI) is None


@pytest.mark.parametrize('writer_after_expiry', [False, True])
async def test_expired_generation_rejects_old_fill(fake_async_cache, writer_after_expiry) -> None:
    now = [0.0]
    fake_async_cache._now = lambda: now[0]
    cache = LabelCache(fake_async_cache, 60)
    generation = await cache.acquire_generation(URI)
    now[0] = 121
    if writer_after_expiry:
        await cache.invalidate(URI)
    await cache.fill(URI, ROWS, generation, deadline=await cache.read_deadline(URI))
    assert await cache.get_rows(URI) is None


async def test_each_invalidation_uses_unique_token(fake_async_cache) -> None:
    cache = LabelCache(fake_async_cache, 60)
    tokens = set()
    for _ in range(10):
        await cache.invalidate(URI)
        tokens.add(await cache.acquire_generation(URI))
    assert len(tokens) == 10


async def test_rows_expire_and_empty_rows_roundtrip(fake_async_cache) -> None:
    now = [0.0]
    fake_async_cache._now = lambda: now[0]
    cache = LabelCache(fake_async_cache, 60)
    token = await cache.acquire_generation(URI)
    await cache.fill(URI, [], token, deadline=await cache.read_deadline(URI))
    assert await cache.get_rows(URI) == []
    now[0] = 60
    assert await cache.get_rows(URI) is None


async def test_later_snapshot_replacement_preserves_earlier_expiry(
    fake_async_cache, monkeypatch
) -> None:
    now = [0.0]
    fake_async_cache._now = lambda: now[0]
    cache = LabelCache(fake_async_cache, 60)
    token = await cache.acquire_generation(URI)
    await cache.fill(URI, ROWS, token, deadline=await cache.read_deadline(URI))
    now[0] = 10.0
    await cache.fill(URI, [], token, deadline=await cache.read_deadline(URI))
    assert await cache.get_rows(URI) == []
    now[0] = 60.0
    assert await cache.get_rows(URI) is None


@pytest.mark.parametrize('failure', ['nx_lost', 'set_error', 'set_none', 'reget_error'])
async def test_generation_acquisition_is_bounded_and_tokenless(failure) -> None:
    client = AsyncMock()
    client.initialized = True
    client.get_raw.side_effect = [None, ConnectionError('down') if failure == 'reget_error' else None]
    client.set_raw.side_effect = ConnectionError('down') if failure == 'set_error' else None
    client.set_raw.return_value = None if failure == 'set_none' else False
    cache = LabelCache(client, 60)
    assert await cache.acquire_generation(URI) is None
    assert client.get_raw.await_count == (1 if failure in ('set_error', 'set_none') else 2)
    assert client.set_raw.await_count == 1
    client.eval.assert_not_awaited()


async def test_raising_cache_degrades_all_operations() -> None:
    client = AsyncMock()
    client.initialized = True
    client.get_raw.side_effect = ConnectionError('down')
    client.eval.side_effect = ConnectionError('down')
    cache = LabelCache(client, 60)
    assert await cache.get_rows(URI) is None
    assert await cache.acquire_generation(URI) is None
    await cache.fill(URI, ROWS, b'token', deadline=await cache.read_deadline(URI))
    await cache.invalidate(URI)


@pytest.mark.parametrize('response', [None, b'60000', True])
async def test_missing_or_malformed_deadline_skips_fill(response) -> None:
    client = AsyncMock()
    client.initialized = True
    client.eval.return_value = response
    cache = LabelCache(client, 60)
    deadline = await cache.read_deadline(URI)
    assert deadline is None
    await cache.fill(URI, ROWS, b'generation', deadline=deadline)
    assert client.eval.await_count == 1


async def test_losing_nx_uses_winner_token() -> None:
    client = AsyncMock()
    client.initialized = True
    client.get_raw.side_effect = [None, b'winner']
    client.set_raw.return_value = False
    assert await LabelCache(client, 60).acquire_generation(URI) == b'winner'


@pytest.mark.parametrize(
    'payload',
    [
        b'not json',
        b'[]',
        b'{"v":true,"rows":[]}',
        b'{"v":2,"rows":[]}',
        b'{"v":1,"rows":{}}',
        b'{"v":1,"rows":[{}]}',
        json.dumps(
            {'v': 1, 'rows': [{'src': 'a', 'val': 'b', 'cid': None, 'cts': 'bad', 'exp': None}]}
        ).encode(),
    ],
)
async def test_malformed_payload_is_miss_and_can_be_replaced(fake_async_cache, payload) -> None:
    cache = LabelCache(fake_async_cache, 60)
    await fake_async_cache.set_raw(cache._keys(URI)[1], payload, 60)
    assert await cache.get_rows(URI) is None
    token = await cache.acquire_generation(URI)
    await cache.fill(URI, ROWS, token, deadline=await cache.read_deadline(URI))
    assert await cache.get_rows(URI) == ROWS


@pytest.mark.parametrize('ttl,initialized', [(0, True), (-1, True), (60, False)])
async def test_disabled_cache_does_no_io(fake_async_cache, ttl, initialized) -> None:
    client = fake_async_cache
    client.initialized = initialized
    cache = LabelCache(client, ttl)
    assert not cache.enabled()
    assert await cache.get_rows(URI) is None
    assert await cache.acquire_generation(URI) is None
    await cache.fill(URI, ROWS, b'token', deadline=await cache.read_deadline(URI))
    await cache.invalidate(URI)
    assert not client.ops
