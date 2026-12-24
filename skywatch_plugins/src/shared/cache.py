# pattern: Imperative Shell
import time
import uuid
from collections.abc import Sequence  # noqa: TC003  # annotation runtime-resolved (get_type_hints)
from typing import TYPE_CHECKING, Any, cast

from ddtrace.internal.logger import get_logger
from redis import Redis
from redis.asyncio import Redis as AsyncRedis
from redis.asyncio import RedisCluster as AsyncRedisCluster
from redis.asyncio import Sentinel as AsyncSentinel
from redis.cluster import ClusterNode, RedisCluster
from redis.sentinel import Sentinel

if TYPE_CHECKING:
    from osprey.worker.lib.config import Config
logger = get_logger('cache_client')

SECOND = 1
MINUTE = SECOND * 60
FIVE_MINUTE = MINUTE * 5
TEN_MINUTE = MINUTE * 10
THIRTY_MINUTE = MINUTE * 30
HOUR = MINUTE * 60
DAY = HOUR * 24
WEEK = DAY * 7


def _cluster_startup_nodes(servers: Sequence[tuple[str, int]]) -> list[ClusterNode]:
    return [ClusterNode(host, port) for host, port in servers]


class CacheClient:
    client: Redis | RedisCluster

    def __init__(self) -> None:
        self.initialized = False

    def initialize(self, config: Config):
        """
        Initialize Redis client. Supports standalone, cluster, and sentinel modes.
        """
        cfg_servers = config.get_str_list('OSPREY_REDIS_SERVERS', [])
        mode = config.get_str('OSPREY_REDIS_MODE', 'standalone')
        password = config.get_optional_str('OSPREY_REDIS_PASSWORD')
        db = config.get_int('OSPREY_REDIS_DB', 0)

        servers: list[tuple[str, int]] = []
        for server_str in cfg_servers:
            pts = server_str.split(':')
            if len(pts) != 2:
                logger.error(f'Invalid server {server_str} included in OSPREY_REDIS_SERVERS')
                continue
            servers.append((pts[0], int(pts[1])))

        if not servers:
            logger.error('No valid Redis servers configured')
            return

        try:
            if mode == 'cluster':
                startup_nodes = _cluster_startup_nodes(servers)
                self.client = RedisCluster(
                    startup_nodes=startup_nodes,
                    password=password,
                    decode_responses=False,
                )
            elif mode == 'sentinel':
                sentinel_master = config.get_str('OSPREY_REDIS_SENTINEL_MASTER', 'mymaster')
                sentinel = Sentinel(servers, password=password)
                self.client = sentinel.master_for(
                    sentinel_master,
                    password=password,
                    db=db,
                    decode_responses=False,
                )
            else:
                host, port = servers[0]
                self.client = Redis(
                    host=host,
                    port=port,
                    password=password,
                    db=db,
                    decode_responses=False,
                    socket_connect_timeout=5,
                    socket_timeout=5,
                )

            self.client.ping()
            self.initialized = True
            logger.info(f'Redis client initialized in {mode} mode')

        except Exception as e:
            logger.error(f'Failed to initialize Redis client: {e}')
            self.initialized = False

    def set(self, key: str, val: Any, ttl_seconds: float = 0):
        """
        Sets a value inside of the cache.
        """
        if not self.initialized:
            return

        try:
            if ttl_seconds > 0:
                self.client.setex(key, int(ttl_seconds), val)
            else:
                self.client.set(key, val)
        except Exception as e:
            logger.error(f'Error setting value in cache: {e}')

    def get_str(self, key: str, default: str = '') -> str:
        """
        Returns string value.
        """
        if not self.initialized:
            return default

        try:
            val = self.client.get(key)
            if val is None:
                return default
            if isinstance(val, bytes):
                return val.decode('utf-8')
            return str(val)
        except Exception as e:
            logger.error(f'Error getting string value in cache: {e}')
            return default

    def get_int(self, key: str, default: int = 0) -> int:
        """
        Returns int value.
        """
        if not self.initialized:
            return default

        try:
            val = self.client.get(key)
            if val is None:
                return default
            if isinstance(val, bytes):
                val = val.decode('utf-8')
            str_val = val.decode('utf-8') if isinstance(val, bytes) else str(val)
            return int(str_val)
        except Exception as e:
            logger.error(f'Error getting int value in cache: {e}')
            return default

    def get_float(self, key: str, default: float = 0.0) -> float:
        """
        Returns float value.
        """
        if not self.initialized:
            return default

        try:
            val = self.client.get(key)
            if val is None:
                return default
            if isinstance(val, bytes):
                val = val.decode('utf-8')
            str_val = val.decode('utf-8') if isinstance(val, bytes) else str(val)
            return float(str_val)
        except Exception as e:
            logger.error(f'Error getting float value in cache: {e}')
            return default

    def increment_window(
        self,
        key: str,
        window_seconds: float,
        max_ttl_seconds: float | None = None,
        max_events_cap: int = 10_000,
    ) -> int:
        """
        Increment a sliding-window counter using Redis sorted sets.

        Each event is stored as a member with its timestamp as the score.
        This gives precise sliding window semantics.

        Returns the count within the current window on success, else 0.
        """
        if not self.initialized:
            return 0

        current_time = time.time()
        window_start = current_time - window_seconds

        member = f'{current_time}:{uuid.uuid4().hex[:8]}'

        if max_ttl_seconds is None:
            max_ttl_seconds = window_seconds * 2
        expire_seconds = int(max(window_seconds + 60, min(max_ttl_seconds, window_seconds * 2)))

        try:
            pipe = self.client.pipeline()
            pipe.zadd(key, {member: current_time})
            pipe.zremrangebyscore(key, '-inf', window_start)
            pipe.zcard(key)

            pipe.expire(key, expire_seconds)

            results = pipe.execute()
            count = results[2]

            if max_events_cap and count > max_events_cap:
                self.client.zremrangebyrank(key, 0, -(max_events_cap + 1))
                count = max_events_cap

            return count

        except Exception as e:
            logger.error(f'Redis sorted set increment failed for {key}: {e}')
            return 0

    def get_window_count(self, key: str, window_seconds: float) -> int:
        """
        Get the current count within the sliding window without incrementing.

        Returns the count within the current window on success, else 0.
        """
        if not self.initialized:
            return 0

        current_time = time.time()
        window_start = current_time - window_seconds

        try:
            count = cast('int', self.client.zcount(key, window_start, '+inf'))
            return count

        except Exception as e:
            logger.error(f'Redis zcount failed for {key}: {e}')
            return 0


