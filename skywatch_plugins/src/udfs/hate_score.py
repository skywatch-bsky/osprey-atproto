"""Score post text for hate speech with a locally hosted binary classifier.

``SkywatchHateScore`` hosts the DynaBench R4 "target model"
(``facebook/roberta-hate-speech-dynabench-r4-target``, Vidgen et al.,
"Learning from the Worst", ACL 2021 — M4 target model) as an in-process CPU
UDF. The checkpoint is a ``RobertaForSequenceClassification`` whose declared
``id2label`` is authoritative: ``{"0": "nothate", "1": "hate"}``, so the
returned value is ``softmax(logits)[OSPREY_HATE_POSITIVE_INDEX]`` = **P(hate)**
(positive index defaults to 1). The training data (DynaHate) is
human-annotated, adversarially collected text — not Bluesky-specific, so
scores are indicative, not calibrated for this platform. The UDF is
deliberately checkpoint-agnostic: any directory holding a
``*ForSequenceClassification`` safetensors/pytorch checkpoint plus a
tokenizer works; swapping checkpoints touches only the staged files, the
pinned digest, and ``OSPREY_HATE_POSITIVE_INDEX``.

Score semantics
---------------
Input contract: raw or CleanString-normalized post text (the rule passes
``PostTextCleaned``), truncated by the tokenizer at 128 tokens (RoBERTa's
maximum is 512; posts are short and 128 keeps CPU latency low). There is no
temperature calibration — softmax is used raw.

Everything fails open: unconfigured env, empty text, a false ``when_all``
item, a saturated admission gate, an expired internal deadline,
missing/corrupt checkpoint files, a configured sha256 mismatch, absent
torch/transformers, or any inference error returns ``None`` — never a
raised exception and never a fabricated 0.0/0.5/1.0.
**Caller cancellation is the one exception to the ``None`` contract**: the
``CancelledError`` propagates to the caller (who cancelled and never
observed a result), nothing is published, and the already-admitted thread
work runs to completion so it can release its admission slot.

Loading
-------
The model loads lazily inside the executor bridge on the first execution
that needs it, once per process, under a single lock (single-flight). A
failed load is retried at most once per 60 s; within that window
executions fail open against the cached failure. A successful load is
cached for the process lifetime — changing checkpoints requires a worker
restart.

Threading note and admission control
------------------------------------
The forward pass runs inside a dedicated single-worker
``ThreadPoolExecutor`` bridge, so the event loop stays responsive. Unlike
the low-volume standard_site title scorer, posts are orders of magnitude
more frequent: a saturated worker would otherwise turn long queue waits
into outer-timeout node errors (the async runtime converts an outer UDF
timeout expiry into ``NodeErrorInfo``/``Err``, not a fail-open ``None``).
Bounded admission fixes that: at most ``_MAX_IN_FLIGHT`` calls (one
running + one queued) are admitted per process; further calls return
``None`` with the ``skipped_overloaded`` outcome immediately. The slot is
owned by the submitted worker wrapper — its thread-side ``finally``
releases it when the callable actually finishes, so a timed-out or
cancelled caller can never free a slot early and repeated timed-out calls
cannot accumulate executor work beyond the bound. The await uses
``asyncio.wait_for(asyncio.shield(inner), ...)``: on expiry only the outer
shield is cancelled while the admitted work continues to completion.
Outcome publication is caller-owned: the wrapper returns a structured
``(outcome, score, duration)`` result and ``async_execute`` publishes
every counter/histogram exactly once — a late-completing timed-out thread's
result is discarded instead of double-counted. Even with the gate, English
post volume can keep the scorer near saturation: watch
``skipped_overloaded`` / ``inference_timeout`` rates and revisit
``OSPREY_HATE_LOCAL_TORCH_THREADS`` (default 2 in compose) or the SML gate
if they sustain non-trivial rates.

Dependency invariant
--------------------
Registration imports every UDF module at startup and the worker/UI images
share the same plugin code, so this module must import cleanly with torch
absent. All torch/transformers imports live inside the model factory body
— never at module top level.
"""

