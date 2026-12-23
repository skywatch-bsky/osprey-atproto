# pattern: Imperative Shell
"""Shared per-loop aiohttp client session accessor.

The async worker runs one event loop per process (issue #44 runtime), so one
``ClientSession`` per running loop gives keep-alive connection reuse to every
HTTP-backed UDF/service without cross-loop leakage. Sessions are created
lazily under a per-loop lock (concurrent first uses race to one session) and
keyed weakly by loop so abandoned test loops do not pin them.

Callers that need a specific budget pass ``timeout=aiohttp.ClientTimeout(...)``
per request; the session-level timeout is only a safety net. ``trust_env``
stays off: plugin processes must not route through ambient proxy environment
variables (mirrors ``verify.py``'s per-fetch ``trust_env=False`` requirement).
"""

import asyncio
import weakref
from typing import Optional

import aiohttp

_SESSION_TIMEOUT_SAFETY_NET = 60.0

_sessions: 'weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, aiohttp.ClientSession]' = (
    weakref.WeakKeyDictionary()
)
_locks: 'weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock]' = (
    weakref.WeakKeyDictionary()
)


def _lock_for(loop: asyncio.AbstractEventLoop) -> asyncio.Lock:
    lock = _locks.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _locks[loop] = lock
    return lock


async def get_shared_session() -> aiohttp.ClientSession:
    """Return the calling loop's shared session, creating it on first use."""
    loop = asyncio.get_running_loop()
    session: Optional[aiohttp.ClientSession] = _sessions.get(loop)
    if session is not None and not session.closed:
        return session
    async with _lock_for(loop):
        session = _sessions.get(loop)
        if session is None or session.closed:
            session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=_SESSION_TIMEOUT_SAFETY_NET),
                trust_env=False,
            )
            _sessions[loop] = session
    return session
