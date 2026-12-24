# pattern: Imperative Shell
"""The generic ``ClassifierScore`` UDF: rules declare a classifier by id and
the ruleset's ``config/classifiers.yaml`` decides how it is scored.

A rule invokes::

    ClassifierScore(classifier_id='example-hate', text=..., when_all=[...])

and optionally ``score_kind=...`` to select a non-primary score column.
The return value is ``Optional[float]`` — a probability/score in 0.0-1.0 —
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
import contextlib
import logging
import math
import threading
from typing import TYPE_CHECKING, Optional

from osprey.async_worker.adaptor.interfaces import AsyncUDFBase
from osprey.engine.udf.arguments import ArgumentsBase
from shared.metrics import prom_metrics
from udfs.classifiers.backends import get_backend, primary_kind
from udfs.classifiers.breaker import Outcome
from udfs.classifiers.registry import get_spec

if TYPE_CHECKING:
    from osprey.engine.ast_validator.validation_context import ValidationContext
    from osprey.engine.executor.execution_context import ExecutionContext

logger = logging.getLogger(__name__)


def _safe_log(level: int, msg: str, *args, **kwargs) -> None:
    """Logging call that can never raise — not even from a broken handler.
    The fail-open contract forbids observability from altering an
    execution's outcome."""
    with contextlib.suppress(Exception):
        logger.log(level, msg, *args, **kwargs)


OUTCOME_SCORE = 'score'
OUTCOME_SKIPPED_UNKNOWN_CLASSIFIER = 'skipped_unknown_classifier'
OUTCOME_SKIPPED_EMPTY_TEXT = 'skipped_empty_text'
OUTCOME_SKIPPED_WHEN_ALL_FALSE = 'skipped_when_all_false'
OUTCOME_INFERENCE_ERROR = 'inference_error'
OUTCOME_CONSTRUCTION_FAILED = 'construction_failed'

_INFERENCE_ATTEMPT_OUTCOMES = (frozenset(outcome.value for outcome in Outcome) - {'success'}) | {
    'inference_error',
    'inference_timeout',
}

_LOAD_FAILURE_OUTCOMES = frozenset({'model_load_failed', 'dependency_missing'})

_CLASS_TIMEOUT = 60.0

_unknown_warn_lock = threading.Lock()
_unknown_warned: set[str] = set()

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
        _safe_log(
            logging.WARNING, 'ClassifierScore[%s]: in-flight gauge publication failed', classifier_id
        )


def _exit_in_flight(classifier_id: str) -> None:
    with _in_flight_lock:
        current = max(0, _in_flight_current.get(classifier_id, 0) - 1)
        _in_flight_current[classifier_id] = current
    try:
        prom_metrics.classifier_in_flight.labels(classifier=classifier_id).set(current)
    except Exception:
        _safe_log(
            logging.WARNING, 'ClassifierScore[%s]: in-flight gauge publication failed', classifier_id
        )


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


def _coerce_finite_score(value: object) -> float | None:
    """A finite float from a backend score, else None (overflow-safe: a huge
    int must fail open, not raise out of a scoring path)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        numeric = float(value)
    except OverflowError, ValueError:
        return None
    if not math.isfinite(numeric):
        return None
    return numeric


class ClassifierScoreArguments(ArgumentsBase):
    classifier_id: str
    """Which configured classifier to invoke (declared in the ruleset's config/classifiers.yaml)"""

    text: str
    """The text to score"""

    score_kind: str | None = None
    """Which score to return; unset (None) returns the classifier's primary kind. Any other value — including an empty string — must name a configured kind, or the invocation fails open (returns None)"""

    when_all: list[bool]
    """The classifier is only called when all values in this list are True"""


class ClassifierScore(AsyncUDFBase[ClassifierScoreArguments, Optional[float]]):  # noqa: UP045  # engine rvalue introspection pins typing.Optional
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

    def __init__(self, validation_context: ValidationContext, arguments: ClassifierScoreArguments):
        super().__init__(validation_context, arguments)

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
                prom_metrics.classifier_inference_outcomes.labels(
                    classifier=classifier_id, outcome=outcome
                ).inc()
            except Exception:
                _safe_log(logging.WARNING, 'ClassifierScore[%s]: metric reporting failed', classifier_id)
        if outcome in _LOAD_FAILURE_OUTCOMES:
            try:
                prom_metrics.classifier_model_loaded.labels(classifier=classifier_id).set(0)
            except Exception:
                _safe_log(logging.WARNING, 'ClassifierScore[%s]: metric reporting failed', classifier_id)

    def _publish_score(
        self, classifier_id: str, is_local: bool, kind: str, score: float, duration: float | None
    ) -> None:
        """Success observability: one evaluation increment, one histogram
        observation under the concrete kind label, one duration observation,
        and the local model_loaded gauge."""
        try:
            prom_metrics.classifier_evaluations.labels(
                classifier=classifier_id, outcome=OUTCOME_SCORE
            ).inc()
            prom_metrics.classifier_score.labels(classifier=classifier_id, kind=kind).observe(score)
        except Exception:
            _safe_log(logging.WARNING, 'ClassifierScore[%s]: metric reporting failed', classifier_id)
        if duration is not None:
            numeric_duration = _coerce_finite_score(duration)
            if numeric_duration is not None and numeric_duration >= 0:
                try:
                    prom_metrics.classifier_inference_duration_seconds.labels(
                        classifier=classifier_id
                    ).observe(numeric_duration)
                except Exception:
                    _safe_log(
                        logging.WARNING, 'ClassifierScore[%s]: metric reporting failed', classifier_id
                    )
        if is_local:
            try:
                prom_metrics.classifier_model_loaded.labels(classifier=classifier_id).set(1)
            except Exception:
                _safe_log(logging.WARNING, 'ClassifierScore[%s]: metric reporting failed', classifier_id)

    async def async_execute(
        self, execution_context: ExecutionContext, arguments: ClassifierScoreArguments
    ) -> float | None:
        classifier_id = arguments.classifier_id

        try:
            spec = get_spec(classifier_id)
        except Exception as exc:
            _safe_log(
                logging.WARNING,
                'ClassifierScore[%s]: registry read failed, failing open (exception=%s)',
                classifier_id,
                type(exc).__name__,
            )
            self._publish_evaluation(classifier_id, OUTCOME_CONSTRUCTION_FAILED)
            return None
        if spec is None:
            _warn_unknown_classifier_once(classifier_id)
            self._publish_evaluation(classifier_id, OUTCOME_SKIPPED_UNKNOWN_CLASSIFIER)
            return None

        if not arguments.text:
            self._publish_evaluation(classifier_id, OUTCOME_SKIPPED_EMPTY_TEXT)
            return None

        if not all(arguments.when_all):
            self._publish_evaluation(classifier_id, OUTCOME_SKIPPED_WHEN_ALL_FALSE)
            return None

        kind = primary_kind(spec) if arguments.score_kind is None else arguments.score_kind
        backend = get_backend(classifier_id)
        if backend is None:
            self._publish_evaluation(classifier_id, OUTCOME_CONSTRUCTION_FAILED)
            return None

        is_local = getattr(spec, 'backend', None) == 'local'
        udf_counts_in_flight = getattr(spec, 'backend', None) in ('http', 'systemone')
        if udf_counts_in_flight:
            _enter_in_flight(classifier_id)
        try:
            result = await backend.evaluate(arguments.text, kind)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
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
