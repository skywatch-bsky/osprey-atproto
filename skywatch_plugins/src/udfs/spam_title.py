"""In-process CPU spam scorer for ``site.standard.document`` titles.

``SkywatchSpamTitleScore`` replaces the remote Shieldstral call for the
standard_site title rule with a locally hosted distilled student classifier
(lab checkpoint ``spamlab-cope-softkd-v0.4-small``): mmBERT-small encoder,
masked mean pooling, single-logit linear head, calibrated with
``score = sigmoid(logit / temperature)``.

Score semantics
---------------
Input contract: the **raw record title string only** — the checkpoint was
distilled on titles alone (tokenizer truncates at 64 tokens). Never feed
post text, body content, or concatenated context: that is outside the
training distribution. The spam policy is baked into the checkpoint; there
is deliberately no ``instruct``/``query`` argument.

Everything fails open: unconfigured env, missing/corrupt checkpoint files,
calibration/manifest temperature disagreement, a configured sha256 mismatch,
absent torch/transformers, or any inference error returns ``None`` — never a
raised exception and never a fabricated 0.0/0.5/1.0. There is no circuit
breaker: there is no remote dependency to protect, and CPU inference failure
modes are process-local.

Loading
-------
The model loads lazily on the first ``execute()`` that needs it, once per
process, under a single lock (single-flight). A failed load is retried at
most once per 60 s; within that window executions fail open against the
cached failure. A successful load is cached for the process lifetime —
changing checkpoints requires a worker restart.

Dependency invariant
--------------------
``register_plugins.py`` imports every UDF module at registration time and the
worker/UI images share the same plugin code, so this module must import
cleanly with torch absent. All torch/transformers imports live inside the
model factory body — never at module top level.

Threading note
--------------
The forward pass runs inside the dedicated single-worker executor bridge, so
the event loop stays responsive during the ~10-25 ms CPU pass (unlike an
inline run, which would stall sibling evaluations). The FIRST evaluation
additionally pays a one-time multi-second load (torch import + checkpoint
digest + weights load) inside the bridge — every worker process stalls once,
at its first standard_site event, without blocking the loop's other tasks.
At the rule's ~12 docs/min the steady state is a ~1-2% duty cycle — harmless.
Revisit the ``OSPREY_SPAM_LOCAL_TORCH_THREADS`` default only if standard_site
volume grows ~100x.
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
_MAX_LENGTH_TOKENS = 64

_REQUIRED_CHECKPOINT_FILES = ('best.pt', 'calibration.json', 'manifest.json')
_REQUIRED_ENCODER_FILES = ('config.json', 'tokenizer_config.json', 'special_tokens_map.json', 'tokenizer.json')
_ENCODER_WEIGHT_FILES = ('pytorch_model.bin', 'model.safetensors')

# Outcome label values for spam_title_evaluations (load outcomes are reported
# by execute() when the loader hands back a failure — fresh or suppressed).
OUTCOME_SCORE = 'score'
OUTCOME_SKIPPED_UNCONFIGURED = 'skipped_unconfigured'
OUTCOME_SKIPPED_EMPTY_DOCUMENT = 'skipped_empty_document'
OUTCOME_SKIPPED_WHEN_ALL_FALSE = 'skipped_when_all_false'
OUTCOME_MODEL_LOAD_FAILED = 'model_load_failed'
OUTCOME_DEPENDENCY_MISSING = 'dependency_missing'
OUTCOME_INFERENCE_ERROR = 'inference_error'


def _is_finite_number(value: Any) -> bool:
    """Overflow-safe finiteness check.

    ``math.isfinite`` raises OverflowError on huge ints (e.g. a JSON integer
    ``10**1000`` in calibration.json), which must fail open rather than
    escape the loader.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _temperature_sigmoid(logit: float, temperature: float) -> Optional[float]:
    """Calibrated spam probability ``sigmoid(logit / temperature)``.

    Returns ``None`` when either input is non-finite (NaN/±Inf/huge ints) or
    the temperature is not strictly positive. Mathematically the result is in
    [0, 1]; the two-branch form avoids overflow for any finite inputs (same
    shape as ``_compute_binary_score`` in shield.py — never ``math.exp`` of a
    large negative directly).
    """
    if not _is_finite_number(logit) or not _is_finite_number(temperature):
        return None
    if temperature <= 0:
        return None
    scaled = float(logit) / float(temperature)
    if scaled >= 0:
        return 1.0 / (1.0 + math.exp(-scaled))
    e = math.exp(scaled)
    return e / (1.0 + e)