cache_client = CacheClient()


class AsyncCacheClient:
    """``redis.asyncio`` mirror of ``CacheClient`` for the async worker.

    Config parsing (standalone/cluster/sentinel) matches ``CacheClient.initialize``
    exactly so both clients accept the same ``OSPREY_REDIS_*`` environment.
    Degradation posture is identical: no client → no-op/defaults; any runtime
    error is logged and answered with the caller's default (never raised).

    Deliberate deviation from the sync client: ``initialize`` does not ``ping``.
    Construction happens in the sync ``register_async_output_sinks`` hookimpl,
    which runs before the CLI's event loop exists, so there is no loop to await
    on; ``redis.asyncio`` clients connect lazily, and the first real command
    confirms connectivity through the same silent-degradation path a down Redis
    would take.
    """

    client: Any

    def __init__(self) -> None:
        self.initialized = False

    def initialize(self, config: Config) -> None:
        cfg_servers = config.get_str_list('OSPREY_REDIS_SERVERS', [])
        mode = config.get_str('OSPREY_REDIS_MODE', 'standalone')
        password = config.get_optional_str('OSPREY_REDIS_PASSWORD')
        db = config.get_int('OSPREY_REDIS_DB', 0)

        servers: list[tuple[str, int]] = []
        for server_str in cfg_servers:
            pts = server_str.split(':')
            if len(pts) != 2:
                logger.error(f'Invalid server {server_str} included in OSPREY_REDIS_SERVERS')
                continue
            servers.append((pts[0], int(pts[1])))

        if not servers:
            logger.error('No valid Redis servers configured')
            return

        try:
            if mode == 'cluster':
                startup_nodes: Any = _cluster_startup_nodes(servers)
                self.client = AsyncRedisCluster(
                    startup_nodes=startup_nodes,
                    password=password,
                    decode_responses=False,
                )
            elif mode == 'sentinel':
                sentinel_master = config.get_str('OSPREY_REDIS_SENTINEL_MASTER', 'mymaster')
                sentinel = AsyncSentinel(servers, password=password)
                self.client = sentinel.master_for(
                    sentinel_master,
                    password=password,
                    db=db,
                    decode_responses=False,
                )
            else:
                host, port = servers[0]
                self.client = AsyncRedis(
                    host=host,
                    port=port,
                    password=password,
                    db=db,
                    decode_responses=False,
                    socket_connect_timeout=5,
                    socket_timeout=5,
                )

            self.initialized = True
            logger.info(f'Async redis client initialized in {mode} mode')

        except Exception as e:
            logger.error(f'Failed to initialize async Redis client: {e}')
            self.initialized = False

    async def get_raw(self, key: str) -> bytes | None:
        if not self.initialized:
            return None
        try:
            return await self.client.get(key)
        except Exception as exc:
            logger.error(f'Error getting raw value in cache: {exc}')
            return None

    async def set_raw(self, key: str, val: Any, ttl_seconds: int, nx: bool = False) -> bool | None:
        if not self.initialized:
            return None
        try:
            return bool(await self.client.set(key, val, ex=ttl_seconds, nx=nx))
        except Exception as exc:
            logger.error(f'Error setting raw value in cache: {exc}')
            return None

    async def delete(self, key: str) -> None:
        if not self.initialized:
            return
        try:
            await self.client.delete(key)
        except Exception as exc:
            logger.error(f'Error deleting value in cache: {exc}')

    async def eval(self, script: str, keys: Sequence[str], args: Sequence[Any]) -> Any | None:
        if not self.initialized:
            return None
        try:
            return await self.client.eval(script, len(keys), *keys, *args)
        except Exception as exc:
            logger.error(f'Error evaluating cache script: {exc}')
            return None

    async def set(self, key: str, val: Any, ttl_seconds: float = 0) -> None:
        if not self.initialized:
            return

        try:
            if ttl_seconds > 0:
                await self.client.setex(key, int(ttl_seconds), val)
            else:
                await self.client.set(key, val)
        except Exception as e:
            logger.error(f'Error setting value in cache: {e}')

    async def get_str(self, key: str, default: str = '') -> str:
        if not self.initialized:
            return default

        try:
            val = await self.client.get(key)
            if val is None:
                return default
            if isinstance(val, bytes):
                return val.decode('utf-8')
            return str(val)
        except Exception as e:
            logger.error(f'Error getting string value in cache: {e}')
            return default

    async def get_int(self, key: str, default: int = 0) -> int:
        if not self.initialized:
            return default

        try:
            val = await self.client.get(key)
            if val is None:
                return default
            str_val = val.decode('utf-8') if isinstance(val, bytes) else str(val)
            return int(str_val)
        except Exception as e:
            logger.error(f'Error getting int value in cache: {e}')
            return default

    async def get_float(self, key: str, default: float = 0.0) -> float:
        if not self.initialized:
            return default

        try:
            val = await self.client.get(key)
            if val is None:
                return default
            str_val = val.decode('utf-8') if isinstance(val, bytes) else str(val)
            return float(str_val)
        except Exception as e:
            logger.error(f'Error getting float value in cache: {e}')
            return default

    async def increment_window(
        self,
        key: str,
        window_seconds: float,
        max_ttl_seconds: float | None = None,
        max_events_cap: int = 10_000,
    ) -> int:
        """Sliding-window increment over a sorted set; mirrors the sync client.

        Returns the count within the current window on success, else 0.
        """
        if not self.initialized:
            return 0

        current_time = time.time()
        window_start = current_time - window_seconds

        member = f'{current_time}:{uuid.uuid4().hex[:8]}'

        if max_ttl_seconds is None:
            max_ttl_seconds = window_seconds * 2
        expire_seconds = int(max(window_seconds + 60, min(max_ttl_seconds, window_seconds * 2)))

        try:
            pipe = self.client.pipeline()
            pipe.zadd(key, {member: current_time})
            pipe.zremrangebyscore(key, '-inf', window_start)
            pipe.zcard(key)

            pipe.expire(key, expire_seconds)

            results = await pipe.execute()
            count = results[2]

            if max_events_cap and count > max_events_cap:
                await self.client.zremrangebyrank(key, 0, -(max_events_cap + 1))
                count = max_events_cap

            return count

        except Exception as e:
            logger.error(f'Redis sorted set increment failed for {key}: {e}')
            return 0

    async def get_window_count(self, key: str, window_seconds: float) -> int:
        """Count within the sliding window without incrementing; else 0."""
        if not self.initialized:
            return 0

        current_time = time.time()
        window_start = current_time - window_seconds

        try:
            count: int = await self.client.zcount(key, window_start, '+inf')
            return count

        except Exception as e:
            logger.error(f'Redis zcount failed for {key}: {e}')
            return 0


async_cache_client = AsyncCacheClient()
