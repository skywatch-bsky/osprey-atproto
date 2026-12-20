"""Generic classifier framework: config schema, registry, and shared machinery.

Public surface for the ``ClassifierScore`` UDF and the backend modules:

- ``config`` — pure-core YAML schema → frozen backend specs (parse tier of
  the two-tier validation policy; entry-level rejection happens here).
- ``registry`` — lazy per-process ``classifiers.yaml`` registry
  (``get_spec``/``all_specs``/``reset``).
- ``breaker`` — three-state circuit breaker, parameterized per classifier
  (no singleton), plus the ``Outcome``/``FailureKind`` taxonomy shared by
  the remote backends.
- ``shared_fetch`` — bounded TTL memo + per-key single-flight with the
  backend-specific key contracts (``kind_shared_key`` /
  ``kind_specific_key``).

Fail-open contract for the whole framework: every skip, misconfiguration,
load failure, overload, timeout, breaker trip, or inference error resolves
to ``None`` at the UDF boundary; only caller cancellation propagates. Error
logging carries exception types and operator-controlled names only — never
post text, endpoints, or keys.
"""

from udfs.classifiers.config import (
    BACKENDS,
    LOCAL_FAMILIES,
    SCORING_MODES,
    SYSTEMONE_MAX_KINDS,
    ClassifierSpec,
    ConfigError,
    HttpClassifierSpec,
    LlmClassifierSpec,
    PooledStudentSpec,
    SequenceClassificationSpec,
    SystemOneClassifierSpec,
    parse_classifiers_yaml,
)
from udfs.classifiers.registry import all_specs, get_spec, reset

__all__ = [
    'BACKENDS',
    'LOCAL_FAMILIES',
    'SCORING_MODES',
    'SYSTEMONE_MAX_KINDS',
    'ClassifierSpec',
    'ConfigError',
    'HttpClassifierSpec',
    'LlmClassifierSpec',
    'PooledStudentSpec',
    'SequenceClassificationSpec',
    'SystemOneClassifierSpec',
    'all_specs',
    'get_spec',
    'parse_classifiers_yaml',
    'reset',
]