import asyncio
import hashlib
import json
import logging
import math
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, List, Optional, Tuple

from osprey.async_worker.adaptor.interfaces import AsyncUDFBase
from osprey.engine.ast_validator.validation_context import ValidationContext
from osprey.engine.executor.execution_context import ExecutionContext
from osprey.engine.udf.arguments import ArgumentsBase
from osprey.worker.lib.singletons import CONFIG
from shared.metrics import prom_metrics

logger = logging.getLogger(__name__)


def _safe_log(level: int, msg: str, *args, **kwargs) -> None:
    """Logging call that can never raise — not even from a broken handler.

    Used for every log reachable from execute(): the fail-open contract
    forbids observability (logging included) from altering an execution's
    outcome. Never recursively logs its own failure.
    """
    try:
        logger.log(level, msg, *args, **kwargs)
    except Exception:
        pass


# Module-level indirection so tests can inject a clock; never patch
# time.monotonic itself (shared stdlib state under ddtrace).
_now = time.monotonic

_DEFAULT_TORCH_THREADS = 4
_LOCAL_MODEL_RETRY_SECONDS = 60.0
_MAX_LENGTH_TOKENS = 128

# Bounded admission: one inference running + one queued. A third concurrent
# call fails open with ``skipped_overloaded`` instead of queueing unboundedly.
_MAX_IN_FLIGHT = 2

# Internal deadline for one admitted execution (queue wait + load-or-cache +
# forward pass). The class-level ``timeout`` below stays purely a backstop
# above this; steady state must never reach it.
_DEFAULT_SCORE_TIMEOUT = 30.0
_CLASS_TIMEOUT = 60.0

_REQUIRED_MODEL_FILES = ('config.json', 'tokenizer_config.json')
_TOKENIZER_PAYLOAD_FAST = ('tokenizer.json',)
_TOKENIZER_PAYLOAD_LEGACY = ('vocab.json', 'merges.txt')
_TOKENIZER_PAYLOAD_WORDPIECE = ('vocab.txt',)
_WEIGHT_FILES = ('model.safetensors', 'pytorch_model.bin')

# Outcome label values for hate_score_evaluations. Load outcomes are reported
# by async_execute when the loader hands back a failure (fresh or
# suppressed); cancelled calls publish nothing (the caller never observed a
# result and the thread-side late result is dropped).
OUTCOME_SCORE = 'score'
OUTCOME_SKIPPED_UNCONFIGURED = 'skipped_unconfigured'
OUTCOME_SKIPPED_EMPTY_TEXT = 'skipped_empty_text'
OUTCOME_SKIPPED_WHEN_ALL_FALSE = 'skipped_when_all_false'
OUTCOME_SKIPPED_OVERLOADED = 'skipped_overloaded'
OUTCOME_INFERENCE_TIMEOUT = 'inference_timeout'
OUTCOME_MODEL_LOAD_FAILED = 'model_load_failed'
OUTCOME_DEPENDENCY_MISSING = 'dependency_missing'
OUTCOME_INFERENCE_ERROR = 'inference_error'


def _parse_torch_threads(value: Any, default: int = _DEFAULT_TORCH_THREADS) -> int:
    """Validate ``OSPREY_HATE_LOCAL_TORCH_THREADS``; invalid → default, too
    large → clamped to the host core count."""
    cpu_count = os.cpu_count() or default
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        _safe_log(
            logging.WARNING,
            'SkywatchHateScore: invalid OSPREY_HATE_LOCAL_TORCH_THREADS=%r; using default %d',
            value,
            default,
        )
        return default
    return max(1, min(value, cpu_count))


