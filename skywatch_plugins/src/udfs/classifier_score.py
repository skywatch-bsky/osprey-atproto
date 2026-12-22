# pattern: Imperative Shell
"""The generic ``ClassifierScore`` UDF: rules declare a classifier by id and
the ruleset's ``config/classifiers.yaml`` decides how it is scored.

A rule invokes::

    ClassifierScore(classifier_id='example-hate', text=..., when_all=[...])

and optionally ``score_kind=...`` to select a non-primary score column.
The return value is ``Optional[float]`` — a probability/score in 0.0–1.0 —
under the fail-open contract: every
unknown id, empty text, failed ``when_all`` gate, unknown kind,
misconfiguration, unstaged model, overload, timeout, breaker trip, or
inference error returns ``None`` and only caller cancellation propagates.

Guard order (the first firing wins):

1. unknown ``classifier_id`` (not in the ruleset registry) →
   ``skipped_unknown_classifier`` with a once-per-id warning;
2. empty text → ``skipped_empty_text``;
3. ``when_all`` gate → ``skipped_when_all_false``;
4. unknown ``score_kind`` → the backend's ``skipped_invalid_kind`` result.

Metric publication is owned HERE, exactly once per completed invocation,
from the backend's structured result — a backend publishes nothing, so a
late/duplicated publication is structurally impossible (the local bridge
drops a timed-out thread's result instead of publishing it a second time):

- ``osprey_classifier_evaluations{classifier, outcome}`` — one increment per
  completed invocation;
- ``osprey_classifier_inference_outcomes{classifier, outcome}`` — one
  increment per actually-attempted inference that produced a classified
  failure outcome (remote transport/HTTP/parse labels, internal timeouts,
  inference errors); guard skips and breaker fast-fails are
  evaluations-only;
- ``osprey_classifier_score{classifier, kind}`` — per-kind score histogram.
  The ``kind`` label is bounded by construction: a series is only labeled
  when a score was returned, and backends return scores only for kinds they
  validated against their configured/loaded kinds — event data never
  reaches the label;
- ``osprey_classifier_inference_duration_seconds{classifier}`` — observed
  alongside a fresh score, but only the invocation whose request produced it
  carries a duration (memo hits and sibling joins observe none, so the
  histogram counts real requests — never a fake or replayed latency);
- ``osprey_classifier_model_loaded{classifier}`` — set to 1 when a local
  family produces its first score, to 0 on a load failure;
- ``osprey_classifier_in_flight{classifier}`` /
  ``..._in_flight_high_water{classifier}`` — concurrency accounting, with a
  documented per-backend split: the LLM backend publishes REQUEST-level
  counts through its own tracker (wired by the factory), while the
  ``http``/``systemone`` backends carry no tracker of their own, so this
  module counts concurrent dispatches around ``evaluate()`` for them —
  at any instant that approximates concurrent requests, with memo/breaker
  fast-paths included as negligible-duration samples. Local families are
  admission-bounded and never counted here.

Logging discipline: log lines carry classifier ids (operator-written rule
config), outcome labels, and exception TYPES — never post text, endpoint
URLs, or credential values.
"""

import asyncio
import logging
import math
import threading
from typing import List, Optional

from osprey.async_worker.adaptor.interfaces import AsyncUDFBase
from osprey.engine.ast_validator.validation_context import ValidationContext
from osprey.engine.executor.execution_context import ExecutionContext
from osprey.engine.udf.arguments import ArgumentsBase
from shared.metrics import prom_metrics
from udfs.classifiers.backends import get_backend, primary_kind
from udfs.classifiers.breaker import Outcome
from udfs.classifiers.registry import get_spec

logger = logging.getLogger(__name__)


def _safe_log(level: int, msg: str, *args, **kwargs) -> None:
    """Logging call that can never raise — not even from a broken handler.
    The fail-open contract forbids observability from altering an
    execution's outcome."""
    try:
        logger.log(level, msg, *args, **kwargs)
    except Exception:
        pass


