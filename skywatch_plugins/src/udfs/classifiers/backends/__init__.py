# pattern: Imperative Shell
"""Backend factory: a parsed classifier spec → its backend instance.

Dispatches on the spec type produced by ``udfs.classifiers.config`` and
owns the per-process backend cache: one lazily-built instance per
configured classifier id, shared by every ``ClassifierScore`` invocation in
the process (the same discipline as the ruleset registry, and the reason a
per-event construction would be wrong — each backend carries its own
circuit breaker, memo, single-flight map, and admission slots, all of
which must persist across invocations to mean anything).

``model_factory`` is the test seam for the local families: it replaces the
real torch builder so tests fake loading/inference without importing torch.
It is honored only when the FIRST build for an id happens; later calls
return the cached instance (a ruleset cannot swap a model at runtime, and
neither can a test that forgets ``backends.reset()``).

The ``llm`` backend is the one construction with a metric seam: its
in-flight tracker publishes ``(current, high_water)`` through the callback
wired here to the ``osprey_classifier_in_flight`` gauges (see
``backends/llm.py``). The other backends expose no tracker — ``http`` and
``systemone`` never counted in-flight — so
their gauge series simply stay at zero.

Construction is no-throw toward the caller: an unexpected construction
failure marks the id failed (one ERROR log, exception type only — the
message could carry endpoint URLs) and every dispatch for it returns
``None`` (the UDF publishes the evaluations-only ``construction_failed``
outcome and fails open — never an inference_error count, since no
inference was attempted). A broken backend must never crash the worker or
retry-storm construction per event.
"""

import logging
import threading
from typing import Callable, Optional, Union

from shared.metrics import prom_metrics
from udfs.classifiers.backends.http import HttpBackend
from udfs.classifiers.backends.llm import LlmBackend
from udfs.classifiers.backends.local import (
    PooledStudentBackend,
    SequenceClassificationBackend,
)
from udfs.classifiers.backends.systemone import SystemOneBackend
from udfs.classifiers.config import (
    HttpClassifierSpec,
    LlmClassifierSpec,
    PooledStudentSpec,
    SequenceClassificationSpec,
    SystemOneClassifierSpec,
)
from udfs.classifiers.registry import get_spec

logger = logging.getLogger(__name__)

Backend = Union[
    SequenceClassificationBackend,
    PooledStudentBackend,
    HttpBackend,
    SystemOneBackend,
    LlmBackend,
]

_lock = threading.Lock()
_backends: dict[str, Backend] = {}
_failed: set[str] = set()


def primary_kind(spec) -> str:
    """The kind a ``score_kind=None`` invocation resolves to.

    Mirrors each backend's own ``None``-kind resolution (the backends still
    enforce it — this exists so the UDF can label the per-kind score
    histogram with the concrete kind name instead of ``None``):
    ``sequence_classification`` → the config's ``primary_label`` (validated
    against ``id2label`` at load), ``pooled_student`` → its single implicit
    kind ``score``, and the request-declaring backends → their parsed
    ``primary``.
    """
    if isinstance(spec, SequenceClassificationSpec):
        return spec.primary_label
    if isinstance(spec, PooledStudentSpec):
        return 'score'
    return spec.primary


def _in_flight_publisher(classifier_id: str) -> Callable[[float, float], None]:
    """Build the ``publish_in_flight`` callback for one ``llm`` backend:
    sets the current and high-water in-flight gauges under the classifier
    label. The tracker already swallows publish failures; this guard keeps
    the contract local so observability can never alter an execution."""

    def publish(current: float, high_water: float) -> None:
        try:
            prom_metrics.classifier_in_flight.labels(classifier=classifier_id).set(current)
            prom_metrics.classifier_in_flight_high_water.labels(classifier=classifier_id).set(high_water)
        except Exception:
            logger.warning('ClassifierScore[%s]: in-flight gauge publication failed', classifier_id)

    return publish


def build_backend(
    spec: Union[
        SequenceClassificationSpec,
        PooledStudentSpec,
        HttpClassifierSpec,
        SystemOneClassifierSpec,
        LlmClassifierSpec,
    ],
    *,
    model_factory: Optional[Callable[[], object]] = None,
) -> Backend:
    """Construct the backend instance for one parsed spec (no caching).

    Raises ``TypeError`` on a spec type this factory does not know — which
    the parser cannot produce today, so a raise here is a programming error,
    not a config problem (config problems reject at parse time).
    """
    if isinstance(spec, SequenceClassificationSpec):
        return SequenceClassificationBackend(spec, model_factory=model_factory)
    if isinstance(spec, PooledStudentSpec):
        return PooledStudentBackend(spec, model_factory=model_factory)
    if isinstance(spec, HttpClassifierSpec):
        return HttpBackend(spec)
    if isinstance(spec, SystemOneClassifierSpec):
        return SystemOneBackend(spec)
    if isinstance(spec, LlmClassifierSpec):
        return LlmBackend(spec, publish_in_flight=_in_flight_publisher(spec.classifier_id))
    raise TypeError(f'unsupported classifier spec type: {type(spec).__name__}')


def get_backend(
    classifier_id: str,
    *,
    model_factory: Optional[Callable[[], object]] = None,
) -> Optional[Backend]:
    """Return the cached backend for ``classifier_id``, building it from the
    registry spec on first use; ``None`` when the id is unknown or its
    backend construction failed.

    Lock ordering is factory lock → registry lock only (the registry never
    calls back into the factory), so the nesting cannot deadlock.
    """
    with _lock:
        cached = _backends.get(classifier_id)
        if cached is not None:
            return cached
        if classifier_id in _failed:
            return None
        spec = get_spec(classifier_id)
        if spec is None:
            return None
        try:
            backend = build_backend(spec, model_factory=model_factory)
        except Exception as exc:
            # One-time ERROR, exception type only — the message could carry
            # endpoint URLs or paths. The classifier stays inert; the UDF
            # fails open with inference_error on every dispatch.
            _failed.add(classifier_id)
            logger.error(
                'ClassifierScore[%s]: backend construction failed and is marked inert (exception=%s)',
                classifier_id,
                type(exc).__name__,
            )
            return None
        _backends[classifier_id] = backend
        return backend


def reset() -> None:
    """Drop the cached backends and failure marks (test seam; a worker
    process never calls this). Local executors are shut down so tests cannot
    leak bridge threads across cases."""
    with _lock:
        backends = list(_backends.values())
        _backends.clear()
        _failed.clear()
    for backend in backends:
        shutdown = getattr(backend, 'shutdown', None)
        if shutdown is None:
            continue
        try:
            shutdown()
        except Exception:
            logger.warning('ClassifierScore: backend shutdown failed during reset')