def _parse_score_timeout(value: Any, default: float = _DEFAULT_SCORE_TIMEOUT) -> float:
    """Validate ``OSPREY_HATE_LOCAL_SCORE_TIMEOUT``.

    Must be a finite number with ``0 < value < _CLASS_TIMEOUT`` — anything
    else (NaN, ±inf, ≤ 0, ≥ the class backstop) falls back to the default
    with a warning, keeping the internal deadline safely inside the runtime's
    class-level budget.
    """
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(float(value))
        or float(value) <= 0
        or float(value) >= _CLASS_TIMEOUT
    ):
        _safe_log(
            logging.WARNING,
            'SkywatchHateScore: invalid OSPREY_HATE_LOCAL_SCORE_TIMEOUT=%r; using default %r',
            value,
            default,
        )
        return default
    return float(value)


def _sha256_file(path: str) -> str:
    """Streamed sha256 hex digest (the checkpoint is ~500 MB; ~1-2 s once)."""
    digest = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


class _ModelLoadError(Exception):
    """Deterministic checkpoint/validation failure. ``str()`` carries only
    static facts (file names, digests) — never document content."""


class _HateModelIdentity:
    """Validated identity card of a checkpoint: the label count derived from
    ``id2label`` (this config family carries no literal ``num_labels``) and
    the configured positive-class index."""

    __slots__ = ('label_count', 'positive_index')

    def __init__(self, label_count: int, positive_index: int):
        self.label_count = label_count
        self.positive_index = positive_index


def _read_model_identity(
    model_dir: str, expected_sha256: Optional[str] = None, positive_index: int = 1
) -> _HateModelIdentity:
    """Validate the staged checkpoint before any heavy work.

    Pure filesystem + JSON validation: required files present, exactly one
    weight file, a tokenizer payload in one of the three supported shapes,
    ``config.json`` parseable with a non-empty ``id2label`` (the label-count
    source of truth for this config family), the positive index in range,
    and — when configured — the sha256 anchor of the staged weights. Raises
    ``_ModelLoadError`` on any failure.
    """
    if isinstance(positive_index, bool) or not isinstance(positive_index, int):
        raise _ModelLoadError(f'OSPREY_HATE_POSITIVE_INDEX must be an int, got {type(positive_index).__name__}')

    for name in _REQUIRED_MODEL_FILES:
        if not os.path.isfile(os.path.join(model_dir, name)):
            raise _ModelLoadError(f'model file missing: {name}')

    payload_shapes = (
        _TOKENIZER_PAYLOAD_FAST,
        _TOKENIZER_PAYLOAD_LEGACY,
        _TOKENIZER_PAYLOAD_WORDPIECE,
    )
    if not any(
        all(os.path.isfile(os.path.join(model_dir, name)) for name in shape) for shape in payload_shapes
    ):
        raise _ModelLoadError(
            'tokenizer payload missing (tokenizer.json, vocab.json+merges.txt, or vocab.txt)'
        )

    present_weights = [name for name in _WEIGHT_FILES if os.path.isfile(os.path.join(model_dir, name))]
    if len(present_weights) != 1:
        raise _ModelLoadError(
            f'expected exactly one weight file (model.safetensors or pytorch_model.bin), found {present_weights}'
        )
    weight_name = present_weights[0]

    try:
        with open(os.path.join(model_dir, 'config.json'), encoding='utf-8') as f:
            config = json.load(f)
    except (OSError, ValueError, UnicodeDecodeError):
        raise _ModelLoadError('config.json is not valid JSON')

    if not isinstance(config, dict):
        raise _ModelLoadError('config.json is not a JSON object')

    id2label = config.get('id2label')
    if not isinstance(id2label, dict) or not id2label:
        # No literal num_labels in this config family: id2label IS the count.
        raise _ModelLoadError('config.json id2label missing or empty; cannot derive the label count')

    label_count = len(id2label)
    if not 0 <= positive_index < label_count:
        raise _ModelLoadError(
            f'OSPREY_HATE_POSITIVE_INDEX={positive_index} out of range for {label_count} labels'
        )

    if expected_sha256:
        actual = _sha256_file(os.path.join(model_dir, weight_name))
        if actual != expected_sha256:
            raise _ModelLoadError(f'{weight_name} sha256 mismatch (expected {expected_sha256}, got {actual})')

    return _HateModelIdentity(label_count=label_count, positive_index=positive_index)


