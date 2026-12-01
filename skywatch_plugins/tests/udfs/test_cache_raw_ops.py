from unittest.mock import AsyncMock

import pytest
from shared.cache import AsyncCacheClient

pytestmark = pytest.mark.asyncio


async def test_raw_commands_forward_to_transport() -> None:
    client = AsyncCacheClient()
    client.initialized = True
    client.client = AsyncMock()
    client.client.get.return_value = b'raw'
    client.client.set.side_effect = [True, None]
    client.client.eval.return_value = 1

    assert await client.get_raw('key') == b'raw'
    assert await client.set_raw('key', b'value', 60) is True
    assert await client.set_raw('key', b'value', 60, nx=True) is False
    await client.delete('key')
    assert await client.eval('script', ['gen', 'rows'], [b'token', 60]) == 1

    client.client.get.assert_awaited_once_with('key')
    assert client.client.set.await_args_list[0].kwargs == {'ex': 60, 'nx': False}
    assert client.client.set.await_args_list[1].kwargs == {'ex': 60, 'nx': True}
    client.client.delete.assert_awaited_once_with('key')
    client.client.eval.assert_awaited_once_with('script', 2, 'gen', 'rows', b'token', 60)


@pytest.mark.parametrize('initialized', [False, True])
async def test_raw_operations_degrade_silently(initialized: bool) -> None:
    client = AsyncCacheClient()
    client.initialized = initialized
    client.client = AsyncMock()
    for method in ('get', 'set', 'delete', 'eval'):
        getattr(client.client, method).side_effect = ConnectionError('redis down')
    assert await client.get_raw('key') is None
    assert await client.set_raw('key', b'value', 60, nx=True) is None
    assert await client.delete('key') is None
    assert await client.eval('script', ['key'], []) is None
    if not initialized:
        assert not client.client.mock_calls


async def test_compatibility_exports_preserve_identity() -> None:
    import shared.cache as shared
    import udfs.cache as udfs

    for name in ('CacheClient', 'AsyncCacheClient', 'cache_client', 'async_cache_client'):
        assert getattr(shared, name) is getattr(udfs, name)
