# pattern: Functional Core
"""Pure-core schema for ``config/classifiers.yaml`` → validated backend specs.

This module is the parse tier of the classifier framework's two-tier
validation policy:

- **Parse-time entry-level rejection** (here): structural and identity
  failures — unknown backend/family, wrong types, missing required fields,
  empty ``kinds``, ``primary`` not among the declared kinds, more than 26
  kinds on ``systemone`` — make the whole entry inert. The parser never
  silently defaults identity, security, or label-semantic fields; a rejected
  entry comes back as a :class:`ConfigError` carrying the classifier id and
  the reason (the caller logs it once).
- **Runtime field-level degradation** (backend construction + loaders):
  tuning values — ``torch_threads``, ``score_timeout``,
  ``max_in_flight``, ``truncation_max_length``, ``timeout``,
  ``read_timeout``/``connect_timeout``, ``scoring`` — are carried RAW (typed
  ``Any``) so one malformed value degrades independently with a warning
  instead of rejecting an otherwise valid entry.

No I/O here: the input is already-parsed YAML data (a plain object as
returned by ``yaml.safe_load``), and the output is data. Backend specs never
contain resolved credentials — ``api_key_env`` names the environment variable
that the backend resolves through ``CONFIG.instance()`` at construction, so
keys never live in the ruleset or in this module.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, TypeGuard

# ---------------------------------------------------------------------------
# Vocabulary (validated, never defaulted)
# ---------------------------------------------------------------------------

BACKENDS = frozenset({'local', 'http', 'systemone', 'llm'})
LOCAL_FAMILIES = frozenset({'sequence_classification', 'pooled_student'})
SCORING_MODES = frozenset({'exact', 'topk'})

# CoPE-B-S1 answers up to 26 typed Noul questions per request. Jev runs
# questions in parallel, but the request-shape limit is the contract.
SYSTEMONE_MAX_KINDS = 26


@dataclass(frozen=True)
class ConfigError:
    """A rejected classifier entry. The entry is inert; reason is loggable."""

    classifier_id: str
    reason: str


# ---------------------------------------------------------------------------
# Backend specs
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SequenceClassificationSpec:
    """``backend: local`` / ``family: sequence_classification`` (a HF
    ``*ForSequenceClassification`` checkpoint).

    Kinds derive from the checkpoint ``id2label`` at load time.
    ``primary_label`` is validated against ``id2label`` at load, not here:
    parse-time it only needs to be a non-empty string, since the checkpoint
    is not readable during parsing.
    """

    classifier_id: str
    model_dir: str
    sha256: str
    primary_label: str
    # Tuning values below are carried RAW; each is validated/clamped
    # independently at backend construction with a warning.
    torch_threads: Any = None
    score_timeout: Any = None
    max_in_flight: Any = None
    truncation_max_length: Any = None
    backend: str = 'local'
    family: str = 'sequence_classification'


@dataclass(frozen=True)
class PooledStudentSpec:
    """``backend: local`` / ``family: pooled_student`` (an HF encoder +
    pooled-student head, calibrated with temperature).

    One implicit kind (``score``); no ``kinds``/``primary`` in config.
    """

    classifier_id: str
    checkpoint_dir: str
    encoder_dir: str
    sha256: str
    torch_threads: Any = None
    score_timeout: Any = None
    max_in_flight: Any = None
    backend: str = 'local'
    family: str = 'pooled_student'


@dataclass(frozen=True)
class HttpClassifierSpec:
    """``backend: http`` — POST ``{"text": ...}`` → JSON with named float fields.

    ``url`` empty (or absent) keeps the classifier inert: no requests, no
    DNS, no sockets.
    """

    classifier_id: str
    url: str
    kinds: Mapping[str, str]
    primary: str
    api_key_env: str | None = None
    timeout: Any = None
    backend: str = 'http'


@dataclass(frozen=True)
class SystemOneClassifierSpec:
    """``backend: systemone`` — ``POST {base_url}/v1/systemone`` Noul questions.

    All kinds are asked in ONE request (the response carries every answer),
    so sibling ``score_kind`` invocations share it. ``state_field`` set means
    state = ``{state_field: text}``; ``None`` (absent) sends the raw string.
    """

    classifier_id: str
    base_url: str
    model: str
    kinds: Mapping[str, str]
    primary: str
    api_key_env: str | None = None
    state_field: str | None = None
    timeout: Any = None
    backend: str = 'systemone'


@dataclass(frozen=True)
class LlmClassifierSpec:
    """``backend: llm`` — OpenAI-compatible chat completions, P(yes) from
    label-token logprobs.

    Each kind is its own question (its own query); sibling kinds deliberately
    do NOT share a request. ``scoring`` is carried raw when it is a string:
    values outside ``{'exact', 'topk'}`` degrade to the ``exact`` default
    with a warning at construction.
    """

    classifier_id: str
    base_url: str
    model: str
    instruct: str
    kinds: Mapping[str, str]
    primary: str
    api_key_env: str | None = None
    scoring: Any = None
    read_timeout: Any = None
    connect_timeout: Any = None
    backend: str = 'llm'


ClassifierSpec = (
    SequenceClassificationSpec | PooledStudentSpec | HttpClassifierSpec | SystemOneClassifierSpec | LlmClassifierSpec
)


# ---------------------------------------------------------------------------
# Parser
# ---------------------------------------------------------------------------


def parse_classifiers_yaml(data: object) -> dict[str, 'ClassifierSpec | ConfigError']:
    """Parse the ``classifiers.yaml`` document into per-id parse results.

    Returns one entry per top-level key: a frozen spec dataclass for valid
    entries, a :class:`ConfigError` for rejected ones. A document that is not
    a mapping, or has no mapping under ``classifiers``, yields ``{}`` (the
    registry logs that as an empty config). Unknown keys inside an entry are
    ignored (forward compatibility); known-but-wrong fields reject the entry.
    """
    if not isinstance(data, Mapping):
        return {}
    classifiers = data.get('classifiers')
    if not isinstance(classifiers, Mapping):
        return {}

    results: dict[str, ClassifierSpec | ConfigError] = {}
    for classifier_id, entry in classifiers.items():
        if not isinstance(classifier_id, str) or not classifier_id:
            # Non-string/empty ids have no meaningful rule-side spelling.
            results[str(classifier_id)] = ConfigError(
                classifier_id=str(classifier_id),
                reason='classifier id must be a non-empty string',
            )
            continue
        results[classifier_id] = _parse_entry(classifier_id, entry)
    return results


def _error(classifier_id: str, reason: str) -> ConfigError:
    return ConfigError(classifier_id=classifier_id, reason=reason)


def _parse_entry(classifier_id: str, entry: object) -> 'ClassifierSpec | ConfigError':
    if not isinstance(entry, Mapping):
        return _error(classifier_id, 'entry must be a mapping')

    backend = entry.get('backend')
    if not isinstance(backend, str) or backend not in BACKENDS:
        return _error(classifier_id, f'unknown backend {backend!r}; expected one of {sorted(BACKENDS)}')

    if backend == 'local':
        return _parse_local(classifier_id, entry)
    if backend == 'http':
        return _parse_http(classifier_id, entry)
    if backend == 'systemone':
        return _parse_systemone(classifier_id, entry)
    return _parse_llm(classifier_id, entry)


def _non_empty_str(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and bool(value)


def _parse_local(classifier_id: str, entry: Mapping[str, object]) -> 'ClassifierSpec | ConfigError':
    family = entry.get('family')
    if not isinstance(family, str) or family not in LOCAL_FAMILIES:
        return _error(classifier_id, f'unknown family {family!r}; expected one of {sorted(LOCAL_FAMILIES)}')

    sha256 = entry.get('sha256')
    if not _non_empty_str(sha256):
        return _error(classifier_id, 'sha256 is required and must be a non-empty string')
    if family == 'sequence_classification':
        model_dir = entry.get('model_dir')
        if not _non_empty_str(model_dir):
            return _error(classifier_id, 'model_dir is required and must be a non-empty string')
        primary_label = entry.get('primary_label')
        if not _non_empty_str(primary_label):
            return _error(
                classifier_id,
                'primary_label is required and must be a non-empty string (validated against id2label at load)',
            )
        return SequenceClassificationSpec(
            classifier_id=classifier_id,
            model_dir=model_dir,
            sha256=sha256,
            primary_label=primary_label,
            torch_threads=entry.get('torch_threads'),
            score_timeout=entry.get('score_timeout'),
            max_in_flight=entry.get('max_in_flight'),
            truncation_max_length=entry.get('truncation_max_length'),
        )
    checkpoint_dir = entry.get('checkpoint_dir')
    if not _non_empty_str(checkpoint_dir):
        return _error(classifier_id, 'checkpoint_dir is required and must be a non-empty string')
    encoder_dir = entry.get('encoder_dir')
    if not _non_empty_str(encoder_dir):
        return _error(classifier_id, 'encoder_dir is required and must be a non-empty string')
    return PooledStudentSpec(
        classifier_id=classifier_id,
        checkpoint_dir=checkpoint_dir,
        encoder_dir=encoder_dir,
        sha256=sha256,
        torch_threads=entry.get('torch_threads'),
        score_timeout=entry.get('score_timeout'),
        max_in_flight=entry.get('max_in_flight'),
    )


def _parse_api_key_env(classifier_id: str, entry: Mapping[str, object]) -> 'str | None | ConfigError':
    """``api_key_env`` names the env var carrying the key; the key itself
    never lives in the ruleset. Empty string means "no credential" (the
    header is simply omitted); a non-string value is an entry rejection."""
    api_key_env = entry.get('api_key_env')
    if api_key_env is None or api_key_env == '':
        return None
    if not isinstance(api_key_env, str):
        return _error(classifier_id, 'api_key_env must be a string')
    return api_key_env


def _parse_declared_kinds(
    classifier_id: str,
    entry: Mapping[str, object],
    *,
    field_key: str | None,
) -> 'Mapping[str, str] | ConfigError':
    """Validate ``kinds`` for the request-declaring backends.

    ``http`` maps kind → JSON response field name (a flat string);
    ``systemone`` maps kind → ``{instructions: ...}``; ``llm`` maps kind →
    ``{query: ...}``. All three share the same structural contract: non-empty
    mapping of non-empty string kind names, whose values carry one non-empty
    string (flat for http, under ``field_key`` for the nested shapes).
    """
    kinds = entry.get('kinds')
    if not isinstance(kinds, Mapping) or not kinds:
        return _error(classifier_id, 'kinds is required and must be a non-empty mapping')
    parsed: dict[str, str] = {}
    for kind, payload in kinds.items():
        if not isinstance(kind, str) or not kind:
            return _error(classifier_id, f'kind names must be non-empty strings (got {kind!r})')
        if field_key is None:
            value = payload
            if isinstance(payload, Mapping):
                return _error(
                    classifier_id,
                    f'kinds.{kind} must map the kind directly to the response field name (got a mapping)',
                )
        else:
            value = payload.get(field_key) if isinstance(payload, Mapping) else None
        if not _non_empty_str(value):
            return _error(
                classifier_id,
                f'kinds.{kind} must carry a non-empty string {field_key!r}'
                if field_key
                else f'kinds.{kind} must be a non-empty response field name',
            )
        parsed[kind] = value
    return MappingProxyType(parsed)


def _resolve_primary(
    classifier_id: str,
    entry: Mapping[str, object],
    kinds: Mapping[str, str],
) -> 'str | ConfigError':
    """``primary`` defaults to the first declared kind; a declared-but-unknown
    primary is a label-semantic failure, never silently defaulted."""
    primary = entry.get('primary')
    if primary is None:
        return next(iter(kinds))
    if not isinstance(primary, str) or primary not in kinds:
        return _error(
            classifier_id,
            f'primary {primary!r} must be one of the declared kinds {sorted(kinds)}',
        )
    return primary


def _parse_http(classifier_id: str, entry: Mapping[str, object]) -> 'ClassifierSpec | ConfigError':
    url = entry.get('url')
    if url is None:
        url = ''
    if not isinstance(url, str):
        return _error(classifier_id, 'url must be a string (empty/absent keeps the classifier inert)')

    api_key_env = _parse_api_key_env(classifier_id, entry)
    if isinstance(api_key_env, ConfigError):
        return api_key_env

    kinds = _parse_declared_kinds(classifier_id, entry, field_key=None)
    if isinstance(kinds, ConfigError):
        return kinds

    primary = _resolve_primary(classifier_id, entry, kinds)
    if isinstance(primary, ConfigError):
        return primary

    return HttpClassifierSpec(
        classifier_id=classifier_id,
        url=url,
        kinds=kinds,
        primary=primary,
        api_key_env=api_key_env,
        timeout=entry.get('timeout'),
    )


def _parse_systemone(classifier_id: str, entry: Mapping[str, object]) -> 'ClassifierSpec | ConfigError':
    base_url = entry.get('base_url')
    if base_url is None:
        base_url = ''
    if not isinstance(base_url, str):
        return _error(classifier_id, 'base_url must be a string (empty/absent keeps the classifier inert)')

    model = entry.get('model')
    if not _non_empty_str(model):
        return _error(classifier_id, 'model is required and must be a non-empty string')

    api_key_env = _parse_api_key_env(classifier_id, entry)
    if isinstance(api_key_env, ConfigError):
        return api_key_env

    state_field = entry.get('state_field')
    if state_field is not None and not _non_empty_str(state_field):
        return _error(
            classifier_id,
            'state_field must be a non-empty string when set (absent sends raw-string state)',
        )

    kinds = _parse_declared_kinds(classifier_id, entry, field_key='instructions')
    if isinstance(kinds, ConfigError):
        return kinds
    if len(kinds) > SYSTEMONE_MAX_KINDS:
        return _error(
            classifier_id,
            f'systemone accepts at most {SYSTEMONE_MAX_KINDS} kinds per request (got {len(kinds)})',
        )

    primary = _resolve_primary(classifier_id, entry, kinds)
    if isinstance(primary, ConfigError):
        return primary

    return SystemOneClassifierSpec(
        classifier_id=classifier_id,
        base_url=base_url,
        model=model,
        kinds=kinds,
        primary=primary,
        api_key_env=api_key_env,
        state_field=state_field,
        timeout=entry.get('timeout'),
    )


def _parse_llm(classifier_id: str, entry: Mapping[str, object]) -> 'ClassifierSpec | ConfigError':
    base_url = entry.get('base_url')
    if base_url is None:
        base_url = ''
    if not isinstance(base_url, str):
        return _error(classifier_id, 'base_url must be a string (empty/absent keeps the classifier inert)')

    model = entry.get('model')
    if not _non_empty_str(model):
        return _error(classifier_id, 'model is required and must be a non-empty string')

    instruct = entry.get('instruct')
    if not _non_empty_str(instruct):
        return _error(classifier_id, 'instruct is required and must be a non-empty string')

    api_key_env = _parse_api_key_env(classifier_id, entry)
    if isinstance(api_key_env, ConfigError):
        return api_key_env

    # Carried raw when a string: unknown modes degrade to 'exact' with a
    # warning at construction.
    # A non-string scoring is a wrong type and rejects the entry.
    scoring = entry.get('scoring')
    if scoring is not None and not isinstance(scoring, str):
        return _error(classifier_id, "scoring must be a string ('exact' or 'topk')")

    kinds = _parse_declared_kinds(classifier_id, entry, field_key='query')
    if isinstance(kinds, ConfigError):
        return kinds

    primary = _resolve_primary(classifier_id, entry, kinds)
    if isinstance(primary, ConfigError):
        return primary

    return LlmClassifierSpec(
        classifier_id=classifier_id,
        base_url=base_url,
        model=model,
        instruct=instruct,
        kinds=kinds,
        primary=primary,
        api_key_env=api_key_env,
        scoring=scoring,
        read_timeout=entry.get('read_timeout'),
        connect_timeout=entry.get('connect_timeout'),
    )