class _LocalHateModel:
    """A loaded sequence classifier: tokenizer + model + the positive-class
    index. Constructed only by ``_build_model`` (torch present)."""

    __slots__ = ('_tokenizer', '_model', '_torch', 'positive_index')

    def __init__(self, tokenizer: Any, model: Any, torch_mod: Any, positive_index: int):
        self._tokenizer = tokenizer
        self._model = model
        self._torch = torch_mod
        self.positive_index = positive_index

    def score(self, text: str) -> Optional[float]:
        """P(hate) for one post, or None on a non-finite probability.

        Tokenize (truncate at 128 tokens), forward under no_grad, softmax
        over the logits, take the configured positive-class column.
        padding=False: batch of one.
        """
        batch = self._tokenizer(
            text,
            padding=False,
            truncation=True,
            max_length=_MAX_LENGTH_TOKENS,
            return_tensors='pt',
        )
        inputs = {'input_ids': batch['input_ids']}
        if 'attention_mask' in batch:
            inputs['attention_mask'] = batch['attention_mask']
        with self._torch.no_grad():
            output = self._model(**inputs)
        probs = self._torch.softmax(output.logits[0], dim=-1)
        value = float(probs[self.positive_index])
        if not math.isfinite(value):
            return None
        return value


def _build_model(
    model_dir: str,
    threads: int,
    positive_index: int,
    expected_sha256: Optional[str] = None,
) -> _LocalHateModel:
    """Build and load the sequence classifier. All torch/transformers
    imports live inside this body — the module itself must import without
    torch.

    Raises ``_ModelLoadError`` for validation failures and ``ImportError``
    when torch/transformers are unavailable; everything else propagates for
    the loader to classify.
    """
    identity = _read_model_identity(model_dir, expected_sha256, positive_index)

    import torch
    from transformers import AutoModelForSequenceClassification, AutoTokenizer

    tokenizer = AutoTokenizer.from_pretrained(model_dir)
    model, loading_info = AutoModelForSequenceClassification.from_pretrained(
        model_dir, output_loading_info=True
    )
    # transformers silently RE-INITIALIZES missing keys: a structurally valid
    # but incomplete checkpoint would load fine and fabricate random scores.
    # No trained tensor may be absent — reject. Unexpected keys (e.g.
    # roberta.embeddings.position_ids on safetensors ports of fairseq-era
    # checkpoints) are harmless: they are dropped, not fabricated.
    missing_keys = loading_info.get('missing_keys') or []
    if missing_keys:
        raise _ModelLoadError(
            f'checkpoint weights incomplete: {len(missing_keys)} keys missing (would be randomly initialized)'
        )
    model.eval()
    torch.set_num_threads(threads)

    num_labels = int(getattr(model.config, 'num_labels', identity.label_count))
    if not 0 <= positive_index < num_labels:
        raise _ModelLoadError(
            f'OSPREY_HATE_POSITIVE_INDEX={positive_index} out of range for {num_labels} model labels'
        )

    return _LocalHateModel(
        tokenizer=tokenizer,
        model=model,
        torch_mod=torch,
        positive_index=identity.positive_index,
    )


# ---------------------------------------------------------------------------
# Process-wide lazy loader (single-flight, fail-open, retry-suppressed)
# ---------------------------------------------------------------------------