# Outcome label values this UDF publishes for its own guards (the backend
# result outcomes flow through verbatim).
OUTCOME_SCORE = 'score'
OUTCOME_SKIPPED_UNKNOWN_CLASSIFIER = 'skipped_unknown_classifier'
OUTCOME_SKIPPED_EMPTY_TEXT = 'skipped_empty_text'
OUTCOME_SKIPPED_WHEN_ALL_FALSE = 'skipped_when_all_false'
OUTCOME_INFERENCE_ERROR = 'inference_error'
# Pre-inference infrastructure failure: the registry could not be read or the
# backend could not be constructed. No inference was attempted, so this is
# evaluations-only — it must never increment the inference-outcome counter.
OUTCOME_CONSTRUCTION_FAILED = 'construction_failed'

# Outcomes that classify an actually-attempted inference: every granular
# remote classification from udfs.classifiers.breaker.Outcome (minus the
# never-returned 'success' alias), plus the local/bridge inference failures.
# Guard skips (unconfigured/invalid kind/empty text/when_all), breaker
# fast-fails, score_unavailable, and load failures are evaluations-only —
# no inference was attempted (or, for load failures, nothing inferable ran).
_INFERENCE_ATTEMPT_OUTCOMES = (frozenset(outcome.value for outcome in Outcome) - {'success'}) | {
    'inference_error',
    'inference_timeout',
}

# Local-family load failures drive the model_loaded gauge to 0.
_LOAD_FAILURE_OUTCOMES = frozenset({'model_load_failed', 'dependency_missing'})

# The worst-case internal budget across the backends (local internal
# deadlines, remote client timeouts) — the executor wraps every execution in
# asyncio.timeout() with this class budget as the backstop. Asserted by
# tests/udfs/test_async_udf_timeout_budgets.py. Every backend-level budget
# must stay strictly below it.
_CLASS_TIMEOUT = 60.0

# Once-per-id warning state for unknown classifier ids. A lock, not an
# asyncio primitive: the guarded sections are synchronous with no await.
_unknown_warn_lock = threading.Lock()
_unknown_warned: set[str] = set()

# UDF-level in-flight accounting for the tracker-less remote backends
# (``http``, ``systemone``). The guarded sections are synchronous with no
# await between check and mutation, so on the single event-loop thread the
# lock is uncontended; the gauges themselves are published outside the lock
# and never throw.
_in_flight_lock = threading.Lock()
_in_flight_current: dict[str, int] = {}
_in_flight_high_water: dict[str, int] = {}


def _enter_in_flight(classifier_id: str) -> None:
    with _in_flight_lock:
        current = _in_flight_current.get(classifier_id, 0) + 1
        _in_flight_current[classifier_id] = current
        high_water = max(_in_flight_high_water.get(classifier_id, 0), current)
        _in_flight_high_water[classifier_id] = high_water
    try:
        prom_metrics.classifier_in_flight.labels(classifier=classifier_id).set(current)
        prom_metrics.classifier_in_flight_high_water.labels(classifier=classifier_id).set(high_water)
    except Exception:
        _safe_log(logging.WARNING, 'ClassifierScore[%s]: in-flight gauge publication failed', classifier_id)


def _exit_in_flight(classifier_id: str) -> None:
    with _in_flight_lock:
        current = max(0, _in_flight_current.get(classifier_id, 0) - 1)
        _in_flight_current[classifier_id] = current
    try:
        prom_metrics.classifier_in_flight.labels(classifier=classifier_id).set(current)
    except Exception:
        _safe_log(logging.WARNING, 'ClassifierScore[%s]: in-flight gauge publication failed', classifier_id)


def _warn_unknown_classifier_once(classifier_id: str) -> None:
    with _unknown_warn_lock:
        if classifier_id in _unknown_warned:
            return
        _unknown_warned.add(classifier_id)
    _safe_log(
        logging.WARNING,
        'ClassifierScore[%s]: unknown classifier id; not declared in config/classifiers.yaml (outcome=%s)',
        classifier_id,
        OUTCOME_SKIPPED_UNKNOWN_CLASSIFIER,
    )


