# pattern: Functional Core (test doubles + async harness helpers; no external I/O)
"""Shared async test machinery for the #45 async plugin ports.

``FakeAsyncCacheClient`` stands in for ``udfs.cache.async_cache_client`` at the
module seam (``monkeypatch.setattr(module, 'async_cache_client', fake)``), the
same pattern the sync tests use for ``cache_client``.

``run_responsive`` is the event-loop-blocking guard behind AC.4: it runs the
awaitable under a tight ``asyncio.wait_for`` bound while a heartbeat task
repeatedly yields to the loop and records progress. A UDF that blocks the loop
synchronously cannot let the heartbeat advance, so the wait_for deadline fires
and the failure names the stall rather than hanging the suite.
"""

import asyncio
import time
from typing import Any, Dict, List, Optional, Tuple

import pytest


class FakeAsyncCacheClient:
    """In-memory stand-in for ``udfs.cache.AsyncCacheClient``.

    Implements the full async surface (``set``/``get_str``/``get_int``/
    ``get_float``/``increment_window``/``get_window_count``) plus
    ``initialized`` so tests can simulate the uninitialized-client and
    Redis-down degradation paths without a server. Every method yields to the
    loop (``asyncio.sleep(0)``) so the heartbeat harness observes realistic
    scheduling.
    """

    def __init__(self, *, initialized: bool = True) -> None:
        self.initialized = initialized
        self.values: Dict[str, Any] = {}
        self.windows: Dict[str, List[Tuple[float, float]]] = {}
        self._now = time.monotonic
        self.raw_values: dict[str, tuple[bytes, float]] = {}
        self.ops: list[tuple[Any, ...]] = []

    def _raw_get(self, key: str) -> bytes | None:
        entry = self.raw_values.get(key)
        if entry is None:
            return None
        value, expires_at = entry
        if expires_at <= self._now():
            del self.raw_values[key]
            return None
        return value

    async def get_raw(self, key: str) -> bytes | None:
        await asyncio.sleep(0)
        self.ops.append(('get_raw', key))
        return self._raw_get(key) if self.initialized else None

    async def set_raw(self, key: str, val: Any, ttl_seconds: int, nx: bool = False) -> bool | None:
        await asyncio.sleep(0)
        self.ops.append(('set_raw', key, val, ttl_seconds, nx))
        if not self.initialized:
            return None
        if nx and self._raw_get(key) is not None:
            return False
        value = val if isinstance(val, bytes) else str(val).encode()
        self.raw_values[key] = (value, self._now() + ttl_seconds)
        return True

    async def delete(self, key: str) -> None:
        await asyncio.sleep(0)
        self.ops.append(('delete', key))
        if self.initialized:
            self.raw_values.pop(key, None)

    async def eval(self, script: str, keys: Any, args: Any) -> int | None:
        from services.label_cache import FILL_SCRIPT, INVALIDATE_SCRIPT, READ_DEADLINE_SCRIPT

        await asyncio.sleep(0)
        self.ops.append(('eval', tuple(keys), tuple(args)))
        if not self.initialized:
            return None
        if script == READ_DEADLINE_SCRIPT:
            return int(self._now() * 1000) + int(args[0])
        generation, rows = keys
        if script == FILL_SCRIPT:
            current = self._raw_get(generation)
            if current is None or current != args[0]:
                return 0
            remaining = (int(args[2]) - int(self._now() * 1000)) / 1000
            if self._raw_get(rows) is not None:
                remaining = min(remaining, self.raw_values[rows][1] - self._now())
            if remaining <= 0:
                return 0
            self.raw_values[rows] = (args[1], self._now() + remaining)
            return 1
        if script == INVALIDATE_SCRIPT:
            self.raw_values[generation] = (args[0], self._now() + int(args[1]))
            self.raw_values.pop(rows, None)
            return 1
        raise AssertionError('unexpected cache script')

    async def set(self, key: str, val: Any, ttl_seconds: float = 0) -> None:
        await asyncio.sleep(0)
        if not self.initialized:
            return
        self.values[key] = val

    async def get_str(self, key: str, default: str = '') -> str:
        await asyncio.sleep(0)
        if not self.initialized:
            return default
        val = self.values.get(key)
        if val is None:
            return default
        return str(val)

    async def get_int(self, key: str, default: int = 0) -> int:
        await asyncio.sleep(0)
        if not self.initialized:
            return default
        val = self.values.get(key)
        if val is None:
            return default
        return int(val)

    async def get_float(self, key: str, default: float = 0.0) -> float:
        await asyncio.sleep(0)
        if not self.initialized:
            return default
        val = self.values.get(key)
        if val is None:
            return default
        return float(val)

    async def increment_window(
        self,
        key: str,
        window_seconds: float,
        max_ttl_seconds: Optional[float] = None,
        max_events_cap: int = 10_000,
    ) -> int:
        await asyncio.sleep(0)
        if not self.initialized:
            return 0
        now = time.time()
        entries = self.windows.setdefault(key, [])
        entries[:] = [(ts, n) for ts, n in entries if now - ts <= window_seconds]
        count = sum(n for _, n in entries) + 1
        entries.append((now, 1))
        return count

    async def get_window_count(self, key: str, window_seconds: float) -> int:
        await asyncio.sleep(0)
        if not self.initialized:
            return 0
        now = time.time()
        entries = self.windows.get(key, [])
        return sum(n for ts, n in entries if now - ts <= window_seconds)


