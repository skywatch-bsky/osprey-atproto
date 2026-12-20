# pattern: Functional Core
"""Three-state circuit breaker for the generic classifier backends.

Every remote backend owns its own per-classifier breaker — there is
deliberately NO module singleton here.

The remote backends call external inference endpoints. When an endpoint is
down or overloaded, each call still burns the full client timeout and logs a
warning. This breaker keeps the fail-open posture (callers still get None)
but, after a run of breaker-worthy failures, fast-returns None for a cooldown
instead of issuing a real request — cutting wasted time, log spam, and load
on an already-sick service.

Per-process is deliberate: each of the N worker containers backs off
independently, and this avoids depending on shared state (e.g. Redis), which
would itself be an availability risk. Thread-safe because async_execute()
runs on the event loop thread; threading.Lock guards are safe there: every
guarded section is synchronous with no await inside, so the lock is
uncontended on the single loop thread. No I/O; the clock is injected so
tests drive transitions without sleeps.
"""

import logging
import math
import threading
import time
from collections.abc import Callable
from enum import Enum

logger = logging.getLogger(__name__)

DEFAULT_FAILURE_THRESHOLD = 5
DEFAULT_COOLDOWN_SECONDS = 60.0


def _safe_log(level: int, msg: str, *args, **kwargs) -> None:
    """Logging call that can never raise — not even from a broken handler.

    Used for every log reachable from a scoring path: the fail-open contract
    forbids observability (logging included) from altering an execution's
    outcome or its breaker resolution. Never recursively logs its own
    failure.
    """
    try:
        logger.log(level, msg, *args, **kwargs)
    except Exception:
        pass


def _is_finite_number(value: object) -> bool:
    """Overflow-safe finiteness check.

    ``math.isfinite`` raises OverflowError on huge ints (e.g. JSON integer
    ``10**1000``), which must fail open rather than escape a scoring path.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


# ---------------------------------------------------------------------------
# Outcome categories (metric labels) and breaker failure kinds
# ---------------------------------------------------------------------------


class Outcome(Enum):
    """Outcome label values for the remote backends' ``*_inference_outcomes`` metrics."""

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


BREAKER_WORTHY_KINDS = frozenset(
    {
        FailureKind.CONNECTION_ERROR,
        FailureKind.CONNECT_TIMEOUT,
        FailureKind.READ_TIMEOUT,
        FailureKind.HTTP_429,
        FailureKind.HTTP_5XX,
        FailureKind.MALFORMED_RESPONSE,
    }
)

OUTCOME_FAILURE_KIND = {
    Outcome.CONNECTION_ERROR: FailureKind.CONNECTION_ERROR,
    Outcome.CONNECT_TIMEOUT: FailureKind.CONNECT_TIMEOUT,
    Outcome.READ_TIMEOUT: FailureKind.READ_TIMEOUT,
    Outcome.HTTP_429: FailureKind.HTTP_429,
    Outcome.HTTP_5XX: FailureKind.HTTP_5XX,
    Outcome.HTTP_4XX: FailureKind.HTTP_4XX_OTHER,
    Outcome.INVALID_JSON: FailureKind.MALFORMED_RESPONSE,
    Outcome.MALFORMED_RESPONSE: FailureKind.MALFORMED_RESPONSE,
    Outcome.MISSING_LABEL_LOGPROB: FailureKind.MALFORMED_RESPONSE,
    Outcome.NONFINITE_LOGPROB: FailureKind.MALFORMED_RESPONSE,
    Outcome.UNSUPPORTED_FEATURE: FailureKind.UNSUPPORTED_FEATURE,
}


class BreakerState(Enum):
    CLOSED = 'closed'
    OPEN = 'open'
    HALF_OPEN = 'half_open'


