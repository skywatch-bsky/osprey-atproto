"""Breaker tests for ``udfs/classifiers/breaker.py`` — ported from the
ShieldEvaluate breaker suite (``tests/udfs/test_shield.py::TestCircuitBreaker``)
with behavior-identical expectations against the parameterized instance.

Pure-breaker unit tests with an injected fake clock — no sleeps, no poking.
``allow_request()`` returns a generation-scoped permit (int) or None; results
are reported back with the same permit, and stale permits (from requests
admitted in an earlier breaker state) must not mutate OPEN/HALF_OPEN.
"""

import logging

import pytest
from udfs.classifiers.breaker import (
    CircuitBreaker,
    FailureKind,
)


class FakeClock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class TestCircuitBreaker:
    def _breaker(self, threshold=3, cooldown=60.0):
        clock = FakeClock()
        return CircuitBreaker(failure_threshold=threshold, cooldown_seconds=cooldown, clock=clock), clock

    def test_below_threshold_stays_closed(self):
        cb, _ = self._breaker(threshold=3)
        cb.record_failure(FailureKind.CONNECTION_ERROR, cb.allow_request())
        cb.record_failure(FailureKind.CONNECTION_ERROR, cb.allow_request())
        assert cb.allow_request() is not None

    def test_opens_at_threshold(self):
        cb, _ = self._breaker(threshold=3)
        for _ in range(3):
            cb.record_failure(FailureKind.CONNECTION_ERROR, cb.allow_request())
        assert cb.allow_request() is None

    def test_open_refuses_within_cooldown(self):
        cb, clock = self._breaker(threshold=2, cooldown=60.0)
        cb.record_failure(FailureKind.HTTP_5XX, cb.allow_request())
        cb.record_failure(FailureKind.HTTP_5XX, cb.allow_request())
        assert cb.allow_request() is None
        # Still within cooldown -> refused
        clock.advance(30)
        assert cb.allow_request() is None

    def test_cooldown_elapsed_allows_exactly_one_probe(self):
        cb, clock = self._breaker(threshold=2, cooldown=60.0)
        cb.record_failure(FailureKind.CONNECTION_ERROR, cb.allow_request())
        cb.record_failure(FailureKind.CONNECTION_ERROR, cb.allow_request())
        clock.advance(60.0)
        assert cb.allow_request() is not None  # the single HALF_OPEN probe
        assert cb.allow_request() is None  # concurrent callers fast-fail
        assert cb.allow_request() is None

    def test_probe_success_closes_and_resets(self):
        cb, clock = self._breaker(threshold=2, cooldown=60.0)
        cb.record_failure(FailureKind.CONNECTION_ERROR, cb.allow_request())
        cb.record_failure(FailureKind.CONNECTION_ERROR, cb.allow_request())
        clock.advance(60.0)
        probe_permit = cb.allow_request()
        assert probe_permit is not None
        cb.record_success(probe_permit)
        assert cb.allow_request() is not None  # closed; counters reset
        # A single new failure does not re-open (streak was reset)
        cb.record_failure(FailureKind.CONNECTION_ERROR, cb.allow_request())
        assert cb.allow_request() is not None

    def test_probe_failure_reopens_with_restarted_cooldown(self):
        cb, clock = self._breaker(threshold=2, cooldown=60.0)
        cb.record_failure(FailureKind.CONNECTION_ERROR, cb.allow_request())
        cb.record_failure(FailureKind.CONNECTION_ERROR, cb.allow_request())
        clock.advance(60.0)
        probe_permit = cb.allow_request()
        assert probe_permit is not None
        cb.record_failure(FailureKind.READ_TIMEOUT, probe_permit)  # probe fails
        # Cooldown restarted from the failing probe
        clock.advance(59.9)
        assert cb.allow_request() is None
        clock.advance(0.1)
        assert cb.allow_request() is not None

    @pytest.mark.parametrize(
        'kind',
        [
            FailureKind.CONNECTION_ERROR,
            FailureKind.CONNECT_TIMEOUT,
            FailureKind.READ_TIMEOUT,
            FailureKind.HTTP_429,
            FailureKind.HTTP_5XX,
            FailureKind.MALFORMED_RESPONSE,
        ],
    )
    def test_worthy_kinds_each_count(self, kind):
        cb, _ = self._breaker(threshold=3)
        for _ in range(3):
            cb.record_failure(kind, cb.allow_request())
        assert cb.allow_request() is None

    @pytest.mark.parametrize(
        'kind',
        [
            FailureKind.HTTP_4XX_OTHER,
            FailureKind.UNSUPPORTED_FEATURE,
        ],
    )
    def test_non_worthy_kinds_never_trip(self, kind):
        cb, _ = self._breaker(threshold=2)
        for _ in range(10):
            cb.record_failure(kind, cb.allow_request())
        assert cb.allow_request() is not None

    def test_non_worthy_failure_while_probe_in_flight_reopens_breaker(self):
        """Only a validated score closes HALF_OPEN; a deterministic probe
        failure resolves the probe by restarting cooldown."""
        cb, clock = self._breaker(threshold=2, cooldown=60.0)
        cb.record_failure(FailureKind.CONNECTION_ERROR, cb.allow_request())
        cb.record_failure(FailureKind.CONNECTION_ERROR, cb.allow_request())
        clock.advance(60.0)
        probe_permit = cb.allow_request()
        assert probe_permit is not None
        cb.record_failure(FailureKind.HTTP_4XX_OTHER, probe_permit)
        assert cb.allow_request() is None
        clock.advance(59.9)
        assert cb.allow_request() is None
        clock.advance(0.1)
        assert cb.allow_request() is not None

    def test_stale_closed_success_cannot_close_half_open(self):
        """A result from a request admitted while CLOSED completing during the
        HALF_OPEN probe must not close the breaker (adversarial repro)."""
        cb, clock = self._breaker(threshold=2, cooldown=60.0)
        stale_permit = cb.allow_request()  # admitted while CLOSED
        cb.record_failure(FailureKind.CONNECTION_ERROR, cb.allow_request())
        cb.record_failure(FailureKind.CONNECTION_ERROR, cb.allow_request())
        clock.advance(60.0)
        probe_permit = cb.allow_request()
        assert probe_permit is not None
        cb.record_success(stale_permit)  # stale result lands
        assert cb.allow_request() is None  # still HALF_OPEN — not closed
        # The probe's own failure still reopens with a restarted cooldown
        cb.record_failure(FailureKind.READ_TIMEOUT, probe_permit)
        clock.advance(59.0)
        assert cb.allow_request() is None

    def test_stale_closed_failure_cannot_extend_cooldown(self):
        cb, clock = self._breaker(threshold=2, cooldown=60.0)
        stale_permit = cb.allow_request()  # admitted while CLOSED
        cb.record_failure(FailureKind.CONNECTION_ERROR, cb.allow_request())
        cb.record_failure(FailureKind.CONNECTION_ERROR, cb.allow_request())
        clock.advance(30.0)
        # Stale failure lands mid-cooldown; must NOT restart the cooldown.
        cb.record_failure(FailureKind.CONNECTION_ERROR, stale_permit)
        clock.advance(30.0)  # exactly 60s since the breaker opened
        assert cb.allow_request() is not None

    def test_stale_success_while_open_ignored(self):
        cb, clock = self._breaker(threshold=2, cooldown=60.0)
        stale_permit = cb.allow_request()
        cb.record_failure(FailureKind.CONNECTION_ERROR, cb.allow_request())
        cb.record_failure(FailureKind.CONNECTION_ERROR, cb.allow_request())
        cb.record_success(stale_permit)  # stale success while OPEN
        assert cb.allow_request() is None  # still OPEN

    def test_clock_fault_during_probe_failure_does_not_strand(self):
        """A raising injected clock while resolving a failed HALF_OPEN probe
        must not leave the breaker stranded (the transition aborted
        mid-mutation would otherwise never recover)."""

        class FlakyClock:
            def __init__(self):
                self.now = 1000.0
                self.fault = False

            def __call__(self):
                if self.fault:
                    raise RuntimeError('clock broken')
                return self.now

            def advance(self, s):
                self.now += s

        clock = FlakyClock()
        cb = CircuitBreaker(failure_threshold=1, cooldown_seconds=60.0, clock=clock)
        cb.record_failure(FailureKind.CONNECTION_ERROR, cb.allow_request())
        clock.advance(60.0)
        probe_permit = cb.allow_request()
        assert probe_permit is not None
        clock.fault = True
        cb.record_failure(FailureKind.READ_TIMEOUT, probe_permit)  # clock faults inside
        clock.fault = False
        # The probe was still resolved: breaker is OPEN, not stranded HALF_OPEN
        assert cb.allow_request() is None
        clock.advance(120.0)
        assert cb.allow_request() is not None  # a new probe is grantable

    def test_clock_fault_during_abandon_does_not_strand(self):
        class FlakyClock:
            def __init__(self):
                self.now = 1000.0
                self.fault = False

            def __call__(self):
                if self.fault:
                    raise RuntimeError('clock broken')
                return self.now

            def advance(self, s):
                self.now += s

        clock = FlakyClock()
        cb = CircuitBreaker(failure_threshold=1, cooldown_seconds=60.0, clock=clock)
        cb.record_failure(FailureKind.CONNECTION_ERROR, cb.allow_request())
        clock.advance(60.0)
        probe_permit = cb.allow_request()
        clock.fault = True
        cb.abandon_probe(probe_permit)
        clock.fault = False
        assert cb.allow_request() is None  # re-opened, not stranded
        clock.advance(120.0)
        assert cb.allow_request() is not None

    def test_synthetic_open_timestamp_requires_full_cooldown_after_recovery(self):
        """A clock fault during the CLOSED->OPEN trip must not let the next
        real clock read grant a probe instantly — the open time is
        re-anchored and a full cooldown is enforced."""

        class FlakyClock:
            def __init__(self):
                self.now = 1000.0
                self.fault = False

            def __call__(self):
                if self.fault:
                    raise RuntimeError('clock broken')
                return self.now

            def advance(self, s):
                self.now += s

        clock = FlakyClock()
        cb = CircuitBreaker(failure_threshold=1, cooldown_seconds=60.0, clock=clock)
        clock.fault = True
        cb.record_failure(FailureKind.CONNECTION_ERROR, cb.allow_request())  # synthetic trip
        clock.fault = False
        # Recovery: admission denied (re-anchored to the real read), NOT granted
        assert cb.allow_request() is None
        clock.advance(59.9)
        assert cb.allow_request() is None
        clock.advance(0.1)
        assert cb.allow_request() is not None

    def test_persistent_clock_fault_denies_admission(self):
        """While the clock is faulty, an OPEN breaker must deny admission
        rather than serially admitting probes on synthetic timestamps."""

        class FlakyClock:
            def __init__(self):
                self.now = 1000.0
                self.fault = False

            def __call__(self):
                if self.fault:
                    raise RuntimeError('clock broken')
                return self.now

            def advance(self, s):
                self.now += s

        clock = FlakyClock()
        cb = CircuitBreaker(failure_threshold=1, cooldown_seconds=60.0, clock=clock)
        cb.record_failure(FailureKind.CONNECTION_ERROR, cb.allow_request())
        clock.fault = True
        for _ in range(10):
            assert cb.allow_request() is None
        # A probe resolved under a dead clock re-opens synthetically and still
        # denies admission until a real re-anchor plus a full cooldown.
        clock.fault = False
        clock.advance(60.0)
        permit = cb.allow_request()
        assert permit is not None
        clock.fault = True
        cb.record_failure(FailureKind.READ_TIMEOUT, permit)  # synthetic re-open
        for _ in range(10):
            assert cb.allow_request() is None
        clock.fault = False
        # The first reliable read only re-anchors the synthetic open time.
        assert cb.allow_request() is None
        clock.advance(59.9)
        assert cb.allow_request() is None
        clock.advance(0.1)
        assert cb.allow_request() is not None

    @pytest.mark.parametrize('invalid', [float('nan'), float('inf'), float('-inf'), 'bad'])
    def test_invalid_clock_values_require_reanchor_and_full_cooldown(self, invalid):
        class RecoveringClock:
            value = invalid

            def __call__(self):
                return self.value

        clock = RecoveringClock()
        cb = CircuitBreaker(failure_threshold=1, cooldown_seconds=60.0, clock=clock)
        permit = cb.allow_request()
        cb.record_failure(FailureKind.CONNECTION_ERROR, permit)
        assert cb.allow_request() is None
        clock.value = 1000.0
        assert cb.allow_request() is None  # reliable read re-anchors only
        clock.value = 1059.9
        assert cb.allow_request() is None
        clock.value = 1060.0
        assert cb.allow_request() is not None

    def test_reentrant_logging_handler_cannot_deadlock_breaker_lock(self):
        class ReentrantHandler(logging.Handler):
            def __init__(self, breaker):
                super().__init__()
                self.breaker = breaker

            def emit(self, record):
                self.breaker.allow_request()

        cb, clock = self._breaker(threshold=1, cooldown=60.0)
        permit = cb.allow_request()
        cb.record_failure(FailureKind.CONNECTION_ERROR, permit)
        clock.advance(60.0)
        probe = cb.allow_request()
        handler = ReentrantHandler(cb)
        breaker_logger = logging.getLogger('udfs.classifiers.breaker')
        breaker_logger.addHandler(handler)
        try:
            cb.record_failure(FailureKind.CONNECTION_ERROR, probe)
        finally:
            breaker_logger.removeHandler(handler)
        assert cb.allow_request() is None

    def test_interleaved_success_resets_counter(self):
        cb, _ = self._breaker(threshold=3)
        cb.record_failure(FailureKind.CONNECTION_ERROR, cb.allow_request())
        cb.record_failure(FailureKind.CONNECTION_ERROR, cb.allow_request())
        cb.record_success(cb.allow_request())
        cb.record_failure(FailureKind.CONNECTION_ERROR, cb.allow_request())
        cb.record_failure(FailureKind.CONNECTION_ERROR, cb.allow_request())
        assert cb.allow_request() is not None  # never reached the threshold

    def test_stale_results_ignored_after_recovery(self):
        """After HALF_OPEN -> CLOSED recovery, a stale pre-recovery result
        must not reset the new failure streak (adversarial repro)."""
        cb, clock = self._breaker(threshold=2, cooldown=60.0)
        stale_permit = cb.allow_request()  # admitted before the outage
        cb.record_failure(FailureKind.CONNECTION_ERROR, cb.allow_request())
        cb.record_failure(FailureKind.CONNECTION_ERROR, cb.allow_request())
        clock.advance(60.0)
        probe_permit = cb.allow_request()
        cb.record_success(probe_permit)  # recovery; generation advanced
        # New failure starts a fresh streak
        cb.record_failure(FailureKind.CONNECTION_ERROR, cb.allow_request())
        # Stale pre-recovery success landing now must NOT reset the streak
        cb.record_success(stale_permit)
        # A second current failure still trips the breaker — proving the
        # stale success did not reset the count to zero
        cb.record_failure(FailureKind.CONNECTION_ERROR, cb.allow_request())
        assert cb.allow_request() is None

    def test_stale_failure_after_recovery_not_counted(self):
        cb, clock = self._breaker(threshold=2, cooldown=60.0)
        stale_permit = cb.allow_request()
        cb.record_failure(FailureKind.CONNECTION_ERROR, cb.allow_request())
        cb.record_failure(FailureKind.CONNECTION_ERROR, cb.allow_request())
        clock.advance(60.0)
        cb.record_success(cb.allow_request())  # recovery
        # A stale pre-recovery failure must not count into the new streak
        cb.record_failure(FailureKind.CONNECTION_ERROR, stale_permit)
        assert cb.allow_request() is not None  # not tripped

    def test_abandoned_probe_reopens_without_counting(self):
        """A cancelled probe re-opens the breaker with a fresh cooldown and
        does not count a failure (cancellation is not endpoint evidence)."""
        cb, clock = self._breaker(threshold=2, cooldown=60.0)
        cb.record_failure(FailureKind.CONNECTION_ERROR, cb.allow_request())
        cb.record_failure(FailureKind.CONNECTION_ERROR, cb.allow_request())
        clock.advance(60.0)
        probe_permit = cb.allow_request()
        assert probe_permit is not None
        cb.abandon_probe(probe_permit)
        assert cb.allow_request() is None  # re-opened
        clock.advance(60.0)
        assert cb.allow_request() is not None  # fresh probe granted after cooldown

    def test_begin_request_is_atomic_start_boundary(self):
        breaker = CircuitBreaker(failure_threshold=1, cooldown_seconds=60.0)
        started_permit = breaker.allow_request()
        assert breaker.begin_request(started_permit) is True
        # Another admitted request opens the breaker after the first request
        # has started. The started call may finish, but its result is stale.
        breaker.record_failure(FailureKind.CONNECTION_ERROR, breaker.allow_request())
        assert breaker.allow_request() is None
        breaker.record_success(started_permit)
        assert breaker.allow_request() is None


def test_instances_are_independent_no_module_singleton():
    """The shared machinery is parameterized per classifier: two breakers do
    not share state (the old shield module-level _BREAKER is gone)."""
    first = CircuitBreaker(failure_threshold=1, cooldown_seconds=60.0)
    second = CircuitBreaker(failure_threshold=1, cooldown_seconds=60.0)
    first.record_failure(FailureKind.CONNECTION_ERROR, first.allow_request())
    assert first.allow_request() is None
    assert second.allow_request() is not None
