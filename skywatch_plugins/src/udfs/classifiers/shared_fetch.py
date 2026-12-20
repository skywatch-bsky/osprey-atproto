# pattern: Imperative Shell
"""Short-TTL memo + per-key single-flight, shared by the remote classifier
backends.

Two pieces of shared machinery:

- **Memo** (:class:`ScoreMemo`): a bounded ``OrderedDict`` of
  ``sha256(text)``-keyed results with a fixed TTL (30 s default) and a
  256-entry cap (front eviction) so a long-lived worker's RSS cannot grow
  with distinct-post cardinality. An ``OrderedDict`` is required, not a
  nice-to-have: eviction repeatedly deletes from the front, and a compact
  dict's ``next(iter(d))`` degrades quadratically over accumulated
  tombstones (an OrderedDict's linked list keeps it O(1)). All memo access
  runs under a ``threading.Lock``: the check-then-act sequences are
  compound, and GIL-atomic single dict operations do not make them safe
  against a concurrent expiry-pop racing eviction. The lock stays a
  ``threading.Lock`` (not asyncio): every guarded section is synchronous
  with no ``await`` inside, and the async executor runs UDFs on a single
  event-loop thread.

- **Single-flight** (:class:`SingleFlight`): a per-key in-flight future map
  for concurrent sibling invocations. Registration and lookup contain no
  ``await`` between check and store, so on the single event-loop thread they
  are atomic without a lock; futures are only ever resolved with
  ``set_result`` (never cancelled), and awaiters wrap them in
  ``asyncio.shield`` so a cancelled sibling cannot cancel the shared future
  the owner will resolve. Only the exception TYPE is ever logged — its text
  could embed the endpoint URL or payload paths.

Key policy is backend-specific BY CONTRACT (the helpers are key-agnostic;
backends build keys with the builders below):

- ``http`` and ``systemone`` answer ALL kinds in one request, so their key
  is ``kind_shared_key(classifier_id, text_sha)`` and the cached value is
  the full kind→score map — sibling ``score_kind`` invocations share one
  request.
- ``llm`` asks each kind as its own question (its own query), so its key is
  ``kind_specific_key(classifier_id, kind, text_sha)`` and sibling kinds
  deliberately do NOT share a request; only same-kind siblings share.

Failures are never memoized. Only caller cancellation propagates out of
:meth:`SingleFlight.run`; every other fetch failure resolves to ``None``
(fail-open) for the owner AND every awaiting sibling.
"""

import asyncio
import hashlib
import logging
import threading
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from typing import Any

logger = logging.getLogger(__name__)

MEMO_TTL_SECONDS = 30.0
MEMO_MAX_ENTRIES = 256


def _safe_log(level: int, message: str, *args: object) -> None:
    """Log without ever raising: observability must not alter the outcome."""
    try:
        logger.log(level, message, *args)
    except Exception:
        pass


def text_sha256(text: str) -> str:
    """Stable memo key for ``text`` (never store raw post text as a key)."""
    return hashlib.sha256(text.encode('utf-8', errors='replace')).hexdigest()


def kind_shared_key(classifier_id: str, text_sha: str) -> tuple[str, str]:
    """Memo/single-flight key for backends where ONE request answers all
    kinds (``http``, ``systemone``). Cached value: the kind→score map."""
    return (classifier_id, text_sha)


def kind_specific_key(classifier_id: str, kind: str, text_sha: str) -> tuple[str, str, str]:
    """Memo/single-flight key for backends where each kind is its own
    question (``llm``). Sibling kinds deliberately do not share a request."""
    return (classifier_id, kind, text_sha)


class ScoreMemo:
    """Bounded, TTL'd, lock-guarded result memo (see module docstring)."""

    def __init__(
        self,
        *,
        ttl_seconds: float = MEMO_TTL_SECONDS,
        max_entries: int = MEMO_MAX_ENTRIES,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._ttl_seconds = ttl_seconds
        self._max_entries = max_entries
        self._clock = clock
        self._entries: OrderedDict[Any, tuple[float, Any]] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key: Any) -> Any | None:
        """Return the cached value, or None when absent or expired.
        Expired entries are popped on read."""
        now = self._clock()
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            expiry, value = entry
            if expiry <= now:
                self._entries.pop(key, None)
                return None
            return value

    def put(self, key: Any, value: Any) -> None:
        """Insert with a fresh fixed TTL; pop-then-reinsert keeps insertion
        order aligned with expiry order (constant TTL), and the size cap
        evicts from the front."""
        expiry = self._clock() + self._ttl_seconds
        with self._lock:
            self._entries.pop(key, None)
            self._entries[key] = (expiry, value)
            while len(self._entries) > self._max_entries:
                self._entries.popitem(last=False)

    def clear(self) -> None:
        """Drop every entry (process-reset / test seam)."""
        with self._lock:
            self._entries.clear()


class SingleFlight:
    """Per-key single-flight future map in front of a fetch callable.

    ``run(key, fetch)`` returns the memoized value when present; otherwise it
    lets the first caller for ``key`` run ``fetch`` while concurrent siblings
    await the owner's shared future. The fetch is fail-open by contract and
    returns ``None`` on failure; this layer adds a belt-and-braces guard that
    converts an infrastructure surprise into ``None`` too, logging only the
    exception type (never its text, which could carry endpoints or keys).

    Owner cancellation propagates to the caller, resolves the shared future
    with ``None`` (awaiting siblings fail open instead of hanging on a future
    that never resolves), and leaves the map clean so the next invocation
    starts a fresh attempt.
    """

    def __init__(self, *, memo: ScoreMemo | None = None, log_name: str = 'ClassifierScore'):
        self._memo = memo
        self._log_name = log_name
        self._inflight: dict[Any, asyncio.Future[Any]] = {}

    async def run(self, key: Any, fetch: Callable[[], Awaitable[Any | None]]) -> Any | None:
        """Memo-first, single-flight wrapper around one fetch call."""
        if self._memo is not None:
            memoized = self._memo.get(key)
            if memoized is not None:
                return memoized

        existing = self._inflight.get(key)
        if existing is not None:
            # A cancelled sibling await must not cancel the shared future
            # the owner will resolve.
            return await asyncio.shield(existing)

        future: asyncio.Future[Any | None] = asyncio.get_running_loop().create_future()
        # No await between the registration check above and this store: on
        # the single event-loop thread the check-then-act is atomic.
        self._inflight[key] = future
        try:
            value = await fetch()
        except asyncio.CancelledError:
            # External cancellation propagates to the caller; awaiting
            # siblings fail open instead of hanging on a future that
            # never resolves.
            if not future.done():
                future.set_result(None)
            self._inflight.pop(key, None)
            raise
        except Exception as exc:
            # fetch is fail-open by contract; this is a belt-and-braces
            # guard for infrastructure surprises. Only the exception type is
            # logged — its text could embed the endpoint URL or payload paths.
            _safe_log(
                logging.WARNING,
                '%s: inference failed, failing open (exception=%s)',
                self._log_name,
                type(exc).__name__,
            )
            value = None

        if self._inflight.get(key) is future:
            self._inflight.pop(key, None)
        if value is not None and self._memo is not None:
            self._memo.put(key, value)
        if not future.done():
            future.set_result(value)
        return value
