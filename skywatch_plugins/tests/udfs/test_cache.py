"""Tests for the async cache UDFs (CacheGet*/CacheSet*/IncrementWindow/
GetWindowCount) and the ``AsyncCacheClient`` config parsing.

Redis is always faked at the module seam (``udfs.cache.async_cache_client``);
no live Redis. Selected executions run under the ``run_responsive`` heartbeat
harness so a loop-blocking regression fails the deadline instead of hanging.
"""

from unittest.mock import MagicMock

import pytest
import shared.cache as shared_cache_mod
import udfs.cache as cache_mod
from redis.cluster import ClusterNode
from shared.cache import CacheClient
from udfs.cache import (
    AsyncCacheClient,
    CacheGetFloat,
    CacheGetInt,
    CacheGetStr,
    CacheSetStr,
    GetWindowCount,
    IncrementWindow,
)


def _args(spec, **attrs):
    args = MagicMock(spec=spec)
    for name, value in attrs.items():
        setattr(args, name, value)
    return args


async def _exec(udf_cls, args):
    """Instantiate and execute like the executor does: arguments passed to both
    the constructor (validation machinery) and ``async_execute``."""
    udf = udf_cls(MagicMock(), args)
    return await udf.async_execute(MagicMock(), args)


@pytest.fixture(autouse=True)
def _patch_cache(fake_async_cache, monkeypatch):
    monkeypatch.setattr(cache_mod, 'async_cache_client', fake_async_cache)
    return fake_async_cache


async def test_get_set_str_roundtrip(fake_async_cache, responsive_runner):
    args = _args(cache_mod.CacheGetStrArguments, key='k', when_all=[True], default='')
    await _exec(
        CacheSetStr,
        _args(cache_mod.CacheSetStrArguments, key='k', value='v', when_all=[True], ttl_seconds=60),
    )
    udf = CacheGetStr(MagicMock(), args)
    got = await responsive_runner(udf.async_execute(MagicMock(), args), timeout=1.0)
    assert got == 'v'


async def test_set_gates_on_when_all(fake_async_cache):
    await _exec(
        CacheSetStr, _args(cache_mod.CacheSetStrArguments, key='k', value='v', when_all=[True, False])
    )
    assert 'k' not in fake_async_cache.values


async def test_get_returns_default_on_miss(fake_async_cache):
    assert (
        await _exec(
            CacheGetStr,
            _args(cache_mod.CacheGetStrArguments, key='missing', when_all=[True], default='dflt'),
        )
        == 'dflt'
    )


async def test_get_gates_on_when_all(fake_async_cache):
    fake_async_cache.values['k'] = '42'
    assert (
        await _exec(
            CacheGetInt, _args(cache_mod.CacheGetIntArguments, key='k', when_all=[False], default=7)
        )
        == 7
    )


async def test_get_int_and_float_parse(fake_async_cache):
    fake_async_cache.values['i'] = '42'
    fake_async_cache.values['f'] = '0.5'
    assert (
        await _exec(CacheGetInt, _args(cache_mod.CacheGetIntArguments, key='i', when_all=[True])) == 42
    )
    assert (
        await _exec(CacheGetFloat, _args(cache_mod.CacheGetFloatArguments, key='f', when_all=[True]))
        == 0.5
    )


async def test_redis_down_degrades_to_defaults():
    class _DownRedis:
        async def get(self, key):
            raise ConnectionError('redis down')

        async def setex(self, *a):
            raise ConnectionError('redis down')

        async def set(self, *a):
            raise ConnectionError('redis down')

    client = AsyncCacheClient()
    client.client = _DownRedis()
    client.initialized = True

    assert await client.get_str('k', default='d') == 'd'
    await client.set('k', 'v', 60)


async def test_uninitialized_client_no_ops(fake_async_cache):
    fake_async_cache.initialized = False
    assert (
        await _exec(
            CacheGetStr, _args(cache_mod.CacheGetStrArguments, key='k', when_all=[True], default='d')
        )
        == 'd'
    )
    await _exec(CacheSetStr, _args(cache_mod.CacheSetStrArguments, key='k', value='v', when_all=[True]))
    assert 'k' not in fake_async_cache.values