@pytest.fixture
def fake_async_cache() -> FakeAsyncCacheClient:
    return FakeAsyncCacheClient()


async def run_responsive(awaitable: Any, *, timeout: float = 2.0) -> Any:
    """Await ``awaitable`` under a tight deadline and prove loop liveness.

    A heartbeat task yields to the loop every few milliseconds and timestamps
    each beat. After the operation completes, the harness asserts the loop was
    actually serviced while the code under test ran: the heartbeat must have
    beaten repeatedly, and no scheduling gap may exceed ``max_gap``. A
    coroutine that blocks the loop thread synchronously starves the heartbeat,
    so the gap bound (not just the deadline) catches it.

    Raises ``asyncio.TimeoutError`` on deadline overrun and ``RuntimeError``
    when the heartbeat proves the loop was starved.
    """
    loop = asyncio.get_running_loop()
    beats: list[float] = [loop.time()]

    async def _heartbeat() -> None:
        while True:
            await asyncio.sleep(0)
            beats.append(loop.time())
            await asyncio.sleep(0.005)

    heartbeat = asyncio.create_task(_heartbeat())
    started = loop.time()
    op_error: BaseException | None = None
    result: Any = None
    try:
        result = await asyncio.wait_for(awaitable, timeout=timeout)
    except BaseException as exc:  # noqa: BLE001 — re-raised after diagnosis
        op_error = exc
    finally:
        heartbeat.cancel()
        try:
            await heartbeat
        except asyncio.CancelledError:
            pass
    # The operation-completion instant is itself a beat: a blocking tail that
    # starves the final stretch shows up as last-heartbeat → completion gap.
    # Liveness is evaluated on BOTH paths — a wrapped exception must not skip
    # the diagnosis.
    beats.append(loop.time())

    elapsed = loop.time() - started
    ticks = len(beats) - 1  # exclude the pre-operation beat
    min_expected = max(1, int(elapsed / 0.05))  # 10x safety margin over the 5ms tick
    starved = ticks < min_expected
    max_gap = max((b - a for a, b in zip(beats, beats[1:])), default=0.0)
    if max_gap > 0.1:
        starved = True

    if starved:
        detail = (
            f'event loop starvation detected: {ticks} heartbeat beats, max gap '
            f'{max_gap:.3f}s over {elapsed:.3f}s; the code under test blocked '
            'the loop thread'
        )
        if op_error is not None:
            raise RuntimeError(detail) from op_error
        raise RuntimeError(detail)

    if op_error is not None:
        raise op_error
    return result


@pytest.fixture
def responsive_runner():
    return run_responsive