def _parse_torch_threads(value: Any, default: int = _DEFAULT_TORCH_THREADS) -> int:
    """Validate ``OSPREY_SPAM_LOCAL_TORCH_THREADS``; invalid → default, too
    large → clamped to the host core count."""
    cpu_count = os.cpu_count() or default
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        _safe_log(
            logging.WARNING,
            'SkywatchSpamTitleScore: invalid OSPREY_SPAM_LOCAL_TORCH_THREADS=%r; using default %d',
            value,
            default,
        )
        return default
    return max(1, min(value, cpu_count))


def _sha256_file(path: str) -> str:
    """Streamed sha256 hex digest (the checkpoint is ~536 MB; ~1-2 s once)."""
    digest = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


class _ModelLoadError(Exception):
    """Deterministic checkpoint/validation failure. ``str()`` carries only
    static facts (file names, digests) — never document content."""


class _CheckpointIdentity:
    """Validated identity card of a checkpoint: calibrated temperature and
    the lab model id from manifest.json."""

    __slots__ = ('temperature', 'model_id')

    def __init__(self, temperature: float, model_id: Optional[str]):
        self.temperature = temperature
        self.model_id = model_id


def _read_checkpoint_identity(checkpoint_dir: str, expected_sha256: Optional[str] = None) -> _CheckpointIdentity:
    """Validate the checkpoint's identity card before any heavy work.

    Pure filesystem + JSON validation: required files present, temperature
    finite/positive and identical in calibration.json and manifest.json (the
    lab's identity check — these two files are the checkpoint's identity
    card), and — when configured — the sha256 anchor of best.pt. Raises
    ``_ModelLoadError`` on any failure.
    """
    for name in _REQUIRED_CHECKPOINT_FILES:
        if not os.path.isfile(os.path.join(checkpoint_dir, name)):
            raise _ModelLoadError(f'checkpoint file missing: {name}')

    try:
        with open(os.path.join(checkpoint_dir, 'calibration.json'), encoding='utf-8') as f:
            calibration = json.load(f)
    except json.JSONDecodeError, UnicodeDecodeError:
        raise _ModelLoadError('calibration.json is not valid JSON')

    if not isinstance(calibration, dict):
        raise _ModelLoadError('calibration.json is not a JSON object')

    temperature = calibration.get('temperature')
    if not _is_finite_number(temperature) or temperature <= 0:
        raise _ModelLoadError('calibration.json temperature is missing, non-finite, or <= 0')

    try:
        with open(os.path.join(checkpoint_dir, 'manifest.json'), encoding='utf-8') as f:
            manifest = json.load(f)
    except json.JSONDecodeError, UnicodeDecodeError:
        raise _ModelLoadError('manifest.json is not valid JSON')

    if not isinstance(manifest, dict):
        raise _ModelLoadError('manifest.json is not a JSON object')

    manifest_calibration = manifest.get('calibration')
    manifest_temperature = manifest_calibration.get('temperature') if isinstance(manifest_calibration, dict) else None
    if not _is_finite_number(manifest_temperature):
        raise _ModelLoadError('manifest.json calibration.temperature is missing or non-finite')
    if float(manifest_temperature) != float(temperature):
        raise _ModelLoadError('temperature mismatch between calibration.json and manifest.json')

    if expected_sha256:
        actual = _sha256_file(os.path.join(checkpoint_dir, 'best.pt'))
        if actual != expected_sha256:
            raise _ModelLoadError(f'best.pt sha256 mismatch (expected {expected_sha256}, got {actual})')

    model_id = manifest.get('model_id')
    return _CheckpointIdentity(temperature=float(temperature), model_id=model_id if isinstance(model_id, str) else None)


