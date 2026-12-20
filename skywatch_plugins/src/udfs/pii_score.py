"""Remote Roblox PII classifier scorer for post text (shadow phase).

``SkywatchPiiScore`` scores post text with ``Roblox/roblox-pii-classifier-v2``
(XLM-RoBERTa-large, ~0.6B parameters, F32) — a multi-label classifier with
three sigmoid outputs hosted behind a remote HTTP inference service:

- index 0 ``privacy_asking_for_pii``        (recommended threshold 0.60)
- index 1 ``privacy_giving_pii``            (recommended threshold 0.55)
- index 2 ``privacy_directing_off_platform`` (recommended threshold 0.10)

The training domain is Roblox chat, not Bluesky: scores are indicative only
until backtested against network data. The input format (fixed instruction
prefix, speaker-anonymized multi-turn history, ``</s>``-joined turns,
512-token left-truncated packing) is handled by the scoring service, not
this UDF — for single Bluesky posts the service receives the target message
only with empty history.

HTTP contract (this defines what the scoring service must implement):

- ``POST`` to the URL in ``OSPREY_PII_ENDPOINT`` (the eventual deployment
  target is an HTTPS scoring endpoint configured out of band; never
  hardcoded here).
- Headers: ``Content-Type: application/json`` and, when ``OSPREY_PII_API_KEY``
  is set, ``Authorization: Bearer <OSPREY_PII_API_KEY>`` (the shield
  convention — header omitted when unset).
- Request JSON: ``{"text": "<post text>"}``.
- Response: HTTP 200 with JSON ``{"asking_pii": <float>, "giving_pii":
  <float>, "off_platform": <float>}`` — each field the sigmoid output for
  the correspondingly indexed label, finite and within [0.0, 1.0].
- Anything else (non-2xx status, undecodable body, missing/non-numeric/
  out-of-range fields) fails open: the UDF returns ``None``.

One HTTP call per post: the rule invokes the UDF once per ``score_kind``
('asking' | 'giving' | 'off_platform') because SML cannot index numeric
lists, so every fetch goes through a short-TTL in-process memo plus a
per-key single-flight future map (see ``_scores_for``) — sequential sibling
invocations hit the memo and concurrent ones share the owner's in-flight
request. Model scores are deterministic per text, so sharing is sound.

Fail-open posture (mirrors ``SkywatchHateScore``): an unset endpoint leaves
the UDF inert, and every transport/HTTP/parse failure returns ``None``
instead of raising — a down scoring service can never break rule
evaluation. This deviates from ``AnalyzeToxicity``'s ``raise_for_status``
propagation deliberately: the hate/toxicity post path must stay live while
the shadow endpoint is unstable.

Budgets: 10 s aiohttp client timeout (``_HTTP_TIMEOUT_SECONDS``) inside a
15 s class budget (``timeout``) — the async executor wraps each execution
in ``asyncio.timeout(type(udf).timeout)``; see
``tests/udfs/test_async_udf_timeout_budgets.py``.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import threading
import time
from collections import OrderedDict
from typing import Any, Dict, List, Optional, Tuple

import aiohttp
from osprey.async_worker.adaptor.interfaces import AsyncUDFBase
from osprey.engine.executor.execution_context import ExecutionContext
from osprey.engine.udf.arguments import ArgumentsBase
from osprey.worker.lib.singletons import CONFIG
from shared.async_http import get_shared_session
from shared.metrics import prom_metrics

logger = logging.getLogger(__name__)

# 10 s client budget plus margin; class budget below must stay >= this + slack.
_HTTP_TIMEOUT_SECONDS = 10.0

# Async executor budget: 10 s client + margin (mirrors AnalyzeToxicity).
_CLASS_TIMEOUT = 15.0

# score_kind -> response field / label index. The rule passes one of these
# per invocation; together the three invocations surface all three scores.
_KIND_TO_INDEX: Dict[str, int] = {
    'asking': 0,
    'giving': 1,
    'off_platform': 2,
}
_RESPONSE_FIELDS: Tuple[str, str, str] = ('asking_pii', 'giving_pii', 'off_platform')

# Execution outcomes (Prometheus label values).
OUTCOME_SCORE = 'score'
OUTCOME_SKIPPED_UNCONFIGURED = 'skipped_unconfigured'
OUTCOME_SKIPPED_EMPTY_TEXT = 'skipped_empty_text'
OUTCOME_SKIPPED_WHEN_ALL_FALSE = 'skipped_when_all_false'
OUTCOME_SKIPPED_INVALID_KIND = 'skipped_invalid_kind'
OUTCOME_INFERENCE_ERROR = 'inference_error'

# In-process memo in front of the HTTP fetch: sha256(text) ->
# (expiry, scores). Bounded by front eviction in ``_memo_put`` so a
# long-lived worker's RSS cannot grow with distinct-post cardinality. An
# OrderedDict is required, not a nice-to-have: eviction repeatedly deletes
# from the front, and a compact dict's ``next(iter(d))`` degrades
# quadratically over accumulated tombstones (an OrderedDict's linked list
# keeps it O(1)) — see resolve_host_ips for the reference pattern. All memo
# access runs under ``_MEMO_LOCK``: the check-then-act sequences here are
# compound, and GIL-atomic single dict operations do not make them safe
# against a concurrent expiry-pop racing eviction. HTTP I/O happens outside
# the lock. The lock stays a ``threading.Lock`` (not asyncio): every guarded
# section is synchronous with no ``await`` inside, and the async executor
# runs UDFs on a single event-loop thread.
_MEMO_TTL_SECONDS = 30.0
_MEMO_MAX_ENTRIES = 256
_memo: 'OrderedDict[str, Tuple[float, Tuple[float, float, float]]]' = OrderedDict()
_MEMO_LOCK = threading.Lock()

# Per-key single-flight map for concurrent sibling invocations (the rule's
# three score_kind calls may be scheduled concurrently). Registration and
# lookup contain no ``await`` between check and store, so on the single
# event-loop thread they are atomic without a lock; futures are only ever
# resolved with ``set_result`` (never cancelled), and awaiters wrap them in
# ``asyncio.shield`` so a cancelled sibling cannot cancel the shared future.
_INFLIGHT: Dict[str, 'asyncio.Future[Optional[Tuple[float, float, float]]]'] = {}


def _safe_log(level: int, message: str, *args: Any) -> None:
    """Log without ever raising: observability must not alter the outcome."""
    try:
        logger.log(level, message, *args)
    except Exception:
        pass


def _publish(outcome: str) -> None:
    try:
        prom_metrics.pii_score_evaluations.labels(outcome=outcome).inc()
    except Exception:
        _safe_log(logging.WARNING, 'SkywatchPiiScore: metric reporting failed')


def _parse_scores(payload: Any) -> Optional[Tuple[float, float, float]]:
    """Validate the response payload and return the three scores, or ``None``.

    Every field must be present, numeric (bools excluded), finite, and within
    [0.0, 1.0] — sigmoid outputs. Anything else is an unusable response.
    """
    if not isinstance(payload, dict):
        return None
    values: List[float] = []
    for field in _RESPONSE_FIELDS:
        raw = payload.get(field)
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            return None
        value = float(raw)
        if not math.isfinite(value) or value < 0.0 or value > 1.0:
            return None
        values.append(value)
    return (values[0], values[1], values[2])


def _memo_key(text: str) -> str:
    return hashlib.sha256(text.encode('utf-8', errors='replace')).hexdigest()


def _memo_get(key: str) -> Optional[Tuple[float, float, float]]:
    now = time.monotonic()
    with _MEMO_LOCK:
        entry = _memo.get(key)
        if entry is None:
            return None
        expiry, scores = entry
        if expiry <= now:
            _memo.pop(key, None)
            return None
        return scores


def _memo_put(key: str, scores: Tuple[float, float, float]) -> None:
    """Insert with a fresh fixed TTL; pop-then-reinsert keeps insertion order
    aligned with expiry order (constant TTL), and the size cap evicts from
    the front."""
    expiry = time.monotonic() + _MEMO_TTL_SECONDS
    with _MEMO_LOCK:
        _memo.pop(key, None)
        _memo[key] = (expiry, scores)
        while len(_memo) > _MEMO_MAX_ENTRIES:
            _memo.popitem(last=False)


class SkywatchPiiScoreArguments(ArgumentsBase):
    text: str
    """The post text to score (the scoring service adds the instruction prefix and empty chat history)."""

    score_kind: str
    """Which sigmoid output to return: 'asking' (privacy_asking_for_pii), 'giving' (privacy_giving_pii), or 'off_platform' (privacy_directing_off_platform). The three sibling invocations share one HTTP call."""

    when_all: List[bool]
    """Scoring runs only when all of the boolean values in this list are True."""


class SkywatchPiiScore(AsyncUDFBase[SkywatchPiiScoreArguments, Optional[float]]):
    """Return one Roblox-PII sigmoid score for ``text`` selected by ``score_kind``.

    Inert while ``OSPREY_PII_ENDPOINT`` is unset (same posture as the
    Shieldstral rules). Fail-open on every fetch/validation failure.
    """

    # 10 s client budget plus margin.
    timeout = _CLASS_TIMEOUT

    def __init__(self, validation_context: 'Any', arguments: SkywatchPiiScoreArguments):
        super().__init__(validation_context, arguments)

        self.endpoint: Optional[str] = None
        self.api_key: Optional[str] = None
        try:
            config = CONFIG.instance()
            self.endpoint = config.get_optional_str('OSPREY_PII_ENDPOINT')
            self.api_key = config.get_optional_str('OSPREY_PII_API_KEY')
        except Exception:
            # Unreadable config leaves the UDF inert, matching the unset-env
            # posture; the executor-visible behavior is identical.
            pass

    async def async_execute(
        self, execution_context: ExecutionContext, arguments: SkywatchPiiScoreArguments
    ) -> Optional[float]:
        # Cheap guards first: zero side effects, no HTTP, no executor work.
        if not self.endpoint:
            _publish(OUTCOME_SKIPPED_UNCONFIGURED)
            return None

        if not arguments.text:
            _publish(OUTCOME_SKIPPED_EMPTY_TEXT)
            return None

        if not all(arguments.when_all):
            _publish(OUTCOME_SKIPPED_WHEN_ALL_FALSE)
            return None

        index = _KIND_TO_INDEX.get(arguments.score_kind)
        if index is None:
            _publish(OUTCOME_SKIPPED_INVALID_KIND)
            return None

        scores = await self._scores_for(arguments.text)
        if scores is None:
            _publish(OUTCOME_INFERENCE_ERROR)
            return None

        try:
            prom_metrics.pii_score_evaluations.labels(outcome=OUTCOME_SCORE).inc()
            prom_metrics.pii_score.labels(kind=arguments.score_kind).observe(scores[index])
        except Exception:
            _safe_log(logging.WARNING, 'SkywatchPiiScore: metric reporting failed')
        return scores[index]

    async def _scores_for(self, text: str) -> Optional[Tuple[float, float, float]]:
        """Fetch all three scores for ``text`` — memo first, then single-flight HTTP.

        The rule calls this once per score_kind; the memo and the in-flight
        future map collapse the siblings to one HTTP request whether the
        executor schedules them sequentially or concurrently. Failures are
        never memoized.
        """
        key = _memo_key(text)

        memoized = _memo_get(key)
        if memoized is not None:
            return memoized

        existing = _INFLIGHT.get(key)
        if existing is not None:
            # shield: a cancelled sibling await must not cancel the shared
            # future the owner will resolve.
            return await asyncio.shield(existing)

        future: 'asyncio.Future[Optional[Tuple[float, float, float]]]' = asyncio.get_running_loop().create_future()
        # No await between the registration check above and this store: on
        # the single event-loop thread the check-then-act is atomic.
        _INFLIGHT[key] = future
        try:
            scores = await self._fetch_scores(text)
        except asyncio.CancelledError:
            # External cancellation propagates to the caller; awaiting
            # siblings fail open instead of hanging on a future that
            # never resolves.
            if not future.done():
                future.set_result(None)
            _INFLIGHT.pop(key, None)
            raise
        except Exception as exc:
            # _fetch_scores is fail-open by contract; this is a
            # belt-and-braces guard for infrastructure surprises. Only the
            # exception type is logged — its text could embed the endpoint
            # URL or payload paths.
            _safe_log(
                logging.WARNING,
                'SkywatchPiiScore: inference failed, failing open (exception=%s)',
                type(exc).__name__,
            )
            scores = None

        if _INFLIGHT.get(key) is future:
            _INFLIGHT.pop(key, None)
        if scores is not None:
            _memo_put(key, scores)
        if not future.done():
            future.set_result(scores)
        return scores

    async def _fetch_scores(self, text: str) -> Optional[Tuple[float, float, float]]:
        """One POST round trip; never raises except on cancellation."""
        endpoint = self.endpoint
        if endpoint is None:
            return None
        headers = {'Content-Type': 'application/json', 'User-Agent': 'skywatch-osprey-pii/1.0'}
        if self.api_key:
            headers['Authorization'] = f'Bearer {self.api_key}'

        started = time.monotonic()
        try:
            session = await get_shared_session()
            async with session.post(
                endpoint,
                json={'text': text},
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=_HTTP_TIMEOUT_SECONDS),
            ) as response:
                if response.status < 200 or response.status >= 300:
                    _safe_log(
                        logging.WARNING,
                        'SkywatchPiiScore: scoring service returned HTTP %d, failing open',
                        response.status,
                    )
                    return None
                try:
                    payload = await response.json()
                except ValueError, aiohttp.ContentTypeError:
                    _safe_log(logging.WARNING, 'SkywatchPiiScore: response body is not JSON, failing open')
                    return None
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _safe_log(
                logging.WARNING,
                'SkywatchPiiScore: scoring service request failed, failing open (exception=%s)',
                type(exc).__name__,
            )
            return None

        scores = _parse_scores(payload)
        if scores is None:
            _safe_log(logging.WARNING, 'SkywatchPiiScore: scoring service response failed validation, failing open')
            return scores

        try:
            duration = time.monotonic() - started
            if math.isfinite(duration) and duration >= 0:
                prom_metrics.pii_score_inference_duration_seconds.observe(duration)
        except Exception:
            _safe_log(logging.WARNING, 'SkywatchPiiScore: metric reporting failed')
        return scores