_LOCK = threading.Lock()
_MODEL: Optional[_LocalHateModel] = None
_MODEL_LOAD_FAILED_AT: Optional[float] = None
_LAST_LOAD_OUTCOME: Optional[str] = None
_DEPENDENCY_WARNED = False


def _warn_dependency_once() -> None:
    """One-time static WARNING when torch/transformers are missing. The
    message never quotes the exception: its text could carry paths."""
    global _DEPENDENCY_WARNED
    if _DEPENDENCY_WARNED:
        return
    _DEPENDENCY_WARNED = True
    _safe_log(
        logging.WARNING,
        'SkywatchHateScore: torch/transformers unavailable in this image; '
        'local hate scoring is disabled until the dependency is installed',
    )


def _get_loaded_model(
    model_dir: str,
    threads: int,
    positive_index: int,
    expected_sha256: Optional[str],
) -> Tuple[Optional[_LocalHateModel], Optional[str]]:
    """Return ``(model, load_outcome)``; ``model is None`` iff
    ``load_outcome`` is not None.

    Single-flight lazy load: the first caller builds the model under the
    lock while concurrent tasks wait on it. A failed load is remembered
    and retried at most once per ``_LOCAL_MODEL_RETRY_SECONDS`` — within the
    window the cached failure is returned (same outcome label) without
    re-attempting the load. A successful load is cached for the process
    lifetime; changing checkpoints requires a worker restart.

    Called from the executor bridge thread (load events are process-scoped,
    not execution-scoped; the gauge updates stay thread-side).
    """
    global _MODEL, _MODEL_LOAD_FAILED_AT, _LAST_LOAD_OUTCOME

    if _MODEL is not None:
        return _MODEL, None

    with _LOCK:
        if _MODEL is not None:
            return _MODEL, None

        now = _now()
        if (
            _MODEL_LOAD_FAILED_AT is not None
            and _LAST_LOAD_OUTCOME is not None
            and (now - _MODEL_LOAD_FAILED_AT) < _LOCAL_MODEL_RETRY_SECONDS
        ):
            # Retry suppression window: fail open against the cached failure.
            return None, _LAST_LOAD_OUTCOME

        started = now
        try:
            model = _build_model(model_dir, threads, positive_index, expected_sha256)
        except ImportError:
            _warn_dependency_once()
            outcome = OUTCOME_DEPENDENCY_MISSING
        except _ModelLoadError as exc:
            # str(exc) is static by construction (file names, digests).
            _safe_log(
                logging.WARNING,
                'SkywatchHateScore: local hate model failed validation, failing open (reason=%s)',
                str(exc),
            )
            outcome = OUTCOME_MODEL_LOAD_FAILED
        except Exception as exc:
            # Exception type only — load errors could embed filesystem paths.
            _safe_log(
                logging.WARNING,
                'SkywatchHateScore: local hate model failed to load, failing open (exception=%s)',
                type(exc).__name__,
            )
            outcome = OUTCOME_MODEL_LOAD_FAILED
        else:
            _MODEL = model
            _MODEL_LOAD_FAILED_AT = None
            _LAST_LOAD_OUTCOME = None
            try:
                prom_metrics.hate_score_model_loaded.set(1)
            except Exception:
                _safe_log(logging.WARNING, 'SkywatchHateScore: metric reporting failed')
            _safe_log(
                logging.INFO,
                'SkywatchHateScore: local hate model loaded (positive_index=%d, load_seconds=%.2f)',
                getattr(model, 'positive_index', 0),
                _now() - started,
            )
            return _MODEL, None

        _MODEL_LOAD_FAILED_AT = _now()
        _LAST_LOAD_OUTCOME = outcome
        try:
            prom_metrics.hate_score_model_loaded.set(0)
        except Exception:
            _safe_log(logging.WARNING, 'SkywatchHateScore: metric reporting failed')
        return None, outcome


# ---------------------------------------------------------------------------
# Bounded admission (worker-owned slot lifecycle)
# ---------------------------------------------------------------------------

