# pattern: Imperative Shell
"""Rule-facing cache UDFs; client names remain re-exported for compatibility."""

from typing import TYPE_CHECKING

from osprey.async_worker.adaptor.interfaces import AsyncUDFBase
from osprey.engine.udf.arguments import ArgumentsBase
from shared.cache import (  # noqa: F401 -- compatibility exports
    DAY,
    FIVE_MINUTE,
    HOUR,
    MINUTE,
    SECOND,
    TEN_MINUTE,
    THIRTY_MINUTE,
    WEEK,
    AsyncCacheClient,
    CacheClient,
    async_cache_client,
    cache_client,
)

if TYPE_CHECKING:
    from osprey.engine.executor.execution_context import ExecutionContext


class CacheArgumentsBase(ArgumentsBase):
    key: str


class CacheWindowArgumentsBase(CacheArgumentsBase):
    window_seconds: float
    when_all: list[bool]


class IncrementWindowArguments(CacheWindowArgumentsBase):
    max_ttl_seconds: float | None = None


class CacheSetStrArguments(CacheArgumentsBase):
    value: str
    when_all: list[bool]
    ttl_seconds: float = DAY


class CacheSetIntArguments(CacheArgumentsBase):
    value: int
    when_all: list[bool]
    ttl_seconds: float = DAY


class CacheSetFloatArguments(CacheArgumentsBase):
    value: float
    when_all: list[bool]
    ttl_seconds: float = DAY


class CacheGetStrArguments(CacheArgumentsBase):
    when_all: list[bool]
    default: str = ''


class CacheGetIntArguments(CacheArgumentsBase):
    when_all: list[bool]
    default: int = 0


class CacheGetFloatArguments(CacheArgumentsBase):
    when_all: list[bool]
    default: float = 0.0


class CacheSetStr(AsyncUDFBase[CacheSetStrArguments, None]):
    timeout = 5.0

    async def async_execute(
        self, execution_context: ExecutionContext, arguments: CacheSetStrArguments
    ) -> None:
        if all(arguments.when_all) is not True:
            return
        await async_cache_client.set(arguments.key, arguments.value, arguments.ttl_seconds)


class CacheSetInt(AsyncUDFBase[CacheSetIntArguments, None]):
    timeout = 5.0

    async def async_execute(
        self, execution_context: ExecutionContext, arguments: CacheSetIntArguments
    ) -> None:
        if all(arguments.when_all) is not True:
            return
        await async_cache_client.set(arguments.key, arguments.value, arguments.ttl_seconds)


class CacheSetFloat(AsyncUDFBase[CacheSetFloatArguments, None]):
    timeout = 5.0

    async def async_execute(
        self, execution_context: ExecutionContext, arguments: CacheSetFloatArguments
    ) -> None:
        if all(arguments.when_all) is not True:
            return
        await async_cache_client.set(arguments.key, arguments.value, arguments.ttl_seconds)


class CacheGetStr(AsyncUDFBase[CacheGetStrArguments, str]):
    timeout = 5.0

    async def async_execute(
        self, execution_context: ExecutionContext, arguments: CacheGetStrArguments
    ) -> str:
        if all(arguments.when_all) is not True:
            return arguments.default
        return await async_cache_client.get_str(arguments.key, arguments.default)


class CacheGetInt(AsyncUDFBase[CacheGetIntArguments, int]):
    timeout = 5.0

    async def async_execute(
        self, execution_context: ExecutionContext, arguments: CacheGetIntArguments
    ) -> int:
        if all(arguments.when_all) is not True:
            return arguments.default
        return await async_cache_client.get_int(arguments.key, arguments.default)


class CacheGetFloat(AsyncUDFBase[CacheGetFloatArguments, float]):
    timeout = 5.0

    async def async_execute(
        self, execution_context: ExecutionContext, arguments: CacheGetFloatArguments
    ) -> float:
        if all(arguments.when_all) is not True:
            return arguments.default
        return await async_cache_client.get_float(arguments.key, arguments.default)


class IncrementWindow(AsyncUDFBase[IncrementWindowArguments, int]):
    timeout = 5.0

    async def async_execute(
        self, execution_context: ExecutionContext, arguments: IncrementWindowArguments
    ) -> int:
        if all(arguments.when_all) is False:
            return 0
        return await async_cache_client.increment_window(
            arguments.key, arguments.window_seconds, arguments.max_ttl_seconds
        )


class GetWindowCount(AsyncUDFBase[CacheWindowArgumentsBase, int]):
    timeout = 5.0

    async def async_execute(
        self, execution_context: ExecutionContext, arguments: CacheWindowArgumentsBase
    ) -> int:
        if all(arguments.when_all) is False:
            return 0
        return await async_cache_client.get_window_count(arguments.key, arguments.window_seconds)