class CircuitBreaker:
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

    ``log_name`` prefixes every breaker log line so shared machinery stays
    attributable to the classifier emitting it (fail-open logging discipline:
    the name must be operator-controlled plain text, never request data).
    """

    def __init__(
        self,
        failure_threshold: int = DEFAULT_FAILURE_THRESHOLD,
        cooldown_seconds: float = DEFAULT_COOLDOWN_SECONDS,
        clock: Callable[[], float] = time.monotonic,
        log_name: str = 'ClassifierScore',
    ):
        self.failure_threshold = failure_threshold
        self.cooldown_seconds = cooldown_seconds
        self._clock = clock
        self._log_name = log_name
        self._lock = threading.Lock()
        self._state = BreakerState.CLOSED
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
                return permit == self._generation and self._state != BreakerState.OPEN
        except Exception:
            _safe_log(logging.WARNING, '%s: circuit breaker internal fault', self._log_name)
            return False

    def allow_request(self) -> int | None:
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
                if self._state == BreakerState.CLOSED:
                    return self._generation
                if self._state == BreakerState.OPEN:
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
                        self._state = BreakerState.HALF_OPEN
                        self._generation += 1
                        return self._generation
                    return None
                # HALF_OPEN: exactly one probe is already in flight
                return None
        except Exception:
            _safe_log(logging.WARNING, '%s: circuit breaker internal fault', self._log_name)
            return None

    def record_success(self, permit: int | None) -> None:
        """Mark a request as fully validated; close the breaker.

        Stale permits (from before the current state generation) are ignored
        in every state: they cannot close an OPEN or HALF_OPEN breaker, and
        after recovery they cannot reset the new CLOSED streak either.

        No-throw: the terminal commit must never depend on logging health.
        """
        try:
            with self._lock:
                was_open = self._state != BreakerState.CLOSED
                if self._state == BreakerState.HALF_OPEN:
                    if permit != self._generation:
                        return  # stale result; only the probe may close
                elif self._state == BreakerState.OPEN:
                    return  # stale result while open; ignored
                elif permit != self._generation:
                    # CLOSED: a stale completion must not reset the new streak.
                    return
                self._state = BreakerState.CLOSED
                self._consecutive_failures = 0
                self._open_time_reliable = True
                if was_open:
                    self._generation += 1
            if was_open:
                _safe_log(logging.INFO, '%s: circuit breaker closed (endpoint recovered)', self._log_name)
        except Exception:
            _safe_log(logging.WARNING, '%s: circuit breaker internal fault', self._log_name)

    def abandon_probe(self, permit: int | None) -> None:
        """Resolve a granted probe that was cancelled without producing
        evidence (e.g. task cancellation): re-open with a fresh cooldown.

        Without this, a cancelled HALF_OPEN probe would strand the breaker —
        the single grant was already consumed, so nothing else could ever
        close or re-open it. No failure is counted: cancellation says nothing
        about endpoint health. No-throw.
        """
        try:
            with self._lock:
                if self._state != BreakerState.HALF_OPEN or permit != self._generation:
                    return
                # Read the timestamp BEFORE mutating state; _now() never
                # raises, so the transition always completes. A synthetic
                # timestamp is marked unreliable for admission.
                opened_at, reliable = self._now()
                self._opened_at = opened_at
                self._open_time_reliable = reliable
                self._state = BreakerState.OPEN
                self._generation += 1
            _safe_log(logging.INFO, '%s: half-open probe abandoned; breaker re-opened', self._log_name)
        except Exception:
            _safe_log(logging.WARNING, '%s: circuit breaker internal fault', self._log_name)

    def record_failure(
        self,
        kind: FailureKind,
        permit: int | None,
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
                    '%s: circuit breaker open after %d consecutive failures; fast-failing for %.0fs',
                    self._log_name,
                    self._consecutive_failures,
                    self.cooldown_seconds,
                )
        except Exception:
            _safe_log(logging.WARNING, '%s: circuit breaker internal fault', self._log_name)

    def _record_failure(
        self,
        kind: FailureKind,
        permit: int | None,
        emit_transition_log: bool,
    ) -> bool:
        if kind not in BREAKER_WORTHY_KINDS:
            reopened = False
            with self._lock:
                if self._state == BreakerState.HALF_OPEN and permit == self._generation:
                    # The probe produced no validated score. It proves only
                    # that the host answered, not recovery; restart cooldown.
                    opened_at, reliable = self._now()
                    self._opened_at = opened_at
                    self._open_time_reliable = reliable
                    self._state = BreakerState.OPEN
                    self._generation += 1
                    reopened = True
            if emit_transition_log:
                if reopened:
                    _safe_log(
                        logging.INFO,
                        '%s: non-breaker probe failure (%s); circuit breaker re-opened',
                        self._log_name,
                        kind.value,
                    )
                else:
                    _safe_log(
                        logging.DEBUG,
                        '%s: non-breaker failure kind (%s) recorded without state change',
                        self._log_name,
                        kind.value,
                    )
            return reopened
        with self._lock:
            if self._state == BreakerState.HALF_OPEN:
                if permit != self._generation:
                    return False
                # The probe failed: re-open with a restarted cooldown. The
                # timestamp is read BEFORE mutating state and never raises,
                # so this terminal transition always completes.
                opened_at, reliable = self._now()
                self._consecutive_failures += 1
                self._opened_at = opened_at
                self._open_time_reliable = reliable
                self._state = BreakerState.OPEN
                self._generation += 1
                return True
            if self._state == BreakerState.OPEN:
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
                self._state = BreakerState.OPEN
                self._generation += 1
            else:
                return False
        return True
