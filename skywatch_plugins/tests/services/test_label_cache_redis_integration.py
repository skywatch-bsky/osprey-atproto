"""Opt-in execution of the production Lua scripts against an isolated Redis key pair."""

import asyncio
import os
from uuid import uuid4

import pytest
from redis.asyncio import Redis
from services.label_cache import FILL_SCRIPT, INVALIDATE_SCRIPT, LabelCache
from shared.cache import AsyncCacheClient


@pytest.mark.redis_integration
@pytest.mark.asyncio
async def test_production_scripts_against_redis() -> None:
    url = os.environ.get('OSPREY_TEST_REDIS_URL')
    if not url:
        pytest.skip('set OSPREY_TEST_REDIS_URL to execute production Lua against Redis')
    transport = Redis.from_url(url, decode_responses=False)
    client = AsyncCacheClient()
    client.client = transport
    client.initialized = True
    uri = f'at://did:plc:test/app.bsky.feed.post/{uuid4().hex}'
    keys = LabelCache._keys(uri)
    try:
        deadline = await LabelCache(client, 60).read_deadline(uri)
        assert isinstance(deadline, int)
        assert await client.set_raw(keys[0], b'initial', 60)
        assert await client.eval(FILL_SCRIPT, keys, [b'initial', b'payload', deadline]) == 1
        assert await client.get_raw(keys[1]) == b'payload'
        assert await client.eval(FILL_SCRIPT, keys, [b'wrong', b'stale', deadline]) == 0
        assert await client.get_raw(keys[1]) == b'payload'
        await transport.pexpire(keys[1], 10000)
        before = await transport.pttl(keys[1])
        assert await client.eval(FILL_SCRIPT, keys, [b'initial', b'replacement', deadline]) == 1
        assert 0 < await transport.pttl(keys[1]) <= before
        assert await client.eval(FILL_SCRIPT, keys, [b'initial', b'expired', 0]) == 0
        assert await client.get_raw(keys[1]) == b'replacement'
        assert await client.eval(INVALIDATE_SCRIPT, keys, [b'fresh', 120]) == 1
        assert await client.get_raw(keys[0]) == b'fresh'
        assert await client.get_raw(keys[1]) is None
        assert await client.eval(FILL_SCRIPT, keys, [b'initial', b'stale', deadline]) == 0
        await client.delete(keys[0])
        assert await client.eval(FILL_SCRIPT, keys, [b'fresh', b'stale', deadline]) == 0
        assert await client.get_raw(keys[1]) is None
    finally:
        await transport.delete(*keys)
        await transport.aclose()


@pytest.mark.redis_integration
@pytest.mark.asyncio
async def test_queued_fill_rejected_after_redis_deadline(monkeypatch) -> None:
    url = os.environ.get('OSPREY_TEST_REDIS_URL')
    if not url:
        pytest.skip('set OSPREY_TEST_REDIS_URL to execute production Lua against Redis')
    transport = Redis.from_url(url, decode_responses=False)
    client = AsyncCacheClient()
    client.client = transport
    client.initialized = True
    cache = LabelCache(client, 1)
    uri = f'at://did:plc:test/app.bsky.feed.post/{uuid4().hex}'
    started, release = asyncio.Event(), asyncio.Event()
    original_eval = client.eval
    pending = None

    async def gated_eval(script, keys, args):
        if script == FILL_SCRIPT:
            started.set()
            await release.wait()
        return await original_eval(script, keys, args)

    try:
        deadline = await cache.read_deadline(uri)
        assert isinstance(deadline, int)
        generation = await cache.acquire_generation(uri)
        assert generation is not None
        monkeypatch.setattr(client, 'eval', gated_eval)
        pending = asyncio.create_task(cache.fill(uri, [], generation, deadline=deadline))
        await asyncio.wait_for(started.wait(), 2)
        async with asyncio.timeout(5):
            while True:
                seconds, micros = await transport.time()
                if seconds * 1000 + micros // 1000 >= deadline:
                    break
                await asyncio.sleep(0.01)
        release.set()
        await pending
        assert await cache.get_rows(uri) is None
        assert await client.get_raw(cache._keys(uri)[0]) == generation
    finally:
        release.set()
        if pending is not None:
            await pending
        await transport.delete(*cache._keys(uri))
        await transport.aclose()