def _coerce_finite_score(value: object) -> Optional[float]:
    """A finite float from a backend score, else None (overflow-safe: a huge
    int must fail open, not raise out of a scoring path)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        numeric = float(value)
    except (OverflowError, ValueError):
        return None
    if not math.isfinite(numeric):
        return None
    return numeric


class ClassifierScoreArguments(ArgumentsBase):
    classifier_id: str
    """Which configured classifier to invoke (declared in the ruleset's config/classifiers.yaml)"""

    text: str
    """The text to score"""

    score_kind: Optional[str] = None
    """Which score to return; unset (None) returns the classifier's primary kind. Any other value — including an empty string — must name a configured kind, or the invocation fails open (returns None)"""

    when_all: List[bool]
    """The classifier is only called when all values in this list are True"""


class ClassifierScore(AsyncUDFBase[ClassifierScoreArguments, Optional[float]]):
    """Score text with any classifier registered in the ruleset's
    ``config/classifiers.yaml`` (local torch checkpoints, HTTP JSON scorers,
    System One decision models, or OpenAI-compatible LLM logprob scoring).

    Returns the requested kind's score in 0.0-1.0, or ``None`` (fail-open)
    on any skip, misconfiguration, load failure, overload, timeout, breaker
    trip, or inference error. The classifier's primary kind is used only
    for an unset ``score_kind`` (``None``); an explicit value — including
    an empty string — must name a configured kind, and an unknown one skips
    as an invalid kind without inference.
    """

    timeout = _CLASS_TIMEOUT

    def __init__(self, validation_context: 'ValidationContext', arguments: ClassifierScoreArguments):
        super().__init__(validation_context, arguments)
        # The ruleset registry and backend cache are process-level (lazy,
        # lock-guarded) — a per-instance copy would fork breaker/memo state
        # per rule node. Nothing to read from CONFIG here: classifier config
        # lives in config/classifiers.yaml, credentials are resolved inside
        # the backends through CONFIG at construction.

    # -- metric publication (caller-owned, exactly once) ----------------------

    def _publish_evaluation(self, classifier_id: str, outcome: str) -> None:
        """One evaluation counter per completed invocation, plus the
        inference-outcome counter when the outcome classifies an attempted
        inference, plus the local model_loaded gauge on load failures."""
        try:
            prom_metrics.classifier_evaluations.labels(classifier=classifier_id, outcome=outcome).inc()
        except Exception:
            _safe_log(logging.WARNING, 'ClassifierScore[%s]: metric reporting failed', classifier_id)
        if outcome in _INFERENCE_ATTEMPT_OUTCOMES:
            try:
                prom_metrics.classifier_inference_outcomes.labels(classifier=classifier_id, outcome=outcome).inc()
            except Exception:
                _safe_log(logging.WARNING, 'ClassifierScore[%s]: metric reporting failed', classifier_id)
        if outcome in _LOAD_FAILURE_OUTCOMES:
            try:
                prom_metrics.classifier_model_loaded.labels(classifier=classifier_id).set(0)
            except Exception:
                _safe_log(logging.WARNING, 'ClassifierScore[%s]: metric reporting failed', classifier_id)

    def _publish_score(
        self, classifier_id: str, is_local: bool, kind: str, score: float, duration: Optional[float]
    ) -> None:
        """Success observability: one evaluation increment, one histogram
        observation under the concrete kind label, one duration observation,
        and the local model_loaded gauge."""
        try:
            prom_metrics.classifier_evaluations.labels(classifier=classifier_id, outcome=OUTCOME_SCORE).inc()
            prom_metrics.classifier_score.labels(classifier=classifier_id, kind=kind).observe(score)
        except Exception:
            _safe_log(logging.WARNING, 'ClassifierScore[%s]: metric reporting failed', classifier_id)
        if duration is not None:
            numeric_duration = _coerce_finite_score(duration)
            if numeric_duration is not None and numeric_duration >= 0:
                try:
                    prom_metrics.classifier_inference_duration_seconds.labels(classifier=classifier_id).observe(
                        numeric_duration
                    )
                except Exception:
                    _safe_log(logging.WARNING, 'ClassifierScore[%s]: metric reporting failed', classifier_id)
        if is_local:
            try:
                prom_metrics.classifier_model_loaded.labels(classifier=classifier_id).set(1)
            except Exception:
                _safe_log(logging.WARNING, 'ClassifierScore[%s]: metric reporting failed', classifier_id)

    # -- main entry point -----------------------------------------------------

    async def async_execute(
        self, execution_context: ExecutionContext, arguments: ClassifierScoreArguments
    ) -> Optional[float]:
        classifier_id = arguments.classifier_id

        # Guard 1: structural — the id must exist in the ruleset registry.
        try:
            spec = get_spec(classifier_id)
        except Exception as exc:
            # Belt-and-braces: registry reads catch their own I/O failures.
            # An exception here is an infrastructure surprise. Type only.
            _safe_log(
                logging.WARNING,
                'ClassifierScore[%s]: registry read failed, failing open (exception=%s)',
                classifier_id,
                type(exc).__name__,
            )
            # Pre-inference construction failure: no inference was attempted,
            # so it is evaluations-only (never an inference_error count).
            self._publish_evaluation(classifier_id, OUTCOME_CONSTRUCTION_FAILED)
            return None
        if spec is None:
            _warn_unknown_classifier_once(classifier_id)
            self._publish_evaluation(classifier_id, OUTCOME_SKIPPED_UNKNOWN_CLASSIFIER)
            return None

        # Guard 2: empty text (zero side effects — no backend, no admission).
        if not arguments.text:
            self._publish_evaluation(classifier_id, OUTCOME_SKIPPED_EMPTY_TEXT)
            return None

        # Guard 3: the when_all gate.
        if not all(arguments.when_all):
            self._publish_evaluation(classifier_id, OUTCOME_SKIPPED_WHEN_ALL_FALSE)
            return None

        # Guard 4 (unknown kind) is enforced by the backend against its
        # configured/loaded kinds — including the local family whose kinds
        # derive from the checkpoint at load — and flows back as a
        # skipped_invalid_kind result below. Only an unset score_kind (None)
        # resolves to the primary kind: an explicit value — including an
        # empty string — is handed to the backend verbatim, so an unknown
        # one (e.g. '') skips as an invalid kind without any inference.
        kind = primary_kind(spec) if arguments.score_kind is None else arguments.score_kind
        backend = get_backend(classifier_id)
        if backend is None:
            # Known spec but construction failed (marked inert by the
            # factory): fail open rather than crash the worker. Pre-inference
            # construction failure — no inference was attempted, so it is
            # evaluations-only (never an inference_error count).
            self._publish_evaluation(classifier_id, OUTCOME_CONSTRUCTION_FAILED)
            return None

        is_local = getattr(spec, 'backend', None) == 'local'
        # The LLM backend tracks request-level concurrency through its own
        # tracker (factory-wired); the http/systemone backends carry no
        # tracker, so this module counts concurrent dispatches for them.
        udf_counts_in_flight = getattr(spec, 'backend', None) in ('http', 'systemone')
        if udf_counts_in_flight:
            _enter_in_flight(classifier_id)
        try:
            result = await backend.evaluate(arguments.text, kind)
        except asyncio.CancelledError:
            # Caller cancellation: publish nothing (the caller never
            # observed a result), and let the backend-owned cleanup
            # (admission slots, breaker probes) settle inside evaluate.
            raise
        except Exception as exc:
            # Backend evaluate is fail-open by contract; this covers
            # infrastructure surprises in the dispatch plumbing itself.
            _safe_log(
                logging.WARNING,
                'ClassifierScore[%s]: backend dispatch failed, failing open (exception=%s)',
                classifier_id,
                type(exc).__name__,
            )
            self._publish_evaluation(classifier_id, OUTCOME_INFERENCE_ERROR)
            return None
        finally:
            if udf_counts_in_flight:
                _exit_in_flight(classifier_id)

        outcome = getattr(result, 'outcome', None) or OUTCOME_INFERENCE_ERROR
        if outcome == OUTCOME_SCORE:
            score = _coerce_finite_score(getattr(result, 'score', None))
            if score is None:
                # Backend contract breach (a non-finite score): fail open
                # rather than hand the engine a poisoned number.
                _safe_log(
                    logging.WARNING,
                    'ClassifierScore[%s]: backend returned a non-finite score; failing open',
                    classifier_id,
                )
                self._publish_evaluation(classifier_id, OUTCOME_INFERENCE_ERROR)
                return None
            self._publish_score(
                classifier_id,
                is_local,
                kind,
                score,
                getattr(result, 'duration', None),
            )
            return score

        self._publish_evaluation(classifier_id, outcome)
        return None
