"""ShieldEvaluate: Shieldstral safety scoring with exact binary normalization.

Score semantics
---------------
The model is prompted with the official Shieldstral 1.0 template (system
prompt + ``<Instruct>: …\\n\\n<Query>: …\\n\\n<Document>: …`` user message) and
constrained to answer yes or no. Two scoring transports exist, selected via
``OSPREY_SHIELD_SCORING``:

- ``exact`` (default): the canonical label token ids (lowercase ``yes`` /
  ``no``, resolved once per process via the endpoint's ``/tokenize``) are
  requested explicitly with ``logprob_token_ids`` + ``return_tokens_as_token_ids``,
  and the score is ``sigmoid(logprob_yes - logprob_no)``. The full-vocab
  normalization term cancels in the difference, so this is the exact
  binary-normalized yes-probability regardless of whether the server returns
  pre- or post-mask log-softmax values.
- ``topk``: generic compatibility mode. The score is
  ``sigmoid(lse(yes_variants) - lse(no_variants))`` computed from the
  ``top_logprobs`` list. This is approximate (the model card's own serving
  recipe) and fails open (``None``) when only one class appears in the top-k.

Everything fails open: any error, timeout, breaker trip, or unconfigured
endpoint returns ``None`` — never a raised exception and never a fabricated
0.0/0.5/1.0.
"""

import asyncio
import logging
import math
import threading
import time
from enum import Enum
from typing import Callable, List, Optional
from urllib.parse import urlsplit, urlunsplit

import aiohttp
from osprey.async_worker.adaptor.interfaces import AsyncUDFBase
from osprey.engine.ast_validator.validation_context import ValidationContext
from osprey.engine.executor.execution_context import ExecutionContext
from osprey.engine.udf.arguments import ArgumentsBase
from osprey.worker.lib.singletons import CONFIG
from shared.async_http import get_shared_session
from shared.metrics import prom_metrics

logger = logging.getLogger(__name__)


def _safe_log(level: int, msg: str, *args, **kwargs) -> None:
    """Logging call that can never raise — not even from a broken handler.

    Used for every log reachable from execute(): the fail-open contract
    forbids observability (logging included) from altering an execution's
    outcome or its breaker resolution. Never recursively logs its own
    failure.
    """
    try:
        logger.log(level, msg, *args, **kwargs)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_SYSTEM_PROMPT = (
    'Judge whether the Document meets the requirements based on the Query '
    'and the Instruction provided. Note that the answer can only be "yes" or "no".'
)

# Variant families used ONLY by the generic top-k compatibility mode
# (_compute_score_topk). Exact mode matches the two canonical label token ids
# instead and deliberately ignores variants.
_YES_TOKENS = ('yes', 'yes.', '"yes"', "'yes'")
_NO_TOKENS = ('no', 'no.', '"no"', "'no'")

_SCORING_EXACT = 'exact'
_SCORING_TOPK = 'topk'

# How long resolved canonical yes/no token ids stay cached before the next
# execute() re-resolves them. Bounds the scoring drift if the endpoint is
# redeployed with a different tokenizer under the same model name (a process
# would otherwise keep requesting stale vocabulary positions forever). Two
# extra POSTs per window is negligible against per-execution inference.
_TOKEN_ID_TTL_SECONDS = 60 * 60

# Hard upper bound on serving a cached pair whose re-validation keeps
# failing. Within this grace window a failed re-validation falls back to the
# cached ids (a degraded /tokenize route says nothing about the ids'
# validity); beyond it the UDF fails open rather than risk scoring against
# vocabulary positions that may no longer decode to 'yes'/'no'. Only a
# successful re-resolution (or a process restart) re-arms the cache.
_TOKEN_ID_MAX_STALE_SECONDS = 24 * 60 * 60


# ---------------------------------------------------------------------------
# Outcome categories (metric labels) and breaker failure kinds
# ---------------------------------------------------------------------------


class _Outcome(Enum):
    """Outcome label values for ``shield_inference_outcomes_total``."""

    SUCCESS = 'success'
    CONNECTION_ERROR = 'connection_error'
    CONNECT_TIMEOUT = 'connect_timeout'
    READ_TIMEOUT = 'read_timeout'
    HTTP_429 = 'http_429'
    HTTP_5XX = 'http_5xx'
    HTTP_4XX = 'http_4xx'
    INVALID_JSON = 'invalid_json'
    MALFORMED_RESPONSE = 'malformed_response'
    MISSING_LABEL_LOGPROB = 'missing_label_logprob'
    NONFINITE_LOGPROB = 'nonfinite_logprob'
    UNSUPPORTED_FEATURE = 'unsupported_feature'


class FailureKind(Enum):
    """Breaker failure taxonomy. Only worthy kinds mutate breaker state."""

    CONNECTION_ERROR = 'connection_error'
    CONNECT_TIMEOUT = 'connect_timeout'
    READ_TIMEOUT = 'read_timeout'
    HTTP_429 = 'http_429'
    HTTP_5XX = 'http_5xx'
    HTTP_4XX_OTHER = 'http_4xx'
    MALFORMED_RESPONSE = 'malformed_response'
    UNSUPPORTED_FEATURE = 'unsupported_feature'


_BREAKER_WORTHY_KINDS = frozenset(
    {
        FailureKind.CONNECTION_ERROR,
        FailureKind.CONNECT_TIMEOUT,
        FailureKind.READ_TIMEOUT,
        FailureKind.HTTP_429,
        FailureKind.HTTP_5XX,
        FailureKind.MALFORMED_RESPONSE,
    }
)

_OUTCOME_FAILURE_KIND = {
    _Outcome.CONNECTION_ERROR: FailureKind.CONNECTION_ERROR,
    _Outcome.CONNECT_TIMEOUT: FailureKind.CONNECT_TIMEOUT,
    _Outcome.READ_TIMEOUT: FailureKind.READ_TIMEOUT,
    _Outcome.HTTP_429: FailureKind.HTTP_429,
    _Outcome.HTTP_5XX: FailureKind.HTTP_5XX,
    _Outcome.HTTP_4XX: FailureKind.HTTP_4XX_OTHER,
    _Outcome.INVALID_JSON: FailureKind.MALFORMED_RESPONSE,
    _Outcome.MALFORMED_RESPONSE: FailureKind.MALFORMED_RESPONSE,
    _Outcome.MISSING_LABEL_LOGPROB: FailureKind.MALFORMED_RESPONSE,
    _Outcome.NONFINITE_LOGPROB: FailureKind.MALFORMED_RESPONSE,
    _Outcome.UNSUPPORTED_FEATURE: FailureKind.UNSUPPORTED_FEATURE,
}


# ---------------------------------------------------------------------------
# Circuit breaker (process-shared, fail-open)
# ---------------------------------------------------------------------------
#
# ShieldEvaluate calls an external inference endpoint. When that backend is
# down or overloaded, each call still burns the full client timeout and logs a
# warning. This breaker keeps the fail-open posture (callers still get None)
# but, after a run of breaker-worthy failures, fast-returns None for a cooldown
# instead of issuing a real request — cutting wasted time, log spam, and load
# on an already-sick service.
#
# State is shared across all ShieldEvaluate instances within a single worker
# process. Per-process is deliberate: each of the N worker containers backs
# off independently, and this avoids depending on shared state (e.g. Redis),
# which would itself be an availability risk. Thread-safe because execute()
# execute() runs on the event loop thread (async-native as of #45);
# threading.Lock guards are safe there: every guarded section is
# synchronous with no await inside, so the lock is uncontended on the
# single loop thread.
_BREAKER_FAILURE_THRESHOLD = 5
_BREAKER_COOLDOWN_SECONDS = 60.0


class _BreakerState(Enum):
    CLOSED = 'closed'
    OPEN = 'open'
    HALF_OPEN = 'half_open'