async def test_increment_window_counts_and_gates(fake_async_cache, responsive_runner):
    args = _args(
        cache_mod.IncrementWindowArguments,
        key='w',
        window_seconds=60,
        when_all=[True],
        max_ttl_seconds=None,
    )
    first = await responsive_runner(_exec(IncrementWindow, args), timeout=1.0)
    second = await _exec(IncrementWindow, args)
    assert (first, second) == (1, 2)

    gated = _args(cache_mod.IncrementWindowArguments, key='w', window_seconds=60, when_all=[False])
    assert await _exec(IncrementWindow, gated) == 0


async def test_get_window_count(fake_async_cache):
    await _exec(
        IncrementWindow,
        _args(cache_mod.IncrementWindowArguments, key='w', window_seconds=60, when_all=[True]),
    )
    assert (
        await _exec(
            GetWindowCount,
            _args(cache_mod.CacheWindowArgumentsBase, key='w', window_seconds=60, when_all=[True]),
        )
        == 1
    )


def _config(server, mode='standalone'):
    config = MagicMock()
    config.get_str_list.return_value = [server] if server else []
    config.get_str.side_effect = lambda key, default=None: {
        'OSPREY_REDIS_MODE': mode,
        'OSPREY_REDIS_SENTINEL_MASTER': 'mymaster',
    }.get(key, default)
    config.get_optional_str.return_value = None
    config.get_int.return_value = 0
    return config


def test_cluster_startup_nodes_returns_sync_cluster_nodes() -> None:
    nodes = shared_cache_mod._cluster_startup_nodes([('redis-a', 6379), ('redis-b', 6380)])

    assert all(isinstance(node, ClusterNode) for node in nodes)
    assert [(node.host, node.port) for node in nodes] == [('redis-a', 6379), ('redis-b', 6380)]


@pytest.mark.parametrize(
    ('client_type', 'constructor_name', 'node_type'),
    [
        (CacheClient, 'RedisCluster', ClusterNode),
        (AsyncCacheClient, 'AsyncRedisCluster', ClusterNode),
    ],
)
def test_cluster_initialize_uses_matching_node_types(
    monkeypatch: pytest.MonkeyPatch,
    client_type: type[CacheClient | AsyncCacheClient],
    constructor_name: str,
    node_type: type,
) -> None:
    constructor = MagicMock()
    monkeypatch.setattr(shared_cache_mod, constructor_name, constructor)
    config = _config('redis-a:6379', mode='cluster')
    config.get_str_list.return_value = ['redis-a:6379', 'redis-b:6380']
    config.get_optional_str.return_value = 'secret'
    config.get_int.return_value = 4
    client = client_type()

    client.initialize(config)

    assert client.initialized is True
    assert client.client is constructor.return_value
    kwargs = constructor.call_args.kwargs
    nodes = kwargs['startup_nodes']
    assert all(isinstance(node, node_type) for node in nodes)
    assert [(node.host, node.port) for node in nodes] == [('redis-a', 6379), ('redis-b', 6380)]
    assert kwargs == {'startup_nodes': nodes, 'password': 'secret', 'decode_responses': False}
    if client_type is CacheClient:
        constructor.return_value.ping.assert_called_once_with()
    else:
        constructor.return_value.ping.assert_not_called()


def test_async_cluster_initialize_is_lazy_without_network() -> None:
    client = AsyncCacheClient()

    client.initialize(_config('localhost:6379', mode='cluster'))

    assert client.initialized is True
    assert isinstance(client.client, shared_cache_mod.AsyncRedisCluster)


def test_async_client_initialize_standalone_parses_and_flags():
    client = AsyncCacheClient()
    client.initialize(_config('localhost:6379'))
    assert client.initialized is True
    assert client.client is not None


def test_async_client_initialize_no_servers_stays_uninitialized():
    client = AsyncCacheClient()
    client.initialize(_config(None))
    assert client.initialized is False


def test_async_client_initialize_invalid_server_lines_stays_uninitialized():
    client = AsyncCacheClient()
    client.initialize(_config('localhost-no-port'))
    assert client.initialized is False