_ADMISSION_LOCK = threading.Lock()
_IN_FLIGHT = 0


def _acquire_slot() -> bool:
    """Nonblocking try-acquire against the in-flight counter."""
    global _IN_FLIGHT
    with _ADMISSION_LOCK:
        if _IN_FLIGHT >= _MAX_IN_FLIGHT:
            return False
        _IN_FLIGHT += 1
        return True


def _release_slot() -> None:
    global _IN_FLIGHT
    with _ADMISSION_LOCK:
        _IN_FLIGHT = max(0, _IN_FLIGHT - 1)


def _reset_admission() -> None:
    global _IN_FLIGHT
    with _ADMISSION_LOCK:
        _IN_FLIGHT = 0


# Dedicated single-worker executor: the bridge for CPU-bound torch inference.
# One worker = single-flight inference (the model is a process-wide singleton)
# and no CPU oversubscription on top of OSPREY_HATE_LOCAL_TORCH_THREADS; the
# event loop stays responsive while weights load / forward passes run.
_HATE_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix='hate-score')


def _worker_execute(udf: 'SkywatchHateScore', text: str) -> Tuple[str, Optional[float], Optional[float]]:
    """Thread-side worker wrapper: load (single-flight) + score.

    Returns a structured ``(outcome, score, duration)`` result and publishes
    NO evaluation metrics — ``async_execute`` owns outcome publication so a
    timed-out caller can drop this late result without double-counting.
    The admission slot is owned by THIS wrapper: released in the ``finally``
    when the callable actually finishes, whether it ran immediately or was
    queued first. Never raises: every failure becomes an outcome label.
    """
    try:
        model, load_outcome = _get_loaded_model(
            udf.model_dir, udf.torch_threads, udf.positive_index, udf.expected_sha256
        )
        if model is None:
            # The loader already classified the failure (fresh or within
            # the retry-suppression window); hand the outcome to the caller.
            return (load_outcome or OUTCOME_MODEL_LOAD_FAILED, None, None)

        started = _now()
        try:
            score = model.score(text)
        except Exception as exc:
            # Inference errors are process-local (CPU forward pass);
            # exception TYPE only — messages could carry post content.
            _safe_log(
                logging.WARNING,
                'SkywatchHateScore: inference failed, failing open (exception=%s)',
                type(exc).__name__,
            )
            return (OUTCOME_INFERENCE_ERROR, None, None)
        duration = _now() - started

        if score is None:
            # Non-finite probability from a nominally successful forward pass.
            _safe_log(logging.WARNING, 'SkywatchHateScore: non-finite model output, failing open')
            return (OUTCOME_INFERENCE_ERROR, None, None)

        return (OUTCOME_SCORE, score, duration)
    except Exception as exc:
        # Fail open on unexpected worker errors. Exception text may contain
        # post content; report the type only.
        _safe_log(
            logging.WARNING,
            'SkywatchHateScore: unexpected internal failure; failing open (exception=%s)',
            type(exc).__name__,
        )
        return (OUTCOME_INFERENCE_ERROR, None, None)
    finally:
        _release_slot()


# ---------------------------------------------------------------------------
# Arguments + UDF
# ---------------------------------------------------------------------------


class SkywatchHateScoreArguments(ArgumentsBase):
    text: str
    """The raw post text to score for hate speech"""

    when_all: List[bool]
    """The model is only called when all values in this list are True"""