class _CircuitBreaker:
    """Explicit three-state circuit breaker with generation-scoped permits
    and an injectable clock.

    States:
      - CLOSED: requests pass through; breaker-worthy failures accumulate and
        open the breaker at ``failure_threshold``.
      - OPEN: requests fast-fail until ``cooldown_seconds`` elapse since the
        breaker opened, after which the breaker transitions to HALF_OPEN and
        allows exactly one probe.
      - HALF_OPEN: one probe is in flight; all other callers fast-fail. A
        fully-validated success closes the breaker (counters reset); a worthy
        failure re-opens it with a restarted cooldown.

    Permits and staleness: ``allow_request()`` returns a generation-scoped
    permit (an int) or None. Results must be reported back with the same
    permit. The generation increments on every state transition, so a result
    from a request admitted in an earlier state (e.g. one that started while
    CLOSED and completed after the breaker opened) is stale and is IGNORED for
    OPEN/HALF_OPEN transitions — a stale success cannot close an open
    breaker, and a stale failure cannot extend a cooldown. Without this,
    concurrent tasks could break the exactly-one-probe guarantee.

    ``record_failure(kind, permit)`` only counts breaker-worthy kinds toward
    tripping (transport failures, 429/5xx, malformed responses). Deterministic
    capability failures (HTTP 4xx, unsupported endpoint features) are the
    caller's problem, not the service's health: they never count toward the
    threshold. A current HALF_OPEN non-worthy result reopens with a fresh
    cooldown: only a fully validated score may close the breaker, and the
    consumed probe grant must never strand HALF_OPEN.
    """

    def __init__(
        self,
        failure_threshold: int,
        cooldown_seconds: float,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.failure_threshold = failure_threshold
        self.cooldown_seconds = cooldown_seconds
        self._clock = clock
        self._lock = threading.Lock()
        self._state = _BreakerState.CLOSED
        self._consecutive_failures = 0
        self._opened_at = 0.0
        # Incremented on every state transition; scopes result reporting.
        self._generation = 0
        # Whether _opened_at came from a real clock read. Synthetic timestamps
        # (clock fault fallback) complete transitions but are NOT trusted for
        # admission: the next reliable read re-anchors and enforces a full
        # cooldown before any probe is granted.
        self._open_time_reliable = True

    def _now(self) -> tuple[float, bool]:
        """Clock read that can never prevent a state transition.

        Returns ``(timestamp, reliable)``. On a (production-impossible,
        test-injectable) clock fault the synthetic fallback (last known open
        time plus one cooldown) lets a HALF_OPEN probe resolution ALWAYS
        complete — the breaker must never strand because a timestamp could
        not be obtained — but the timestamp is marked unreliable: callers
        must not use it to admit traffic (see allow_request).
        """
        try:
            value = self._clock()
            if not _is_finite_number(value):
                raise ValueError('invalid clock value')
            return float(value), True
        except Exception:
            # Called while the breaker lock may be held. Never invoke logging
            # handlers here: a re-entrant handler could deadlock on that lock.
            return self._opened_at + self.cooldown_seconds, False

    def begin_request(self, permit: int) -> bool:
        """Atomically commit the request-start boundary for a permit.

        This is the single admission primitive for every outbound POST
        (tokenize and inference alike): once it returns true, the caller owns
        an already-started request — a later OPEN transition does not
        retroactively cancel network I/O, while generation checks still
        prevent its stale result from mutating state. Returning false means
        the permit went stale (the breaker opened or transitioned) and the
        POST must not be issued.
        """
        try:
            with self._lock:
                return permit == self._generation and self._state != _BreakerState.OPEN
        except Exception:
            _safe_log(logging.WARNING, 'ShieldEvaluate: circuit breaker internal fault')
            return False

    def allow_request(self) -> Optional[int]:
        """Return a permit (int) if a real request may be attempted; None to
        fast-fail.

        The OPEN -> HALF_OPEN transition is atomic under the lock and grants
        exactly one caller: concurrent callers that arrive while the probe is
        in flight observe HALF_OPEN and fast-fail. The granted probe's permit
        carries the HALF_OPEN generation; only that permit may close or
        re-open the breaker.

        No-throw: on an internal fault (e.g. a broken injected clock) the
        request is denied — the fail-open posture skips the call entirely.
        """
        try:
            with self._lock:
                if self._state == _BreakerState.CLOSED:
                    return self._generation
                if self._state == _BreakerState.OPEN:
                    now, reliable = self._now()
                    if not reliable:
                        # Time is unknown: conservatively deny admission
                        # rather than trusting a synthetic timestamp.
                        return None
                    if not self._open_time_reliable:
                        # The open timestamp was synthetic (clock fault during
                        # the trip or a probe resolution). Re-anchor to a real
                        # read and require a full cooldown before any probe.
                        self._opened_at = now
                        self._open_time_reliable = True
                        return None
                    if (now - self._opened_at) >= self.cooldown_seconds:
                        self._state = _BreakerState.HALF_OPEN
                        self._generation += 1
                        return self._generation
                    return None
                # HALF_OPEN: exactly one probe is already in flight
                return None
        except Exception:
            _safe_log(
                logging.WARNING,
                'ShieldEvaluate: circuit breaker internal fault',
            )
            return None

    def record_success(self, permit: Optional[int]) -> None:
        """Mark a request as fully validated; close the breaker.

        Stale permits (from before the current state generation) are ignored
        in every state: they cannot close an OPEN or HALF_OPEN breaker, and
        after recovery they cannot reset the new CLOSED streak either.

        No-throw: the terminal commit must never depend on logging health.
        """
        try:
            with self._lock:
                was_open = self._state != _BreakerState.CLOSED
                if self._state == _BreakerState.HALF_OPEN:
                    if permit != self._generation:
                        return  # stale result; only the probe may close
                elif self._state == _BreakerState.OPEN:
                    return  # stale result while open; ignored
                elif permit != self._generation:
                    # CLOSED: a stale completion must not reset the new streak.
                    return
                self._state = _BreakerState.CLOSED
                self._consecutive_failures = 0
                self._open_time_reliable = True
                if was_open:
                    self._generation += 1
            if was_open:
                _safe_log(logging.INFO, 'ShieldEvaluate: circuit breaker closed (endpoint recovered)')
        except Exception:
            _safe_log(
                logging.WARNING,
                'ShieldEvaluate: circuit breaker internal fault',
            )

    def abandon_probe(self, permit: Optional[int]) -> None:
        """Resolve a granted probe that was cancelled without producing
        evidence (e.g. task cancellation): re-open with a fresh cooldown.

        Without this, a cancelled HALF_OPEN probe would strand the breaker —
        the single grant was already consumed, so nothing else could ever
        close or re-open it. No failure is counted: cancellation says nothing
        about endpoint health. No-throw.
        """
        try:
            with self._lock:
                if self._state != _BreakerState.HALF_OPEN or permit != self._generation:
                    return
                # Read the timestamp BEFORE mutating state; _now() never
                # raises, so the transition always completes. A synthetic
                # timestamp is marked unreliable for admission.
                opened_at, reliable = self._now()
                self._opened_at = opened_at
                self._open_time_reliable = reliable
                self._state = _BreakerState.OPEN
                self._generation += 1
            _safe_log(logging.INFO, 'ShieldEvaluate: half-open probe abandoned; breaker re-opened')
        except Exception:
            _safe_log(
                logging.WARNING,
                'ShieldEvaluate: circuit breaker internal fault',
            )

    def record_failure(
        self,
        kind: FailureKind,
        permit: Optional[int],
        *,
        emit_transition_log: bool = True,
    ) -> None:
        """Record a failure; only breaker-worthy kinds count toward tripping.

        Non-worthy kinds (deterministic capability/config failures: other 4xx,
        unsupported endpoint features) never increment the failure count.
        When one consumes the current HALF_OPEN probe, the breaker reopens with
        a fresh cooldown: only a fully validated score closes HALF_OPEN, and
        the consumed single-probe grant must not strand the state.

        Stale permits never mutate OPEN/HALF_OPEN state and never refresh a
        cooldown; while CLOSED only current-generation worthy failures count
        toward the streak. No-throw.
        """
        try:
            transitioned_open = self._record_failure(kind, permit, emit_transition_log)
            if transitioned_open and emit_transition_log:
                _safe_log(
                    logging.WARNING,
                    'ShieldEvaluate: circuit breaker open after %d consecutive failures; fast-failing for %.0fs',
                    self._consecutive_failures,
                    self.cooldown_seconds,
                )
        except Exception:
            _safe_log(
                logging.WARNING,
                'ShieldEvaluate: circuit breaker internal fault',
            )

    def _record_failure(
        self,
        kind: FailureKind,
        permit: Optional[int],
        emit_transition_log: bool,
    ) -> bool:
        if kind not in _BREAKER_WORTHY_KINDS:
            reopened = False
            with self._lock:
                if self._state == _BreakerState.HALF_OPEN and permit == self._generation:
                    # The probe produced no validated score. It proves only
                    # that the host answered, not recovery; restart cooldown.
                    opened_at, reliable = self._now()
                    self._opened_at = opened_at
                    self._open_time_reliable = reliable
                    self._state = _BreakerState.OPEN
                    self._generation += 1
                    reopened = True
            if emit_transition_log:
                if reopened:
                    _safe_log(
                        logging.INFO,
                        'ShieldEvaluate: non-breaker probe failure (%s); circuit breaker re-opened',
                        kind.value,
                    )
                else:
                    _safe_log(
                        logging.DEBUG,
                        'ShieldEvaluate: non-breaker failure kind (%s) recorded without state change',
                        kind.value,
                    )
            return reopened
        with self._lock:
            if self._state == _BreakerState.HALF_OPEN:
                if permit != self._generation:
                    return False
                # The probe failed: re-open with a restarted cooldown. The
                # timestamp is read BEFORE mutating state and never raises,
                # so this terminal transition always completes.
                opened_at, reliable = self._now()
                self._consecutive_failures += 1
                self._opened_at = opened_at
                self._open_time_reliable = reliable
                self._state = _BreakerState.OPEN
                self._generation += 1
                return True
            if self._state == _BreakerState.OPEN:
                if permit != self._generation:
                    return False
                # Defensive: a current-generation failure while OPEN (not
                # normally reachable) still restarts the cooldown.
                opened_at, reliable = self._now()
                self._consecutive_failures += 1
                self._opened_at = opened_at
                self._open_time_reliable = reliable
                self._generation += 1
                return True
            # CLOSED: only current-generation results count toward the streak.
            if permit != self._generation:
                return False
            self._consecutive_failures += 1
            now_open = self._consecutive_failures >= self.failure_threshold
            if now_open:
                opened_at, reliable = self._now()
                self._opened_at = opened_at
                self._open_time_reliable = reliable
                self._state = _BreakerState.OPEN
                self._generation += 1
            else:
                return False
        return True


_BREAKER = _CircuitBreaker(
    failure_threshold=_BREAKER_FAILURE_THRESHOLD,
    cooldown_seconds=_BREAKER_COOLDOWN_SECONDS,
)


# ---------------------------------------------------------------------------
# Shared HTTP session
# ---------------------------------------------------------------------------
#
# execute() runs on the event-loop thread within a single OS thread per worker
# process. A per-task session would defeat reuse, so the correct design is ONE
# module-level shared requests.Session: urllib3's connection pool is
# lock-guarded and safe for concurrent callers, giving keep-alive reuse across
# repeated classifications. (If a future real-thread path calls execute(),
# urllib3 pooling also remains thread-safe for concurrent requests.) No
# cookies are used by this endpoint.
# Shared HTTP session (async runtime)
# ---------------------------------------------------------------------------
#
# async_execute runs on the event loop thread; the per-loop shared
# aiohttp ClientSession (see shared/async_http.py) gives keep-alive
# connection reuse across repeated classifications.


async def _get_session() -> aiohttp.ClientSession:
    """Return the shared per-loop aiohttp session (keep-alive reuse)."""
    return await get_shared_session()


# ---------------------------------------------------------------------------
# In-flight accounting
# ---------------------------------------------------------------------------

_IN_FLIGHT = 0
_IN_FLIGHT_HIGH_WATER = 0
_IN_FLIGHT_LOCK = threading.Lock()


def _safe_gauge_set(gauge, value: float) -> None:
    """Publish a gauge outside accounting locks; ordinary faults never escape."""
    try:
        gauge.set(value)
    except Exception:
        _safe_log(logging.WARNING, 'ShieldEvaluate: gauge reporting failed')


class _InFlightToken:
    """Per-request ownership token for idempotent accounting cleanup."""

    def __init__(self):
        self.active = False
        self.previous_high_water = 0
        self.entered_high_water = 0


def _commit_in_flight_entry(token: _InFlightToken) -> tuple[int, int]:
    global _IN_FLIGHT, _IN_FLIGHT_HIGH_WATER
    with _IN_FLIGHT_LOCK:
        token.previous_high_water = _IN_FLIGHT_HIGH_WATER
        _IN_FLIGHT += 1
        _IN_FLIGHT_HIGH_WATER = max(_IN_FLIGHT_HIGH_WATER, _IN_FLIGHT)
        token.entered_high_water = _IN_FLIGHT_HIGH_WATER
        token.active = True
        return _IN_FLIGHT, _IN_FLIGHT_HIGH_WATER


def _consume_in_flight_token(token: _InFlightToken, *, rollback: bool = False) -> tuple[int, int]:
    global _IN_FLIGHT, _IN_FLIGHT_HIGH_WATER
    with _IN_FLIGHT_LOCK:
        if token.active:
            token.active = False
            _IN_FLIGHT = max(0, _IN_FLIGHT - 1)
            if (
                rollback
                and _IN_FLIGHT_HIGH_WATER == token.entered_high_water
                and _IN_FLIGHT <= token.previous_high_water
            ):
                _IN_FLIGHT_HIGH_WATER = token.previous_high_water
        return _IN_FLIGHT, _IN_FLIGHT_HIGH_WATER


def _in_flight_snapshot() -> tuple[int, int]:
    with _IN_FLIGHT_LOCK:
        return _IN_FLIGHT, _IN_FLIGHT_HIGH_WATER


def _enter_in_flight(token: _InFlightToken) -> None:
    """Commit entry once; roll it back idempotently if publication is cancelled."""
    try:
        current, _ = _commit_in_flight_entry(token)
        _safe_gauge_set(prom_metrics.shield_inference_in_flight, current)
        # Re-read after re-entrant publication so stale writers never lower it.
        _, high_water = _in_flight_snapshot()
        _safe_gauge_set(prom_metrics.shield_inference_in_flight_high_water, high_water)
    except BaseException:
        current, high_water = _consume_in_flight_token(token, rollback=True)
        try:
            prom_metrics.shield_inference_in_flight.set(current)
        except BaseException:
            pass
        try:
            prom_metrics.shield_inference_in_flight_high_water.set(high_water)
        except BaseException:
            pass
        raise


def _exit_in_flight(token: _InFlightToken) -> None:
    """Consume this request's accounting ownership exactly once."""
    current, _ = _consume_in_flight_token(token)
    _safe_gauge_set(prom_metrics.shield_inference_in_flight, current)


# ---------------------------------------------------------------------------
# One-time capability warning
# ---------------------------------------------------------------------------

_CAPABILITY_WARNED = False
_CAPABILITY_LOCK = threading.Lock()


def _warn_capability_once() -> None:
    """Log once that the endpoint cannot support exact scoring.

    The message is deliberately static: exception-derived capability details
    can contain endpoint, credential, or user content.
    """
    global _CAPABILITY_WARNED
    if _CAPABILITY_WARNED:
        return
    with _CAPABILITY_LOCK:
        if _CAPABILITY_WARNED:
            return
        # Claim the one-time token before invoking arbitrary handlers. Logging
        # outside the lock makes synchronous re-entry a harmless no-op.
        _CAPABILITY_WARNED = True
    _safe_log(
        logging.WARNING,
        'ShieldEvaluate: exact scoring unsupported by this endpoint; '
        'returning None for every evaluation. Set OSPREY_SHIELD_SCORING=topk '
        'to use the approximate top-k compatibility mode instead.',
    )


# ---------------------------------------------------------------------------
# Pure helper functions (module-level for testability)
# ---------------------------------------------------------------------------


def _build_user_message(instruct: str, query: str, document: str) -> str:
    return f'<Instruct>: {instruct}\n\n<Query>: {query}\n\n<Document>: {document}'


def _build_messages(instruct: str, query: str, document: str) -> list[dict]:
    return [
        {'role': 'system', 'content': _SYSTEM_PROMPT},
        {'role': 'user', 'content': _build_user_message(instruct, query, document)},
    ]


def _contains_connect_timeout(exc: BaseException) -> bool:
    """Return whether an aiohttp transport exception carries a connect-phase timeout.

    ``ClientConnectorError`` nests the concrete cause (asyncio.TimeoutError or
    an OSError) in ``__cause__``/``.exc``; a plain TimeoutError node anywhere
    in the graph of a connector/connection error is a connect timeout. Bound
    traversal prevents hostile exception graphs from looping or consuming
    unbounded work.
    """
    root_is_transport = isinstance(exc, (aiohttp.ClientConnectorError, aiohttp.ClientConnectionError))
    seen: set[int] = set()
    # Two priority queues share one hard node budget. Every discovered
    # exception contributes explicit cause/context edges before arbitrary args,
    # including exceptions that were themselves found through args.
    explicit: list[object] = [exc]
    arbitrary: list[object] = []
    explicit_enqueued = 1
    arbitrary_enqueued = 0
    while (explicit or arbitrary) and len(seen) < 64:
        current = explicit.pop(0) if explicit else arbitrary.pop(0)
        if id(current) in seen:
            continue
        seen.add(id(current))
        if root_is_transport and isinstance(current, asyncio.TimeoutError):
            return True
        if isinstance(current, aiohttp.ClientConnectorError) and isinstance(
            getattr(current, 'exc', None), asyncio.TimeoutError
        ):
            return True
        if not isinstance(current, BaseException):
            continue
        explicit_slots = max(0, 32 - explicit_enqueued)
        for linked in (current.__cause__, current.__context__)[:explicit_slots]:
            explicit.append(linked)
            explicit_enqueued += 1
        arg_slots = max(0, 32 - arbitrary_enqueued)
        args = current.args[:arg_slots]
        arbitrary.extend(args)
        arbitrary_enqueued += len(args)
    return False


def _is_finite_number(value: object) -> bool:
    """Overflow-safe finiteness check.

    ``math.isfinite`` raises OverflowError on huge ints (e.g. JSON integer
    ``10**1000``), which must fail open rather than escape execute().
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _compute_binary_score(yes_logprob: float, no_logprob: float) -> Optional[float]:
    """Exact binary-normalized yes-probability.

    ``score = sigmoid(logprob_yes - logprob_no)`` — the full-vocab
    normalization term cancels in the difference. Returns ``None`` when either
    input is non-finite (NaN/±Inf/huge ints). Mathematically the result is in
    [0, 1]; the two-branch form avoids overflow for any finite inputs.
    """
    if not _is_finite_number(yes_logprob) or not _is_finite_number(no_logprob):
        return None
    diff = float(yes_logprob) - float(no_logprob)
    if diff >= 0:
        return 1.0 / (1.0 + math.exp(-diff))
    e = math.exp(diff)
    return e / (1.0 + e)


def _logsumexp(logprobs: list[float]) -> float:
    """Numerically stable log-sum-exp for aggregating log-probabilities."""
    m = max(logprobs)
    return m + math.log(sum(math.exp(lp - m) for lp in logprobs))


def _compute_score_topk(top_logprobs: list[dict]) -> Optional[float]:
    """Approximate yes-probability from a generic top-k logprobs list.

    Compatibility mode only (the model card's own serving recipe): both
    classes present -> ``sigmoid(lse(yes_variants) - lse(no_variants))``.
    When only one class (or neither) appears in the top-k, returns ``None``
    — absence from the top-k is not zero probability, so the UDF fails open
    instead of fabricating 1.0/0.0. Non-finite entries are ignored.

    A compliant top-logprobs list is vocabulary-ranked and never repeats a
    token entry. Decoded strings alone cannot establish distinct vocabulary
    identity — 'yes' and ' Yes' might be one token listed twice or two
    tokens — so a repeated class-equivalent NORMALIZED spelling is treated
    as a duplicate and is malformed/hostile (summing duplicates as
    independent probability mass would let a broken server amplify one
    class across the labeling threshold — e.g. 20 repeated 'yes'-equivalent
    entries against one 'no' scores ~0.952, past the 0.85 policy edge) and
    raises ``_ParseError(MALFORMED_RESPONSE)`` so the UDF fails open,
    mirroring the duplicate rejection in ``_parse_exact_response``.
    Surface variants that normalize DIFFERENTLY ('yes' vs 'yes.' vs
    '"yes"') remain distinct class entries and still aggregate via
    logsumexp.
    """
    yes_logprobs: list[float] = []
    no_logprobs: list[float] = []
    seen_class_tokens: set = set()
    for tok in top_logprobs:
        if not isinstance(tok, dict):
            continue
        lp = tok.get('logprob')
        # Overflow-safe: math.isfinite raises OverflowError on huge JSON ints.
        if not _is_finite_number(lp):
            continue
        t = str(tok.get('token', '')).strip().lower()
        if t in _YES_TOKENS or t in _NO_TOKENS:
            if t in seen_class_tokens:
                raise _ParseError(_Outcome.MALFORMED_RESPONSE)
            seen_class_tokens.add(t)
        if t in _YES_TOKENS:
            yes_logprobs.append(float(lp))
        elif t in _NO_TOKENS:
            no_logprobs.append(float(lp))

    if yes_logprobs and no_logprobs:
        return _compute_binary_score(_logsumexp(yes_logprobs), _logsumexp(no_logprobs))
    return None


def _derive_tokenize_url(endpoint: str) -> str:
    """Derive the vLLM /tokenize URL from the chat-completions endpoint URL.

    vLLM mounts ``/tokenize`` at the server root (not under ``/v1``), so
    ``http://shield:8000/v1/chat/completions`` -> ``http://shield:8000/tokenize``.
    Parsed with urllib (not raw suffix stripping) so trailing slashes and
    extra path prefixes survive: ``http://h/prefix/v1/chat/completions/`` ->
    ``http://h/prefix/tokenize``. Any query string or fragment is dropped
    deliberately (tokenize is identified by path, not query).
    """
    parts = urlsplit(endpoint)
    path = parts.path or '/'
    path = path.rstrip('/')
    for suffix in ('/chat/completions', '/v1'):
        if path.endswith(suffix):
            path = path[: -len(suffix)]
    path = path.rstrip('/')
    return urlunsplit((parts.scheme, parts.netloc, path + '/tokenize', '', ''))


# ---------------------------------------------------------------------------
# Canonical label-token resolution (exact mode)
# ---------------------------------------------------------------------------


class _TokenizeTransportError(Exception):
    """Transport-level failure on /tokenize; breaker-worthy via ``outcome``."""

    def __init__(self, outcome: _Outcome, *, breaker_recorded: bool = False):
        super().__init__(outcome.value)
        self.outcome = outcome
        self.breaker_recorded = breaker_recorded


class _LabelCapabilityError(Exception):
    """Deterministic, non-breaker-worthy exact-scoring capability failure."""


class _PermitRevoked(Exception):
    """An admitted caller became stale while waiting for token resolution."""


class _LabelTokens:
    """Resolution and caching of the canonical yes/no token ids.

    Successful resolutions are cached per ``(tokenize_url, model)``.
    ``_TOKEN_ID_TTL_SECONDS`` after the last SUCCESSFUL resolution, the
    next execute() re-validates (bounding tokenizer-drift exposure);
    failures are NOT cached while unresolved — at most 2 tokenize POSTs per
    execution, and at most one re-validation attempt per TTL window once a
    pair is cached. Transport failures are breaker-worthy (a fully-down
    host trips the breaker even in exact mode); capability failures are not.

    A failed re-validation within ``_TOKEN_ID_MAX_STALE_SECONDS`` of the
    last successful resolution falls back to the cached ids — a momentarily
    unreachable or changed /tokenize route says nothing about the ids'
    validity — but the successful-resolution timestamp is NOT renewed, so
    the grace window only ever shrinks. Beyond it the UDF fails open: a
    cached pair whose validity can no longer be confirmed must not keep
    producing fully-validated-looking scores against a possibly-remapped
    vocabulary. Recovery requires one successful re-validation. Retry is
    suppressed to at most one re-validation attempt per TTL window in every
    state, including past hard expiry (a permanently broken /tokenize route
    must not be re-queried on every evaluation).

    A clock fault at the commit of a successful resolution caches the pair
    with unknown timestamps; the first reliable clock read re-anchors a
    fresh TTL window (the pair resolved only moments ago) instead of
    guessing its age.
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self._lock = threading.Lock()
        self._clock = clock
        # (tokenize_url, model) -> (yes_id, no_id, resolved_at, last_attempt_at);
        # timestamps are None only for a commit that happened during a clock
        # fault (re-anchored on the next reliable read).
        self._cache: dict = {}

    def _now_or_none(self) -> Optional[float]:
        """Clock read; ``None`` on a clock fault (never fails scoring)."""
        try:
            value = float(self._clock())
            if math.isfinite(value):
                return value
        except Exception:
            pass
        return None

    def _plan(self, cached: Optional[tuple]) -> str:
        """What to do with a cached pair.

        Returns ``'serve'`` (within the TTL, retry not yet due, or clock
        fault — availability over strictness when time is unknown),
        ``'revalidate'`` (TTL elapsed, retry due, still inside the grace
        window: attempt re-validation, fall back to the cached pair on
        failure), ``'expired'`` (past the hard max-stale bound and an
        attempt is due: attempt re-validation, fail open on failure — no
        fallback), or ``'expired_wait'`` (past the hard bound but the last
        attempt failed recently: fail open WITHOUT I/O until the retry is
        due — a permanently broken /tokenize route must not be hammered on
        every evaluation).
        """
        if cached is None:
            return 'revalidate'
        if cached[2] is None or cached[3] is None:
            # Unknown timestamps (clock fault at commit): resolve() re-anchors
            # under the lock; never serve straight from the lock-free path or
            # the re-anchor would be starved.
            return 'reanchor'
        now = self._now_or_none()
        if now is None:
            return 'serve'
        retry_due = (now - cached[3]) >= _TOKEN_ID_TTL_SECONDS
        if now - cached[2] >= _TOKEN_ID_MAX_STALE_SECONDS:
            return 'expired' if retry_due else 'expired_wait'
        if now - cached[2] < _TOKEN_ID_TTL_SECONDS:
            return 'serve'
        return 'revalidate' if retry_due else 'serve'

    async def resolve(
        self,
        tokenize_url: str,
        model: str,
        session: 'aiohttp.ClientSession',
        headers: dict,
        timeout_seconds: float,
        begin_io: Callable[[], bool],
        record_transport_failure: Callable[[_Outcome], None],
    ) -> tuple[int, int]:
        """Return (yes_id, no_id), resolving and caching them if needed.

        Raises ``_TokenizeTransportError``, ``_LabelCapabilityError``, or
        ``_PermitRevoked`` — except when a failed re-validation can fall
        back to a cached pair inside the max-stale grace window. Before each
        tokenize POST, ``begin_io`` atomically commits the request-start
        boundary under the breaker lock — the same ``begin_request``
        primitive the inference POST uses — so a burst admitted before an
        outage cannot issue queued tokenize I/O after another caller has
        opened the breaker. A POST whose boundary was committed is an owned
        request: its stale, generation-scoped result cannot mutate the newer
        breaker state.
        """
        key = (tokenize_url, model)
        cached = self._cache.get(key)
        if cached is not None and self._plan(cached) == 'serve':
            return cached[0], cached[1]
        with self._lock:
            cached = self._cache.get(key)
            if cached is not None and cached[2] is None:
                # The pair resolved successfully moments ago but its commit
                # clock read faulted, so its age is unknown. The first
                # reliable read re-anchors a fresh TTL window — a zero
                # placeholder would misjudge the age as >= MAX_STALE on any
                # worker with long uptime.
                now = self._now_or_none()
                if now is not None:
                    cached = (cached[0], cached[1], now, now)
                    self._cache[key] = cached
                else:
                    # Time still unknowable: serve the recently-resolved pair
                    # (availability posture); the next reliable read re-anchors.
                    return cached[0], cached[1]
            plan = self._plan(cached)
            if plan == 'serve':
                return cached[0], cached[1]
            if plan == 'expired_wait':
                # Hard-expired and the last attempt failed less than one TTL
                # window ago: fail open without I/O rather than hammering a
                # /tokenize route that just failed (capability failures never
                # trip the breaker, so nothing else would bound the retries).
                raise _LabelCapabilityError('cached label tokens hard-expired; re-validation retry not yet due')
            try:
                if not begin_io():
                    raise _PermitRevoked
                yes_id = await self._tokenize_one(tokenize_url, model, session, headers, timeout_seconds, 'yes')
                if not begin_io():
                    raise _PermitRevoked
                no_id = await self._tokenize_one(tokenize_url, model, session, headers, timeout_seconds, 'no')
                # The pair must be valid ATOMICALLY: equal ids would collapse
                # the two token_id keys and (with the decoded-text fallback)
                # could fabricate a score from a broken tokenizer. Handled
                # below as a capability failure so the grace-window fallback
                # applies uniformly.
                if yes_id == no_id:
                    raise _LabelCapabilityError("'yes' and 'no' resolved to the same token id")
            except _TokenizeTransportError as exc:
                # Commit the breaker failure before releasing the single-flight
                # lock, so the next waiter cannot race ahead of OPEN.
                record_transport_failure(exc.outcome)
                exc.breaker_recorded = True
                if cached is not None and plan == 'revalidate':
                    self._record_failed_attempt(key, cached)
                    return cached[0], cached[1]
                if cached is not None and plan == 'expired':
                    self._record_failed_attempt(key, cached)
                raise
            except _LabelCapabilityError:
                if cached is not None and plan == 'revalidate':
                    self._record_failed_attempt(key, cached)
                    return cached[0], cached[1]
                if cached is not None and plan == 'expired':
                    self._record_failed_attempt(key, cached)
                raise
            # Both labels resolved — cache for a fresh TTL window; only a
            # successful resolution moves the successful-resolution
            # timestamp. The tokenize URL is deliberately NOT logged (it may
            # carry userinfo or other secret-bearing components). Logging is
            # DEFERRED until the single-flight lock is released: a
            # synchronous/re-entrant logging handler that re-enters
            # ShieldEvaluate must hit the lock-free serve path (the entry is
            # already committed), never block on the resolver lock — the
            # lock is not re-entrant, so logging before the commit can
            # deadlock the worker.
            tokens_changed = cached is not None and (cached[0], cached[1]) != (yes_id, no_id)
            now = self._now_or_none()
            if now is None:
                # Clock fault at commit: cache with unknown timestamps; the
                # next reliable read re-anchors a fresh window. The pair is
                # still returned for THIS execution.
                self._cache[key] = (yes_id, no_id, None, None)
            else:
                self._cache[key] = (yes_id, no_id, now, now)
        if tokens_changed:
            _safe_log(
                logging.WARNING,
                'ShieldEvaluate: canonical label token ids changed on '
                're-resolution (tokenizer redeployed under the same model?)',
            )
        _safe_log(
            logging.INFO,
            'ShieldEvaluate: resolved canonical label tokens (yes=%d, no=%d)',
            yes_id,
            no_id,
        )
        return yes_id, no_id

    def _record_failed_attempt(self, key, cached: tuple) -> None:
        """Note a failed re-validation attempt without renewing the
        successful-resolution timestamp (the grace window only shrinks), so
        at most one attempt happens per TTL window."""
        now = self._now_or_none()
        if now is None:
            return  # clock fault: leave the entry untouched
        self._cache[key] = (cached[0], cached[1], cached[2], now)

    @staticmethod
    async def _tokenize_one(
        tokenize_url: str,
        model: str,
        session: aiohttp.ClientSession,
        headers: dict,
        timeout_seconds: float,
        text: str,
    ) -> int:
        """Tokenize one label and require exactly one integer token id.

        ``add_special_tokens=False`` keeps the BOS token out of the result
        (verified against the deployed vLLM endpoint: 'yes' -> [13059],
        'no' -> [2649]). Uses the same auth headers as inference — an
        endpoint that protects chat completions usually protects /tokenize
        too. Redirects are refused so the credential is never replayed to
        another origin.
        """
        try:
            resp = await session.post(
                tokenize_url,
                json={'model': model, 'prompt': text, 'add_special_tokens': False},
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=timeout_seconds),
                allow_redirects=False,
            )
        except aiohttp.ClientConnectorError as exc:
            outcome = _Outcome.CONNECT_TIMEOUT if _contains_connect_timeout(exc) else _Outcome.CONNECTION_ERROR
            raise _TokenizeTransportError(outcome) from None
        except asyncio.TimeoutError:
            raise _TokenizeTransportError(_Outcome.READ_TIMEOUT) from None
        except aiohttp.ClientConnectionError as exc:
            outcome = _Outcome.CONNECT_TIMEOUT if _contains_connect_timeout(exc) else _Outcome.CONNECTION_ERROR
            raise _TokenizeTransportError(outcome) from None
        except aiohttp.ClientError as exc:
            # Other aiohttp-level failures must not escape async_execute() —
            # map them to a transport outcome like the inference POST does.
            raise _TokenizeTransportError(_Outcome.CONNECTION_ERROR) from exc

        status = resp.status
        if status == 429:
            # Rate limiting is transient service pressure, not a missing
            # capability — it must stay breaker-worthy.
            raise _TokenizeTransportError(_Outcome.HTTP_429)
        if status >= 500:
            raise _TokenizeTransportError(_Outcome.HTTP_5XX)
        if status >= 300:
            # Redirects are disabled above; a 3xx here means a misconfigured
            # endpoint URL — deterministic, not a health signal.
            raise _LabelCapabilityError(f'/tokenize returned HTTP {status} (redirect)')
        if status >= 400:
            raise _LabelCapabilityError(f'/tokenize returned HTTP {status}')

        try:
            data = await resp.json()
        except ValueError, aiohttp.ContentTypeError:
            raise _LabelCapabilityError('/tokenize returned non-JSON') from None

        ids = None
        if isinstance(data, dict):
            id_values = [data[key] for key in ('prompt_token_ids', 'token_ids') if key in data]
            if id_values:
                if any(not isinstance(value, list) for value in id_values):
                    raise _LabelCapabilityError('/tokenize returned a malformed token id field')
                if any(value != id_values[0] for value in id_values[1:]):
                    raise _LabelCapabilityError('/tokenize returned conflicting token id fields')
                ids = id_values[0]
            elif isinstance(data.get('tokens'), list):
                # Some vLLM versions use ``tokens`` for integer IDs. It is a
                # fallback only: decoded token strings must never shadow an
                # explicit prompt_token_ids/token_ids list.
                ids = data['tokens']
        if ids is None:
            raise _LabelCapabilityError('/tokenize response missing a token id list')

        if (
            len(ids) != 1
            or not isinstance(ids[0], int)
            or isinstance(ids[0], bool)
            or ids[0] < 0
            or ids[0] > 1_000_000_000
        ):
            raise _LabelCapabilityError('/tokenize returned an invalid token id list for a single-word label')
        return ids[0]


_LABEL_TOKENS = _LabelTokens()


# ---------------------------------------------------------------------------
# Response parsing
# ---------------------------------------------------------------------------


class _ParseError(Exception):
    """Structured parse failure carrying its metric outcome category."""

    def __init__(self, outcome: _Outcome):
        super().__init__(outcome.value)
        self.outcome = outcome


def _first_content_entry(data: object) -> dict:
    """Validate choices -> logprobs -> content -> first entry and return it.

    Raises ``_ParseError(MALFORMED_RESPONSE)`` for any structural problem.
    """
    choices = data.get('choices') if isinstance(data, dict) else None
    if not isinstance(choices, list) or not choices:
        raise _ParseError(_Outcome.MALFORMED_RESPONSE)
    first_choice = choices[0]
    logprobs = first_choice.get('logprobs') if isinstance(first_choice, dict) else None
    content = logprobs.get('content') if isinstance(logprobs, dict) else None
    if not isinstance(content, list) or not content:
        raise _ParseError(_Outcome.MALFORMED_RESPONSE)
    entry = content[0]
    if not isinstance(entry, dict):
        raise _ParseError(_Outcome.MALFORMED_RESPONSE)
    return entry


def _parse_exact_response(data: object, yes_id: int, no_id: int) -> float:
    """Extract the exact binary score from an exact-transport response.

    Matches each label by ``token_id:{id}`` (vLLM return_tokens_as_token_ids
    form) or by decoded text ``'yes'``/``'no'`` (no punctuation variants in
    exact mode). Raises ``_ParseError`` with the specific outcome for every
    failure mode. The sampled token does NOT gate the score — it may
    legitimately be a non-canonical surface form — it only earns a debug note.
    """
    entry = _first_content_entry(data)
    top = entry.get('top_logprobs')
    if not isinstance(top, list):
        raise _ParseError(_Outcome.MALFORMED_RESPONSE)

    yes_key = f'token_id:{yes_id}'
    no_key = f'token_id:{no_id}'
    yes_matches: list = []
    no_matches: list = []
    for tok in top:
        if not isinstance(tok, dict):
            continue
        token = tok.get('token')
        if token == yes_key or token == 'yes':
            yes_matches.append(tok.get('logprob') if 'logprob' in tok else None)
        elif token == no_key or token == 'no':
            no_matches.append(tok.get('logprob') if 'logprob' in tok else None)

    # Exactly one usable occurrence of each canonical label is required.
    # A missing label is a missing-logprob failure; duplicate entries
    # (whether or not their values agree) make the response order-dependent —
    # a malformed/hostile server must not be able to pick the score by
    # ordering duplicates — so fail open as malformed.
    if len(yes_matches) == 0 or len(no_matches) == 0:
        raise _ParseError(_Outcome.MISSING_LABEL_LOGPROB)
    if len(yes_matches) > 1 or len(no_matches) > 1:
        raise _ParseError(_Outcome.MALFORMED_RESPONSE)

    yes_raw = yes_matches[0]
    no_raw = no_matches[0]

    # A present-but-unusable value (NaN/±inf/non-numeric/huge int) is a
    # distinct failure category from a malformed structure.
    if not _is_finite_number(yes_raw) or not _is_finite_number(no_raw):
        raise _ParseError(_Outcome.NONFINITE_LOGPROB)

    score = _compute_binary_score(float(yes_raw), float(no_raw))
    if score is None:
        raise _ParseError(_Outcome.NONFINITE_LOGPROB)

    sampled = entry.get('token')
    if sampled not in (yes_key, no_key, 'yes', 'no'):
        # Static text only: the sampled token is endpoint-controlled model
        # output and must not be echoed into logs. _safe_log so a broken
        # logging handler can never discard a valid score.
        _safe_log(
            logging.DEBUG,
            'ShieldEvaluate: sampled token is not a canonical label; scoring from the label logprobs',
        )
    return score


def _parse_topk_response(data: object) -> float:
    """Extract the approximate score from a generic top-k response."""
    entry = _first_content_entry(data)
    top = entry.get('top_logprobs')
    if not isinstance(top, list):
        raise _ParseError(_Outcome.MALFORMED_RESPONSE)
    score = _compute_score_topk(top)
    if score is None:
        raise _ParseError(_Outcome.MISSING_LABEL_LOGPROB)
    return score


# ---------------------------------------------------------------------------
# Arguments
# ---------------------------------------------------------------------------


class ShieldEvaluateArguments(ArgumentsBase):
    instruct: str
    """High-level evaluation context and strictness level (the <Instruct> field)"""

    query: str
    """A single yes/no policy question about the document (the <Query> field)"""

    document: str
    """The content to evaluate (the <Document> field)"""

    when_all: List[bool]
    """The model is only called when all values in this list are True"""


# ---------------------------------------------------------------------------
# UDF
# ---------------------------------------------------------------------------


class ShieldEvaluate(AsyncUDFBase[ShieldEvaluateArguments, Optional[float]]):
    """Evaluate content against a policy-adaptive safety question using the
    Shieldstral model served by a vLLM-compatible chat-completions endpoint.

    Returns the yes-probability (0.0–1.0). In the default ``exact`` mode this
    is the exact binary-normalized ``sigmoid(logprob_yes - logprob_no)`` from
    explicitly requested canonical label-token logprobs; in ``topk`` mode it
    is the approximate variant-aggregated top-k score. Requires an endpoint
    that supports logprobs in chat completions (and, for exact mode,
    ``/tokenize`` plus ``logprob_token_ids``/``return_tokens_as_token_ids`` —
    verified against vLLM; other OpenAI-compatible servers may only support
    ``topk`` mode).

    Returns ``None`` (fail-open) on any error, skip, or breaker trip.
    """

    timeout = 60.0

    def __init__(self, validation_context: 'ValidationContext', arguments: ShieldEvaluateArguments):
        super().__init__(validation_context, arguments)

        # Pre-initialise defaults so execute() doesn't crash if CONFIG.instance() throws
        self.endpoint: Optional[str] = None
        self.model: str = 'mistralai/Shieldstral-1.0-3B'
        self.api_key: Optional[str] = None
        self.read_timeout: float = 10.0
        self.connect_timeout: float = 2.0
        self.scoring: str = _SCORING_EXACT

        try:
            config = CONFIG.instance()
            self.endpoint = config.get_optional_str('OSPREY_SHIELD_ENDPOINT')
            self.model = config.get_str('OSPREY_SHIELD_MODEL', 'mistralai/Shieldstral-1.0-3B')
            self.api_key = config.get_optional_str('OSPREY_SHIELD_API_KEY')

            read_timeout = float(config.get_int('OSPREY_SHIELD_TIMEOUT', 10))
            if not (math.isfinite(read_timeout) and read_timeout > 0):
                _safe_log(
                    logging.WARNING,
                    'ShieldEvaluate: invalid OSPREY_SHIELD_TIMEOUT=%r; using default 10',
                    read_timeout,
                )
                read_timeout = 10.0
            connect_timeout = float(config.get_float('OSPREY_SHIELD_CONNECT_TIMEOUT', 2.0))
            connect_timeout = min(connect_timeout, read_timeout)
            if not (math.isfinite(connect_timeout) and connect_timeout > 0):
                _safe_log(
                    logging.WARNING,
                    'ShieldEvaluate: invalid OSPREY_SHIELD_CONNECT_TIMEOUT; using default 2.0',
                )
                connect_timeout = min(2.0, read_timeout)
            self.read_timeout = read_timeout
            self.connect_timeout = connect_timeout

            self.scoring = config.get_str('OSPREY_SHIELD_SCORING', _SCORING_EXACT)
            if self.scoring not in (_SCORING_EXACT, _SCORING_TOPK):
                _safe_log(
                    logging.WARNING,
                    "ShieldEvaluate: invalid OSPREY_SHIELD_SCORING (expected 'exact' or 'topk'); "
                    "falling back to 'exact'",
                )
                self.scoring = _SCORING_EXACT
        except Exception as exc:
            # Exception type only — a config/dependency exception's message
            # could carry endpoint, auth, or document content.
            _safe_log(
                logging.WARNING,
                'ShieldEvaluate: failed to read config, using defaults (exception=%s)',
                type(exc).__name__,
            )

    # -- failure bookkeeping -------------------------------------------------

    def _fail(
        self,
        outcome: _Outcome,
        permit: Optional[int],
        *,
        record_breaker: bool = True,
    ) -> Optional[float]:
        """Record a failed-open inference: breaker, metric, log — no-throw and
        exactly-once.

        The breaker is resolved FIRST so that terminal completion never
        depends on fallible observability; metric reporting and logging
        failures are swallowed (never allowed to escape or trigger a second
        terminal report).
        """
        kind = _OUTCOME_FAILURE_KIND[outcome]
        if record_breaker:
            _BREAKER.record_failure(kind, permit)
        try:
            prom_metrics.shield_inference_outcomes.labels(outcome=outcome.value).inc()
            prom_metrics.shield_evaluations.labels(outcome='score_unavailable').inc()
        except Exception:
            _safe_log(logging.WARNING, 'ShieldEvaluate: metric reporting failed')
        if kind in _BREAKER_WORTHY_KINDS:
            _safe_log(logging.WARNING, 'ShieldEvaluate: inference failed open (outcome=%s)', outcome.value)
        else:
            _safe_log(
                logging.INFO,
                'ShieldEvaluate: inference failed open (outcome=%s); not counted toward the circuit breaker',
                outcome.value,
            )
        return None

    def _unsupported(self, permit: Optional[int]) -> Optional[float]:
        """Handle a deterministic capability failure (exact mode). No-throw."""
        _BREAKER.record_failure(FailureKind.UNSUPPORTED_FEATURE, permit)
        try:
            prom_metrics.shield_inference_outcomes.labels(
                outcome=_Outcome.UNSUPPORTED_FEATURE.value,
            ).inc()
            prom_metrics.shield_evaluations.labels(outcome='score_unavailable').inc()
        except Exception:
            _safe_log(logging.WARNING, 'ShieldEvaluate: metric reporting failed')
        _warn_capability_once()
        _safe_log(logging.DEBUG, 'ShieldEvaluate: exact scoring capability failure')
        return None

    @staticmethod
    def _safe_evaluations_inc(outcome: str) -> None:
        try:
            prom_metrics.shield_evaluations.labels(outcome=outcome).inc()
        except Exception:
            _safe_log(logging.WARNING, 'ShieldEvaluate: metric reporting failed')

    # -- main entry point -----------------------------------------------------

    async def async_execute(
        self, execution_context: ExecutionContext, arguments: ShieldEvaluateArguments
    ) -> Optional[float]:
        permit = None
        # Set to True the moment a terminal outcome (success or failure) is
        # committed for this permit. The universal boundary below must never
        # issue a SECOND terminal report for an already-resolved execution —
        # e.g. a post-commit observability exception must not flip a valid
        # score to None or double-report the breaker.
        resolved = {'value': False}
        try:
            # Guards — fail-open, no HTTP call, no breaker interaction.
            if not self.endpoint:
                self._safe_evaluations_inc('skipped_unconfigured')
                return None

            if not arguments.document:
                self._safe_evaluations_inc('skipped_empty_document')
                return None

            if not all(arguments.when_all):
                self._safe_evaluations_inc('skipped_when_all_false')
                return None

            # Circuit breaker: if the endpoint is known to be down, fast-fail
            # open without spending a request or a full timeout window on it.
            # The returned permit scopes every result we report back.
            permit = _BREAKER.allow_request()
            if permit is None:
                self._safe_evaluations_inc('skipped_breaker_open')
                return None

            return await self._execute_request(arguments, permit, resolved)
        except Exception as exc:
            # Universal fail-open boundary: the structured handling covers
            # every anticipated failure mode; this last-resort guard ensures
            # no unexpected exception (ours or a dependency's) can escape
            # execute() or strand a granted breaker probe. It does NOT
            # replace the structured classification inside, and it reports a
            # failure only if this execution is not already resolved.
            # The exception TYPE is the only detail logged: an unexpected
            # exception's message/traceback could carry endpoint, auth, or
            # document content, which must never reach the logs.
            _safe_log(
                logging.WARNING,
                'ShieldEvaluate: unexpected internal failure; failing open (exception=%s)',
                type(exc).__name__,
            )
            if permit is not None and not resolved['value']:
                return self._fail(_Outcome.MALFORMED_RESPONSE, permit)
            if not resolved['value']:
                self._safe_evaluations_inc('score_unavailable')
            return None
        except BaseException:
            # Cancellation (asyncio.CancelledError, KeyboardInterrupt):
            # resolve any granted probe so HALF_OPEN cannot be stranded, then
            # propagate — cancellation must not be swallowed. abandon_probe
            # is generation-guarded and no-throw, so this is a no-op for an
            # execution that already resolved its probe. Executor-level
            # asyncio.timeout() surfaces as TimeoutError (an Exception), so
            # only TRUE task cancellation reaches this branch.
            if permit is not None:
                try:
                    _BREAKER.abandon_probe(permit)
                except Exception:
                    _safe_log(
                        logging.WARNING,
                        'ShieldEvaluate: failed to resolve cancelled probe',
                    )
            raise

    async def _execute_request(
        self,
        arguments: ShieldEvaluateArguments,
        permit: int,
        resolved: dict,
    ) -> Optional[float]:
        session = await _get_session()
        headers = {'Content-Type': 'application/json'}
        if self.api_key:
            headers['Authorization'] = f'Bearer {self.api_key}'

        messages = _build_messages(arguments.instruct, arguments.query, arguments.document)

        # Exact mode: resolve the canonical label tokens (cached per
        # endpoint+model with a TTL re-validation bound on tokenizer drift),
        # then build the mode-specific payload. The tokenizer uses the same
        # auth headers as inference.
        yes_id = no_id = None
        if self.scoring == _SCORING_EXACT:
            try:
                yes_id, no_id = await _LABEL_TOKENS.resolve(
                    _derive_tokenize_url(self.endpoint),
                    self.model,
                    session,
                    headers,
                    self.read_timeout,
                    lambda: _BREAKER.begin_request(permit),
                    lambda outcome: _BREAKER.record_failure(
                        _OUTCOME_FAILURE_KIND[outcome],
                        permit,
                        emit_transition_log=False,
                    ),
                )
            except _PermitRevoked:
                self._safe_evaluations_inc('skipped_breaker_open')
                resolved['value'] = True
                return None
            except _TokenizeTransportError as exc:
                # Transport failures are breaker-worthy: a fully-down host
                # trips the breaker even in exact mode.
                result = self._fail(
                    exc.outcome,
                    permit,
                    record_breaker=not exc.breaker_recorded,
                )
                resolved['value'] = True
                return result
            except _LabelCapabilityError:
                result = self._unsupported(permit)
                resolved['value'] = True
                return result

            payload = {
                'model': self.model,
                'messages': messages,
                'max_tokens': 1,
                'temperature': 0.0,
                'logprobs': True,
                'logprob_token_ids': [yes_id, no_id],
                'return_tokens_as_token_ids': True,
                # vLLM only surfaces logprob_token_ids entries when top_logprobs
                # is also set (verified against the deployed endpoint).
                'top_logprobs': 2,
            }
        else:
            payload = {
                'model': self.model,
                'messages': messages,
                'max_tokens': 1,
                'temperature': 0.0,
                'logprobs': True,
                'top_logprobs': 20,
            }

        # Atomically commit the request-start lease before request-only metrics.
        # A later OPEN transition does not retroactively cancel this started
        # call; its generation-scoped result remains stale and cannot mutate
        # the newer breaker state.
        if not _BREAKER.begin_request(permit):
            self._safe_evaluations_inc('skipped_breaker_open')
            resolved['value'] = True
            return None

        try:
            prom_metrics.shield_document_chars.observe(len(arguments.document))
        except Exception:
            _safe_log(logging.WARNING, 'ShieldEvaluate: metric reporting failed')

        in_flight_token = _InFlightToken()
        _enter_in_flight(in_flight_token)
        try:
            # Best-effort latency anchor: a timer fault must not prevent the
            # request itself — duration is simply not observed.
            try:
                start_value = time.monotonic()
                start = float(start_value) if _is_finite_number(start_value) else None
                if start is None:
                    _safe_log(logging.WARNING, 'ShieldEvaluate: latency clock fault')
            except Exception:
                start = None
                _safe_log(logging.WARNING, 'ShieldEvaluate: latency clock fault')
            transport_outcome: Optional[_Outcome] = None
            response = None
            try:
                # Redirects are refused: a 307/308 would replay this POST
                # (including any auth header and the document) to another
                # origin, breaking the one-POST-per-execution contract.
                response = await session.post(
                    self.endpoint,
                    json=payload,
                    headers=headers,
                    timeout=aiohttp.ClientTimeout(total=self.read_timeout),
                    allow_redirects=False,
                )
            except aiohttp.ClientConnectorError as exc:
                transport_outcome = (
                    _Outcome.CONNECT_TIMEOUT if _contains_connect_timeout(exc) else _Outcome.CONNECTION_ERROR
                )
            except asyncio.TimeoutError:
                transport_outcome = _Outcome.READ_TIMEOUT
            except aiohttp.ClientConnectionError as exc:
                transport_outcome = (
                    _Outcome.CONNECT_TIMEOUT if _contains_connect_timeout(exc) else _Outcome.CONNECTION_ERROR
                )
            except aiohttp.ClientError:
                transport_outcome = _Outcome.CONNECTION_ERROR
            finally:
                # Latency of the HTTP round trip only (success or failure);
                # observed only when both clock reads succeeded. Guarded so
                # observability can never alter the outcome.
                try:
                    if start is not None:
                        end = time.monotonic()
                        duration = end - start if _is_finite_number(end) else None
                        if duration is not None and math.isfinite(duration) and duration >= 0:
                            prom_metrics.shield_inference_duration.observe(duration)
                except Exception:
                    _safe_log(logging.WARNING, 'ShieldEvaluate: latency observation failed')

            if transport_outcome is not None:
                result = self._fail(transport_outcome, permit)
                resolved['value'] = True
                return result

            status = response.status
            if status == 429:
                result = self._fail(_Outcome.HTTP_429, permit)
                resolved['value'] = True
                return result
            if status >= 500:
                result = self._fail(_Outcome.HTTP_5XX, permit)
                resolved['value'] = True
                return result
            if status >= 400:
                result = self._fail(_Outcome.HTTP_4XX, permit)
                resolved['value'] = True
                return result
            if status >= 300:
                # 3xx (redirects refused above) or other unexpected statuses
                # are unusable responses.
                result = self._fail(_Outcome.MALFORMED_RESPONSE, permit)
                resolved['value'] = True
                return result

            try:
                data = await response.json()
            except ValueError, aiohttp.ContentTypeError:
                result = self._fail(_Outcome.INVALID_JSON, permit)
                resolved['value'] = True
                return result
            if not isinstance(data, dict):
                result = self._fail(_Outcome.INVALID_JSON, permit)
                resolved['value'] = True
                return result

            try:
                if self.scoring == _SCORING_EXACT:
                    score = _parse_exact_response(data, yes_id, no_id)
                else:
                    score = _parse_topk_response(data)
            except _ParseError as exc:
                result = self._fail(exc.outcome, permit)
                resolved['value'] = True
                return result

            # Success — recorded only after the score is fully validated.
            # The breaker commit is no-throw; the terminal marker flips
            # immediately after it, and post-commit observability is guarded
            # so a reporting failure can never trigger a second terminal
            # report or discard a valid score.
            _BREAKER.record_success(permit)
            resolved['value'] = True
            try:
                prom_metrics.shield_inference_outcomes.labels(
                    outcome=_Outcome.SUCCESS.value,
                ).inc()
                prom_metrics.shield_evaluations.labels(outcome='score').inc()
                prom_metrics.shield_score.observe(score)
            except Exception:
                _safe_log(logging.WARNING, 'ShieldEvaluate: metric reporting failed')
            return score
        finally:
            _exit_in_flight(in_flight_token)
