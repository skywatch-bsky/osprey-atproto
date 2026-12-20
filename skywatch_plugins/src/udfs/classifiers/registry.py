# pattern: Imperative Shell
"""Per-process classifier registry: ``config/classifiers.yaml`` → specs.

Lazy and lock-guarded: the ruleset file is read and parsed once per process,
on the first ``get_spec()`` call, under a module lock (mirrors the
``udfs/list.py`` rules-path loading pattern, including the
``RULES_PATH = os.getenv('OSPREY_RULES_PATH', 'example_rules/')`` module
constant and its trailing-slash path concatenation).

Inert-by-default posture: an absent file, an unparseable YAML document, or a
document with no ``classifiers`` mapping all yield an EMPTY registry (plus a
one-time log — the load happens once per process, so logs emitted during the
load are naturally one-time). Rules referencing unknown ids then skip as
``skipped_unknown_classifier`` instead of crashing the worker; the worker
never crashes on classifier config.

Per-entry parse failures (see ``udfs/classifiers/config.py``) make that
entry inert and are logged once as ERROR with the classifier id and reason —
never with post text, endpoint URLs, or credentials. ``api_key_env`` values
are carried as names only. The credentials themselves are resolved through
``CONFIG.instance()`` at backend construction, never here.
"""

import logging
import os
import threading
from typing import Union

import yaml

from udfs.classifiers.config import (
    ClassifierSpec,
    ConfigError,
    parse_classifiers_yaml,
)

logger = logging.getLogger(__name__)

RULES_PATH = os.getenv('OSPREY_RULES_PATH', 'example_rules/')

_lock = threading.Lock()
_specs: Union[dict[str, ClassifierSpec], None] = None


def _load() -> dict[str, ClassifierSpec]:
    """Read, parse, and cache the registry. Caller must hold ``_lock``."""
    global _specs
    path = f'{RULES_PATH}config/classifiers.yaml'
    try:
        with open(path, 'r') as f:
            data = yaml.safe_load(f)
    except FileNotFoundError:
        logger.info('no classifiers config at %s; classifier registry is empty', path)
        _specs = {}
        return _specs
    except Exception as exc:
        logger.error(
            'failed to load classifiers config from %s (exception=%s); registry is empty',
            path,
            type(exc).__name__,
        )
        _specs = {}
        return _specs

    parsed = parse_classifiers_yaml(data)
    specs: dict[str, ClassifierSpec] = {}
    for classifier_id, result in parsed.items():
        if isinstance(result, ConfigError):
            logger.error(
                'classifiers.yaml entry %r rejected and left inert: %s',
                result.classifier_id,
                result.reason,
            )
        else:
            specs[classifier_id] = result
    if not specs and not parsed:
        logger.info('classifiers config at %s declared no classifiers; registry is empty', path)
    _specs = specs
    return _specs


def get_spec(classifier_id: str) -> Union[ClassifierSpec, None]:
    """Return the parsed spec for ``classifier_id``, or None when the id is
    unknown, its entry was rejected at parse, or no config exists at all."""
    with _lock:
        if _specs is None:
            _load()
        assert _specs is not None  # for type checkers; _load always assigns
        return _specs.get(classifier_id)


def all_specs() -> dict[str, ClassifierSpec]:
    """Return a copy of every valid spec (diagnostics/tests; never mutated
    by callers — spec dataclasses are frozen but their ``kinds`` mappings
    are read-only by discipline)."""
    with _lock:
        if _specs is None:
            _load()
        assert _specs is not None
        return dict(_specs)


def reset() -> None:
    """Drop the cached registry so the next get_spec() reloads from disk
    (test seam; a real worker process never calls this)."""
    global _specs
    with _lock:
        _specs = None