class SkywatchHateScore(AsyncUDFBase[SkywatchHateScoreArguments, Optional[float]]):
    """Score post text for hate speech with the locally hosted DynaBench R4
    checkpoint (CPU, in-process).

    Returns P(hate) in 0.0-1.0, or ``None`` (fail-open) on any skip, load
    failure, overload, timeout, or inference error. Requires
    ``OSPREY_HATE_LOCAL_MODEL_DIR`` to be configured — unset, the UDF is a
    no-op, mirroring ``OSPREY_SPAM_LOCAL_CHECKPOINT_DIR`` unset behavior.
    """

    # The one-time ~500 MB model load runs inside the bridge thread under the
    # internal deadline's generous budget; 60 s covers the steady-state
    # forward pass comfortably and is purely a backstop above
    # OSPREY_HATE_LOCAL_SCORE_TIMEOUT (default 30 s) — steady state must
    # never reach it.
    timeout = _CLASS_TIMEOUT

    def __init__(self, validation_context: 'ValidationContext', arguments: SkywatchHateScoreArguments):
        super().__init__(validation_context, arguments)

        # Pre-initialise defaults so execute() doesn't crash if CONFIG.instance() throws
        self.model_dir: Optional[str] = None
        self.expected_sha256: Optional[str] = None
        self.torch_threads: int = _DEFAULT_TORCH_THREADS
        self.positive_index: int = 1
        self.score_timeout: float = _DEFAULT_SCORE_TIMEOUT

        try:
            config = CONFIG.instance()
        except Exception as exc:
            # Exception type only — a config/dependency exception's message
            # could carry paths or infrastructure details.
            _safe_log(
                logging.WARNING,
                'SkywatchHateScore: failed to read config, using defaults (exception=%s)',
                type(exc).__name__,
            )
            config = None

        if config is None:
            return

        # Each field parses INDEPENDENTLY: one malformed value falls back to
        # its own default and must not skip the others. The positive index is
        # label-semantics-critical — a malformed TORCH_THREADS value must
        # never silently drop a configured POSITIVE_INDEX (label inversion
        # hazard on a swapped checkpoint).
        try:
            self.model_dir = config.get_optional_str('OSPREY_HATE_LOCAL_MODEL_DIR')
        except Exception as exc:
            # Unreadable model dir ⇒ treated as unset: the UDF is a no-op.
            _safe_log(
                logging.WARNING,
                'SkywatchHateScore: failed to read OSPREY_HATE_LOCAL_MODEL_DIR, treating as unset (exception=%s)',
                type(exc).__name__,
            )
        try:
            self.expected_sha256 = config.get_optional_str('OSPREY_HATE_LOCAL_SHA256')
        except Exception as exc:
            _safe_log(
                logging.WARNING,
                'SkywatchHateScore: failed to read OSPREY_HATE_LOCAL_SHA256, digest check disabled (exception=%s)',
                type(exc).__name__,
            )
        try:
            self.torch_threads = _parse_torch_threads(
                config.get_int('OSPREY_HATE_LOCAL_TORCH_THREADS', _DEFAULT_TORCH_THREADS)
            )
        except Exception as exc:
            _safe_log(
                logging.WARNING,
                'SkywatchHateScore: failed to read OSPREY_HATE_LOCAL_TORCH_THREADS, using default (exception=%s)',
                type(exc).__name__,
            )
        try:
            self.positive_index = config.get_int('OSPREY_HATE_POSITIVE_INDEX', 1)
        except Exception as exc:
            _safe_log(
                logging.WARNING,
                'SkywatchHateScore: failed to read OSPREY_HATE_POSITIVE_INDEX, using default 1 (exception=%s)',
                type(exc).__name__,
            )
        try:
            self.score_timeout = _parse_score_timeout(
                config.get_float('OSPREY_HATE_LOCAL_SCORE_TIMEOUT', _DEFAULT_SCORE_TIMEOUT)
            )
        except Exception as exc:
            _safe_log(
                logging.WARNING,
                'SkywatchHateScore: failed to read OSPREY_HATE_LOCAL_SCORE_TIMEOUT, using default (exception=%s)',
                type(exc).__name__,
            )

    def _publish(self, outcome: str) -> None:
        """Exactly-once caller-side evaluation counter for non-score outcomes."""
        try:
            prom_metrics.hate_score_evaluations.labels(outcome=outcome).inc()
        except Exception:
            _safe_log(logging.WARNING, 'SkywatchHateScore: metric reporting failed')

    def _publish_score(self, score: float, duration: Optional[float]) -> None:
        """Record success observability, exactly once per published score."""
        try:
            prom_metrics.hate_score_evaluations.labels(outcome=OUTCOME_SCORE).inc()
            prom_metrics.hate_score.observe(score)
            if duration is not None and math.isfinite(duration) and duration >= 0:
                prom_metrics.hate_score_inference_duration_seconds.observe(duration)
        except Exception:
            _safe_log(logging.WARNING, 'SkywatchHateScore: metric reporting failed')

    async def async_execute(
        self, execution_context: ExecutionContext, arguments: SkywatchHateScoreArguments
    ) -> Optional[float]:
        # Cheap guards first: zero side effects, no admission, no executor
        # work, no model load.
        if not self.model_dir:
            self._publish(OUTCOME_SKIPPED_UNCONFIGURED)
            return None

        if not arguments.text:
            self._publish(OUTCOME_SKIPPED_EMPTY_TEXT)
            return None

        if not all(arguments.when_all):
            self._publish(OUTCOME_SKIPPED_WHEN_ALL_FALSE)
            return None

        # Bounded admission: one running + one queued. Further calls fail
        # open immediately — the runtime would otherwise convert long queue
        # waits into outer-timeout node errors (not fail-open Nones).
        if not _acquire_slot():
            self._publish(OUTCOME_SKIPPED_OVERLOADED)
            return None

        # CPU-bound inference must never run inline on the event loop; the
        # single-worker executor is the deliberate bridge (see module docs).
        # The slot is now owned by the worker wrapper until its callable
        # actually finishes (its finally releases it).
        loop = asyncio.get_running_loop()
        try:
            inner = loop.run_in_executor(_HATE_EXECUTOR, _worker_execute, self, arguments.text)
        except Exception as exc:
            # Submission failure (e.g. executor shutdown): the slot was
            # acquired but no wrapper exists to release it — release inline
            # and fail open. Exception type only.
            _release_slot()
            _safe_log(
                logging.WARNING,
                'SkywatchHateScore: executor submission failed, failing open (exception=%s)',
                type(exc).__name__,
            )
            self._publish(OUTCOME_INFERENCE_ERROR)
            return None

        # shield() makes the timeout safe: on expiry wait_for cancels only
        # the outer shield — the admitted thread work continues to
        # completion and its wrapper releases the slot. Repeated timed-out
        # calls therefore cannot pile up executor work beyond _MAX_IN_FLIGHT.
        try:
            outcome, score, duration = await asyncio.wait_for(
                asyncio.shield(inner), timeout=self.score_timeout
            )
        except asyncio.TimeoutError:
            # Late worker result is deliberately DISCARDED (not published):
            # outcome publication stays single-count per execution.
            self._publish(OUTCOME_INFERENCE_TIMEOUT)
            return None
        except asyncio.CancelledError:
            # External cancellation propagates to the caller. Cleanup NEVER
            # awaits worker completion (that would defeat the internal
            # deadline): the admitted work keeps running so its wrapper
            # releases the slot. A cancelled call publishes NO outcome —
            # the caller never observed a result and the thread's late
            # result is dropped.
            raise
        except Exception as exc:
            # The wrapper never raises by contract; a belt-and-braces
            # fail-open for infrastructure surprises. Type only.
            _safe_log(
                logging.WARNING,
                'SkywatchHateScore: bridge await failed, failing open (exception=%s)',
                type(exc).__name__,
            )
            self._publish(OUTCOME_INFERENCE_ERROR)
            return None

        if outcome == OUTCOME_SCORE and score is not None:
            self._publish_score(score, duration)
            return score

        self._publish(outcome if outcome else OUTCOME_INFERENCE_ERROR)
        return None