class _LocalSpamModel:
    """A loaded student classifier: tokenizer + nn.Module + calibrated
    temperature. Constructed only by ``_build_model`` (torch present)."""

    __slots__ = ('_tokenizer', '_model', '_torch', 'temperature', 'model_id')

    def __init__(self, tokenizer: Any, model: Any, torch_mod: Any, temperature: float, model_id: Optional[str]):
        self._tokenizer = tokenizer
        self._model = model
        self._torch = torch_mod
        self.temperature = temperature
        self.model_id = model_id

    def score(self, title: str) -> Optional[float]:
        """Spam probability for one raw title, or None on a non-finite logit.

        Mirrors the lab's reference inference: tokenize (truncate at 64
        tokens), forward under no_grad, masked mean pooling inside the
        module's forward, temperature sigmoid. padding=False: batch of one.
        """
        batch = self._tokenizer(
            title,
            padding=False,
            truncation=True,
            max_length=_MAX_LENGTH_TOKENS,
            return_tensors='pt',
        )
        with self._torch.no_grad():
            output = self._model(input_ids=batch['input_ids'], attention_mask=batch['attention_mask'])
        values = output.detach().to('cpu').float().tolist()
        if not values:
            return None
        return _temperature_sigmoid(float(values[0]), self.temperature)


def _build_model(
    checkpoint_dir: str,
    encoder_dir: str,
    threads: int,
    expected_sha256: Optional[str] = None,
) -> _LocalSpamModel:
    """Build and load the student classifier. All torch/transformers imports
    live inside this body — the module itself must import without torch.

    Raises ``_ModelLoadError`` for validation failures and ``ImportError``
    when torch/transformers are unavailable; everything else propagates for
    the loader to classify. Construction mirrors the lab integration guide /
    ``train_student.build_model`` exactly.
    """
    identity = _read_checkpoint_identity(checkpoint_dir, expected_sha256)

    for name in _REQUIRED_ENCODER_FILES:
        if not os.path.isfile(os.path.join(encoder_dir, name)):
            raise _ModelLoadError(f'encoder file missing: {name}')
    if not any(os.path.isfile(os.path.join(encoder_dir, name)) for name in _ENCODER_WEIGHT_FILES):
        raise _ModelLoadError('encoder weights missing (pytorch_model.bin or model.safetensors)')

    import torch
    from transformers import AutoModel, AutoTokenizer

    class StudentClassifier(torch.nn.Module):
        def __init__(self, encoder: Any, hidden: int) -> None:
            super().__init__()
            self.encoder = encoder
            self.head = torch.nn.Linear(hidden, 1)

        def forward(self, input_ids: Any, attention_mask: Any) -> Any:
            hidden_states = self.encoder(input_ids=input_ids, attention_mask=attention_mask).last_hidden_state
            mask = attention_mask.unsqueeze(-1).to(hidden_states.dtype)
            pooled = (hidden_states * mask).sum(dim=1) / mask.sum(dim=1).clamp(min=1e-6)
            return self.head(pooled).squeeze(-1)

    tokenizer = AutoTokenizer.from_pretrained(encoder_dir)
    encoder = AutoModel.from_pretrained(encoder_dir)
    model = StudentClassifier(encoder, int(encoder.config.hidden_size))
    model.load_state_dict(torch.load(os.path.join(checkpoint_dir, 'best.pt'), weights_only=True, map_location='cpu'))
    model.eval()
    torch.set_num_threads(threads)

    return _LocalSpamModel(
        tokenizer=tokenizer,
        model=model,
        torch_mod=torch,
        temperature=identity.temperature,
        model_id=identity.model_id,
    )


# ---------------------------------------------------------------------------
# Process-wide lazy loader (single-flight, fail-open, retry-suppressed)
# ---------------------------------------------------------------------------

_LOCK = threading.Lock()
_MODEL: Optional[_LocalSpamModel] = None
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
        'SkywatchSpamTitleScore: torch/transformers unavailable in this image; '
        'local title scoring is disabled until the dependency is installed',
    )


def _get_loaded_model(
    checkpoint_dir: str,
    encoder_dir: str,
    threads: int,
    expected_sha256: Optional[str],
) -> Tuple[Optional[_LocalSpamModel], Optional[str]]:
    """Return ``(model, load_outcome)``; ``model is None`` iff
    ``load_outcome`` is not None.

    Single-flight lazy load: the first caller builds the model under the
    lock while concurrent tasks wait on it. A failed load is remembered
    and retried at most once per ``_LOCAL_MODEL_RETRY_SECONDS`` — within the
    window the cached failure is returned (same outcome label) without
    re-attempting the load. A successful load is cached for the process
    lifetime; changing checkpoints requires a worker restart.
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
            model = _build_model(checkpoint_dir, encoder_dir, threads, expected_sha256)
        except ImportError:
            _warn_dependency_once()
            outcome = OUTCOME_DEPENDENCY_MISSING
        except _ModelLoadError as exc:
            # str(exc) is static by construction (file names, digests).
            _safe_log(
                logging.WARNING,
                'SkywatchSpamTitleScore: local spam model failed validation, failing open (reason=%s)',
                str(exc),
            )
            outcome = OUTCOME_MODEL_LOAD_FAILED
        except Exception as exc:
            # Exception type only — load errors could embed filesystem paths.
            _safe_log(
                logging.WARNING,
                'SkywatchSpamTitleScore: local spam model failed to load, failing open (exception=%s)',
                type(exc).__name__,
            )
            outcome = OUTCOME_MODEL_LOAD_FAILED
        else:
            _MODEL = model
            _MODEL_LOAD_FAILED_AT = None
            _LAST_LOAD_OUTCOME = None
            try:
                prom_metrics.spam_title_model_loaded.set(1)
            except Exception:
                _safe_log(logging.WARNING, 'SkywatchSpamTitleScore: metric reporting failed')
            # getattr defaults: observability must never fail a load that
            # has already been successfully cached.
            _safe_log(
                logging.INFO,
                'SkywatchSpamTitleScore: local spam model loaded (model_id=%s, temperature=%r, load_seconds=%.2f)',
                getattr(model, 'model_id', None),
                getattr(model, 'temperature', None),
                _now() - started,
            )
            return _MODEL, None

        _MODEL_LOAD_FAILED_AT = _now()
        _LAST_LOAD_OUTCOME = outcome
        try:
            prom_metrics.spam_title_model_loaded.set(0)
        except Exception:
            _safe_log(logging.WARNING, 'SkywatchSpamTitleScore: metric reporting failed')
        return None, outcome


# ---------------------------------------------------------------------------
# Arguments + UDF
# ---------------------------------------------------------------------------


class SkywatchSpamTitleScoreArguments(ArgumentsBase):
    document: str
    """The raw record title to score for spam (title-only model)"""

    when_all: List[bool]
    """The model is only called when all values in this list are True"""


# Dedicated single-worker executor: the bridge for CPU-bound torch inference.
# One worker = single-flight inference (the model is a process-wide singleton)
# and no CPU oversubscription on top of OSPREY_SPAM_LOCAL_TORCH_THREADS; the
# event loop stays responsive while weights load / forward passes run.
_SPAM_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix='spam-title')


class SkywatchSpamTitleScore(AsyncUDFBase[SkywatchSpamTitleScoreArguments, Optional[float]]):
    """Score a standard_site document title for spam with the locally hosted
    distilled student classifier (CPU, in-process).

    Returns the calibrated spam probability (0.0-1.0), or ``None`` (fail-open)
    on any skip, load failure, or inference error. Requires
    ``OSPREY_SPAM_LOCAL_CHECKPOINT_DIR`` (and ``OSPREY_SPAM_LOCAL_ENCODER_DIR``)
    to be configured — unset, the UDF is a no-op, mirroring
    ``OSPREY_SHIELD_ENDPOINT`` unset behavior for ``ShieldEvaluate``.
    """

    # One-time ~536 MB model load runs inside the bridge thread under its own
    # generous budget; 60 s covers the steady-state forward pass comfortably.
    timeout = 60.0

    def __init__(self, validation_context: 'ValidationContext', arguments: SkywatchSpamTitleScoreArguments):
        super().__init__(validation_context, arguments)

        # Pre-initialize defaults so execute() doesn't crash if CONFIG.instance() throws
        self.checkpoint_dir: Optional[str] = None
        self.encoder_dir: Optional[str] = None
        self.expected_sha256: Optional[str] = None
        self.torch_threads: int = _DEFAULT_TORCH_THREADS

        try:
            config = CONFIG.instance()
            self.checkpoint_dir = config.get_optional_str('OSPREY_SPAM_LOCAL_CHECKPOINT_DIR')
            self.encoder_dir = config.get_optional_str('OSPREY_SPAM_LOCAL_ENCODER_DIR')
            self.expected_sha256 = config.get_optional_str('OSPREY_SPAM_LOCAL_SHA256')
            self.torch_threads = _parse_torch_threads(
                config.get_int('OSPREY_SPAM_LOCAL_TORCH_THREADS', _DEFAULT_TORCH_THREADS)
            )
        except Exception as exc:
            # Exception type only — a config/dependency exception's message
            # could carry paths or infrastructure details.
            _safe_log(
                logging.WARNING,
                'SkywatchSpamTitleScore: failed to read config, using defaults (exception=%s)',
                type(exc).__name__,
            )

    @staticmethod
    def _safe_evaluations_inc(outcome: str) -> None:
        try:
            prom_metrics.spam_title_evaluations.labels(outcome=outcome).inc()
        except Exception:
            _safe_log(logging.WARNING, 'SkywatchSpamTitleScore: metric reporting failed')

    def _observe_score(self, score: float, duration: Optional[float]) -> None:
        """Record success observability. Guarded so a metrics failure can
        never discard a valid score. The evaluation counter is incremented
        immediately before the histograms, exactly once per execution."""
        try:
            prom_metrics.spam_title_evaluations.labels(outcome=OUTCOME_SCORE).inc()
            prom_metrics.spam_title_score.observe(score)
            if duration is not None and math.isfinite(duration) and duration >= 0:
                prom_metrics.spam_title_inference_duration_seconds.observe(duration)
        except Exception:
            _safe_log(logging.WARNING, 'SkywatchSpamTitleScore: metric reporting failed')

    async def async_execute(
        self, execution_context: ExecutionContext, arguments: SkywatchSpamTitleScoreArguments
    ) -> Optional[float]:
        # CPU-bound inference must never run inline on the event loop; the
        # single-worker executor is the deliberate bridge (see module docs).
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(_SPAM_EXECUTOR, self._execute_sync, execution_context, arguments)

    def _execute_sync(
        self, execution_context: ExecutionContext, arguments: SkywatchSpamTitleScoreArguments
    ) -> Optional[float]:
        try:
            # Guards — fail-open, zero side effects, no model load.
            if not self.checkpoint_dir or not self.encoder_dir:
                self._safe_evaluations_inc(OUTCOME_SKIPPED_UNCONFIGURED)
                return None

            if not arguments.document:
                self._safe_evaluations_inc(OUTCOME_SKIPPED_EMPTY_DOCUMENT)
                return None

            if not all(arguments.when_all):
                self._safe_evaluations_inc(OUTCOME_SKIPPED_WHEN_ALL_FALSE)
                return None

            model, load_outcome = _get_loaded_model(
                self.checkpoint_dir,
                self.encoder_dir,
                self.torch_threads,
                self.expected_sha256,
            )
            if model is None:
                # The loader already classified the failure (fresh or within
                # the retry-suppression window); report it and fail open.
                self._safe_evaluations_inc(load_outcome or OUTCOME_MODEL_LOAD_FAILED)
                return None

            started = _now()
            try:
                score = model.score(arguments.document)
            except Exception as exc:
                # Inference errors are process-local (CPU forward pass);
                # exception TYPE only — messages could carry title content.
                _safe_log(
                    logging.WARNING,
                    'SkywatchSpamTitleScore: inference failed, failing open (exception=%s)',
                    type(exc).__name__,
                )
                self._safe_evaluations_inc(OUTCOME_INFERENCE_ERROR)
                return None
            duration = _now() - started

            if score is None:
                # Non-finite logit from a nominally successful forward pass.
                _safe_log(
                    logging.WARNING,
                    'SkywatchSpamTitleScore: non-finite model output, failing open',
                )
                self._safe_evaluations_inc(OUTCOME_INFERENCE_ERROR)
                return None

            self._observe_score(score, duration)
            return score
        except Exception as exc:
            # Fail open on unexpected errors. Exception text may contain document content.
            _safe_log(
                logging.WARNING,
                'SkywatchSpamTitleScore: unexpected internal failure; failing open (exception=%s)',
                type(exc).__name__,
            )
            try:
                self._safe_evaluations_inc(OUTCOME_INFERENCE_ERROR)
            except Exception:
                pass
            return None
