# pattern: Imperative Shell
"""Local torch backends for the generic classifier framework.

Two families, one module:

- ``sequence_classification`` — a HuggingFace ``*ForSequenceClassification``
  checkpoint: kinds derive from the checkpoint ``id2label`` at
  load time, ``primary_label`` selects the default score column, and any
  configured label can be requested as a ``score_kind``. The truncation
  length is spec-configurable (``truncation_max_length``).
- ``pooled_student`` — the distilled student classifier:
  mmBERT-style HF encoder + masked mean pooling + single-logit linear head,
  calibrated with ``sigmoid(logit / temperature)``. One implicit kind
  (``score``).

Contracts
---------

**Fail-open**: every skip, unstaged directory, load failure, overload,
internal-deadline expiry, or inference error resolves to a structured
non-``score`` outcome — never a raised exception and never a fabricated
0.0/0.5/1.0. **Caller cancellation is the one exception**: the
``CancelledError`` propagates out of :meth:`LocalBackend.evaluate` (the
caller cancelled and never observes a result), and the already-admitted
thread work runs to completion so its ``finally`` releases the admission
slot. Outcome/metric publication is caller-owned: this module returns
:class:`LocalScoreResult` values and publishes NO metrics — the
``ClassifierScore`` UDF owns ``osprey_classifier_*`` publication exactly
once per outcome, so a late-completing timed-out thread's result can be
dropped without double-counting.

**Presence guard (the zero-I/O default-config contract)**: a configured-but-
unstaged directory makes the backend inert BEFORE admission, loader
engagement, or any torch import. The guard performs only cheap ``stat``
calls (``os.path.isfile``) — no JSON parsing, no digest hashing, no loader
calls — so a clean deployment with no staged ``models/<classifier-id>/``
does no meaningful work per invocation, and staging the artifacts alone
activates the classifier (no config edit).

**Lazy single-flight load with retry suppression**: the checkpoint loads
once per backend instance on the first admitted execution that needs it,
under a per-instance lock. A failed load is retried at most once per 60 s;
within the window executions fail open against the cached failure. A
successful load is cached for the process lifetime — swapping checkpoints
requires a worker restart. All torch/transformers imports live inside the
model factory bodies — never at module top level (the startup import audit
requires this module to import cleanly with torch absent).

**Thread bridge + bounded admission**: CPU inference runs on a per-backend
single-worker ``ThreadPoolExecutor`` (``thread_name_prefix='classifier-<id>'``)
so the event loop stays responsive. At most ``max_in_flight`` calls (default
2: one running + one queued) are admitted per backend; further calls return
``skipped_overloaded`` immediately instead of queueing unboundedly (the
runtime converts long queue waits into outer-timeout node errors, not
fail-open ``None``). The slot is owned by the submitted worker wrapper — its
thread-side ``finally`` releases it when the callable actually finishes, so
a timed-out or cancelled caller can never free a slot early. The await uses
``asyncio.wait_for(asyncio.shield(inner), timeout=score_timeout)``: on expiry
only the outer shield is cancelled while the admitted work continues to
completion.

**Two-tier validation**: identity/structural failures (checkpoint file
shape, ``id2label`` semantics, temperature card) fail the load. Tuning
values — ``torch_threads``, ``score_timeout``, ``max_in_flight``,
``truncation_max_length`` — arrive raw from the spec and are validated
independently at construction: absent values take their defaults silently.
Present-but-invalid values each degrade to their default with a warning, so
one malformed value never skips the others.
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
from dataclasses import dataclass
from typing import Any, Callable, Optional, Tuple

from udfs.classifiers.config import PooledStudentSpec, SequenceClassificationSpec

logger = logging.getLogger(__name__)


def _safe_log(level: int, msg: str, *args, **kwargs) -> None:
    """Logging call that can never raise — not even from a broken handler.

    Used for every log reachable from backend execution: the fail-open
    contract forbids observability (logging included) from altering an
    execution's outcome. Never recursively logs its own failure.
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
_DEFAULT_SCORE_TIMEOUT = 30.0
# Internal deadlines must stay strictly below the ClassifierScore class
# budget (60 s — asserted by the timeout-budget suite); the
# class budget is a backstop that steady state must never reach.
_MAX_SCORE_TIMEOUT = 60.0
_DEFAULT_MAX_IN_FLIGHT = 2
_DEFAULT_TRUNCATION_MAX_LENGTH = 128
# The spam student checkpoint was distilled on titles tokenized at 64; this
# is a checkpoint-distribution contract, not a tuning knob.
_STUDENT_MAX_LENGTH_TOKENS = 64

# The pooled_student family's single implicit kind (one logit → one score).
POOLED_STUDENT_KIND = 'score'

# Outcome label values returned in LocalScoreResult.outcome. Metric
# publication is caller-owned (the ClassifierScore UDF); this module only
# classifies.
OUTCOME_SCORE = 'score'
OUTCOME_SKIPPED_UNCONFIGURED = 'skipped_unconfigured'
OUTCOME_SKIPPED_OVERLOADED = 'skipped_overloaded'
OUTCOME_SKIPPED_INVALID_KIND = 'skipped_invalid_kind'
OUTCOME_INFERENCE_TIMEOUT = 'inference_timeout'
OUTCOME_MODEL_LOAD_FAILED = 'model_load_failed'
OUTCOME_DEPENDENCY_MISSING = 'dependency_missing'
OUTCOME_INFERENCE_ERROR = 'inference_error'

# Checkpoint file shapes.
_REQUIRED_MODEL_FILES = ('config.json', 'tokenizer_config.json')
_TOKENIZER_PAYLOAD_FAST = ('tokenizer.json',)
_TOKENIZER_PAYLOAD_LEGACY = ('vocab.json', 'merges.txt')
_TOKENIZER_PAYLOAD_WORDPIECE = ('vocab.txt',)
_WEIGHT_FILES = ('model.safetensors', 'pytorch_model.bin')

_REQUIRED_CHECKPOINT_FILES = ('best.pt', 'calibration.json', 'manifest.json')
_REQUIRED_ENCODER_FILES = ('config.json', 'tokenizer_config.json', 'special_tokens_map.json', 'tokenizer.json')
_ENCODER_WEIGHT_FILES = ('pytorch_model.bin', 'model.safetensors')


# ---------------------------------------------------------------------------
# Runtime tuning-value degradation (field-level, independent)
# ---------------------------------------------------------------------------


def _parse_torch_threads(value: Any, classifier_id: str, default: int = _DEFAULT_TORCH_THREADS) -> int:
    """Validate the raw ``torch_threads`` tuning value; absent (None) →
    default silently, invalid → default with a warning, too large → clamped
    to the host core count."""
    cpu_count = os.cpu_count() or default
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        _safe_log(
            logging.WARNING,
            'classifier %r: invalid torch_threads=%r; using default %d',
            classifier_id,
            value,
            default,
        )
        return default
    return max(1, min(value, cpu_count))


def _parse_score_timeout(value: Any, classifier_id: str, default: float = _DEFAULT_SCORE_TIMEOUT) -> float:
    """Validate the raw ``score_timeout`` tuning value.

    Must be a finite number with ``0 < value < _MAX_SCORE_TIMEOUT`` — anything
    else (NaN, ±inf, ≤ 0, ≥ the ClassifierScore class backstop, or an int too
    large for float()) falls back to the default with a warning, keeping the
    internal deadline safely inside the runtime's class-level budget. Absent
    (None) → default silently.
    """
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        _safe_log(
            logging.WARNING,
            'classifier %r: invalid score_timeout=%r; using default %r',
            classifier_id,
            value,
            default,
        )
        return default
    try:
        numeric = float(value)
    except OverflowError:
        numeric = math.inf
    if not math.isfinite(numeric) or numeric <= 0 or numeric >= _MAX_SCORE_TIMEOUT:
        _safe_log(
            logging.WARNING,
            'classifier %r: invalid score_timeout=%r; using default %r',
            classifier_id,
            value,
            default,
        )
        return default
    return float(value)


def _parse_max_in_flight(value: Any, classifier_id: str, default: int = _DEFAULT_MAX_IN_FLIGHT) -> int:
    """Validate the raw ``max_in_flight`` tuning value; absent (None) →
    default silently, invalid → default with a warning."""
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        _safe_log(
            logging.WARNING,
            'classifier %r: invalid max_in_flight=%r; using default %d',
            classifier_id,
            value,
            default,
        )
        return default
    return value


def _parse_truncation_max_length(value: Any, classifier_id: str, default: int = _DEFAULT_TRUNCATION_MAX_LENGTH) -> int:
    """Validate the raw ``truncation_max_length`` tuning value; absent
    (None) → default 128 silently, invalid → default with a warning (posts
    are short; longer caps only add CPU latency)."""
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        _safe_log(
            logging.WARNING,
            'classifier %r: invalid truncation_max_length=%r; using default %d',
            classifier_id,
            value,
            default,
        )
        return default
    return value


def _sha256_file(path: str) -> str:
    """Streamed sha256 hex digest (real checkpoints are ~500 MB; ~1-2 s once)."""
    digest = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


class _ModelLoadError(Exception):
    """Deterministic checkpoint/validation failure. ``str()`` carries only
    static facts (file names, digests) — never document content."""


@dataclass(frozen=True)
class LocalScoreResult:
    """Structured result handed to the caller (the ClassifierScore UDF).

    ``outcome`` carries the fail-open classification (``score`` on success);
    ``score`` is set only for ``OUTCOME_SCORE``; ``duration`` is the
    forward-pass wall time, set only alongside a score. The UDF publishes
    metrics from this — exactly once — so a discarded late result from a
    timed-out call cannot double-count.
    """

    outcome: str
    score: Optional[float] = None
    duration: Optional[float] = None


# ---------------------------------------------------------------------------
# Artifact-presence guards (stat-only; run before admission/loader/torch)
# ---------------------------------------------------------------------------


def _sequence_artifacts_present(model_dir: str) -> bool:
    """Cheap stat-only check of the sequence-classification file shape:
    required config files, a tokenizer payload in one of the three supported
    shapes, and exactly one weight file. No JSON parse, no hashing."""
    for name in _REQUIRED_MODEL_FILES:
        if not os.path.isfile(os.path.join(model_dir, name)):
            return False
    payload_shapes = (_TOKENIZER_PAYLOAD_FAST, _TOKENIZER_PAYLOAD_LEGACY, _TOKENIZER_PAYLOAD_WORDPIECE)
    if not any(all(os.path.isfile(os.path.join(model_dir, name)) for name in shape) for shape in payload_shapes):
        return False
    present_weights = [name for name in _WEIGHT_FILES if os.path.isfile(os.path.join(model_dir, name))]
    return len(present_weights) == 1


def _student_artifacts_present(checkpoint_dir: str, encoder_dir: str) -> bool:
    """Cheap stat-only check of the pooled-student file shape: the three
    checkpoint files (student side) and the four encoder files plus one
    encoder weight (encoder side). No JSON parse, no hashing."""
    for name in _REQUIRED_CHECKPOINT_FILES:
        if not os.path.isfile(os.path.join(checkpoint_dir, name)):
            return False
    for name in _REQUIRED_ENCODER_FILES:
        if not os.path.isfile(os.path.join(encoder_dir, name)):
            return False
    return any(os.path.isfile(os.path.join(encoder_dir, name)) for name in _ENCODER_WEIGHT_FILES)


# ---------------------------------------------------------------------------
# Identity readers (pure filesystem + JSON validation; the digest check and
# the label/temperature semantics live here, not in the guard)
# ---------------------------------------------------------------------------


class _SequenceIdentity:
    """Validated identity card of a sequence-classification checkpoint: the
    ordered label names from ``id2label`` (authoritative — this config
    family carries no literal ``num_labels``) and the index of the
    configured primary label."""

    __slots__ = ('label_names', 'label_indices', 'primary_index')

    def __init__(self, label_names: Tuple[str, ...], primary_index: int):
        self.label_names = label_names
        self.label_indices = {name: i for i, name in enumerate(label_names)}
        self.primary_index = primary_index


def _read_sequence_identity(
    model_dir: str, expected_sha256: Optional[str] = None, primary_label: str = ''
) -> _SequenceIdentity:
    """Validate the staged sequence-classification checkpoint before any
    heavy work.

    Required files present, exactly one weight file, a tokenizer payload in
    one of the three supported shapes, ``config.json`` parseable with a
    non-empty integer-keyed contiguous ``id2label`` of unique string labels,
    the primary label among them, and — when configured — the sha256 anchor
    of the staged weights. Raises ``_ModelLoadError`` on any failure.
    """
    for name in _REQUIRED_MODEL_FILES:
        if not os.path.isfile(os.path.join(model_dir, name)):
            raise _ModelLoadError(f'model file missing: {name}')

    payload_shapes = (_TOKENIZER_PAYLOAD_FAST, _TOKENIZER_PAYLOAD_LEGACY, _TOKENIZER_PAYLOAD_WORDPIECE)
    if not any(all(os.path.isfile(os.path.join(model_dir, name)) for name in shape) for shape in payload_shapes):
        raise _ModelLoadError('tokenizer payload missing (tokenizer.json, vocab.json+merges.txt, or vocab.txt)')

    present_weights = [name for name in _WEIGHT_FILES if os.path.isfile(os.path.join(model_dir, name))]
    if len(present_weights) != 1:
        raise _ModelLoadError(
            f'expected exactly one weight file (model.safetensors or pytorch_model.bin), found {present_weights}'
        )
    weight_name = present_weights[0]

    try:
        with open(os.path.join(model_dir, 'config.json'), encoding='utf-8') as f:
            config = json.load(f)
    except OSError, ValueError, UnicodeDecodeError:
        raise _ModelLoadError('config.json is not valid JSON')

    if not isinstance(config, dict):
        raise _ModelLoadError('config.json is not a JSON object')

    id2label = config.get('id2label')
    if not isinstance(id2label, dict) or not id2label:
        # No literal num_labels in this config family: id2label IS the count.
        raise _ModelLoadError('config.json id2label missing or empty; cannot derive the label kinds')

    # Kinds ARE the label names: keys must be integer indices covering
    # 0..n-1 exactly once, values unique non-empty strings — otherwise a
    # score_kind could resolve ambiguously or not at all.
    indexed: dict[int, str] = {}
    for key, name in id2label.items():
        try:
            index = int(key)
        except TypeError, ValueError:
            raise _ModelLoadError(f'id2label keys must be integer indices, got {key!r}')
        if index < 0:
            raise _ModelLoadError(f'id2label keys must be non-negative, got {key!r}')
        if not isinstance(name, str) or not name:
            raise _ModelLoadError(f'id2label values must be non-empty strings, got {name!r}')
        if index in indexed:
            raise _ModelLoadError(f'id2label has duplicate key {index}')
        indexed[index] = name

    label_count = len(indexed)
    if sorted(indexed) != list(range(label_count)):
        raise _ModelLoadError(f'id2label keys must be contiguous 0..{label_count - 1}, got {sorted(indexed)}')

    label_names = tuple(indexed[i] for i in range(label_count))
    if len(set(label_names)) != label_count:
        raise _ModelLoadError('id2label label names must be unique; a repeated name would make score_kind ambiguous')

    if primary_label not in label_names:
        raise _ModelLoadError(f'primary_label {primary_label!r} is not among id2label labels {list(label_names)}')

    if expected_sha256:
        actual = _sha256_file(os.path.join(model_dir, weight_name))
        if actual != expected_sha256:
            raise _ModelLoadError(f'{weight_name} sha256 mismatch (expected {expected_sha256}, got {actual})')

    return _SequenceIdentity(
        label_names=label_names,
        primary_index=label_names.index(primary_label),
    )


class _StudentIdentity:
    """Validated identity card of a pooled-student checkpoint: calibrated
    temperature and the lab model id from manifest.json."""

    __slots__ = ('temperature', 'model_id')

    def __init__(self, temperature: float, model_id: Optional[str]):
        self.temperature = temperature
        self.model_id = model_id


def _read_student_identity(checkpoint_dir: str, expected_sha256: Optional[str] = None) -> _StudentIdentity:
    """Validate the checkpoint's identity card before any heavy work.

    Required files present, temperature finite/positive and identical in
    calibration.json and manifest.json (the lab's identity check — these two
    files are the checkpoint's identity card), and — when configured — the
    sha256 anchor of best.pt. Raises ``_ModelLoadError`` on any failure.
    """
    for name in _REQUIRED_CHECKPOINT_FILES:
        if not os.path.isfile(os.path.join(checkpoint_dir, name)):
            raise _ModelLoadError(f'checkpoint file missing: {name}')

    try:
        with open(os.path.join(checkpoint_dir, 'calibration.json'), encoding='utf-8') as f:
            calibration = json.load(f)
    except OSError, ValueError, UnicodeDecodeError:
        raise _ModelLoadError('calibration.json is not valid JSON')

    if not isinstance(calibration, dict):
        raise _ModelLoadError('calibration.json is not a JSON object')

    temperature = calibration.get('temperature')
    if not _is_finite_number(temperature) or temperature <= 0:
        raise _ModelLoadError('calibration.json temperature is missing, non-finite, or <= 0')

    try:
        with open(os.path.join(checkpoint_dir, 'manifest.json'), encoding='utf-8') as f:
            manifest = json.load(f)
    except OSError, ValueError, UnicodeDecodeError:
        raise _ModelLoadError('manifest.json is not valid JSON')

    if not isinstance(manifest, dict):
        raise _ModelLoadError('manifest.json is not a JSON object')

    manifest_calibration = manifest.get('calibration')
    manifest_temperature = manifest_calibration.get('temperature') if isinstance(manifest_calibration, dict) else None
    if isinstance(manifest_temperature, bool) or not isinstance(manifest_temperature, (int, float)):
        raise _ModelLoadError('manifest.json calibration.temperature is missing or non-finite')
    if not _is_finite_number(manifest_temperature):
        raise _ModelLoadError('manifest.json calibration.temperature is missing or non-finite')
    if float(manifest_temperature) != float(temperature):
        raise _ModelLoadError('temperature mismatch between calibration.json and manifest.json')

    if expected_sha256:
        actual = _sha256_file(os.path.join(checkpoint_dir, 'best.pt'))
        if actual != expected_sha256:
            raise _ModelLoadError(f'best.pt sha256 mismatch (expected {expected_sha256}, got {actual})')

    model_id = manifest.get('model_id')
    return _StudentIdentity(temperature=float(temperature), model_id=model_id if isinstance(model_id, str) else None)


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
    """Calibrated probability ``sigmoid(logit / temperature)``.

    Returns ``None`` when either input is non-finite (NaN/±Inf/huge ints) or
    the temperature is not strictly positive. The two-branch form avoids
    overflow for any finite inputs (never ``math.exp`` of a large negative
    directly).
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


# ---------------------------------------------------------------------------
# Loaded model wrappers
# ---------------------------------------------------------------------------


class _SequenceModel:
    """A loaded sequence classifier: tokenizer + model + the authoritative
    label kinds + the primary index + the truncation cap. Constructed only
    by ``_build_sequence_model`` (torch present)."""

    __slots__ = ('_tokenizer', '_model', '_torch', 'label_names', 'label_indices', 'primary_index', 'max_length')

    def __init__(
        self,
        tokenizer: Any,
        model: Any,
        torch_mod: Any,
        identity: _SequenceIdentity,
        max_length: int,
    ):
        self._tokenizer = tokenizer
        self._model = model
        self._torch = torch_mod
        self.label_names = identity.label_names
        self.label_indices = identity.label_indices
        self.primary_index = identity.primary_index
        self.max_length = max_length

    def label_index(self, kind: str) -> Optional[int]:
        """The logits column for a requested kind (a label name), or None
        when the kind is not one of the checkpoint's labels."""
        return self.label_indices.get(kind)

    def score(self, text: str, index: int) -> Optional[float]:
        """P(label[index]) for one text, or None on a non-finite probability.

        Tokenize (truncate at the configured cap), forward under no_grad,
        softmax over the logits, take the requested column. padding=False:
        batch of one.
        """
        batch = self._tokenizer(
            text,
            padding=False,
            truncation=True,
            max_length=self.max_length,
            return_tensors='pt',
        )
        inputs = {'input_ids': batch['input_ids']}
        if 'attention_mask' in batch:
            inputs['attention_mask'] = batch['attention_mask']
        with self._torch.no_grad():
            output = self._model(**inputs)
        probs = self._torch.softmax(output.logits[0], dim=-1)
        value = float(probs[index])
        if not math.isfinite(value):
            return None
        return value


class _StudentModel:
    """A loaded pooled-student classifier: tokenizer + nn.Module + calibrated
    temperature. Constructed only by ``_build_student_model`` (torch
    present)."""

    __slots__ = ('_tokenizer', '_model', '_torch', 'temperature', 'model_id')

    def __init__(self, tokenizer: Any, model: Any, torch_mod: Any, temperature: float, model_id: Optional[str]):
        self._tokenizer = tokenizer
        self._model = model
        self._torch = torch_mod
        self.temperature = temperature
        self.model_id = model_id

    def score(self, text: str) -> Optional[float]:
        """Calibrated probability for one raw text, or None on a non-finite
        logit.

        Mirrors the lab's reference inference: tokenize (truncate at 64
        tokens), forward under no_grad, masked mean pooling inside the
        module's forward, temperature sigmoid. padding=False: batch of one.
        """
        batch = self._tokenizer(
            text,
            padding=False,
            truncation=True,
            max_length=_STUDENT_MAX_LENGTH_TOKENS,
            return_tensors='pt',
        )
        with self._torch.no_grad():
            output = self._model(input_ids=batch['input_ids'], attention_mask=batch['attention_mask'])
        values = output.detach().to('cpu').float().tolist()
        if not values:
            return None
        return _temperature_sigmoid(float(values[0]), self.temperature)


# ---------------------------------------------------------------------------
# Model factories (lazy torch/transformers imports; module must import
# cleanly with torch absent)
# ---------------------------------------------------------------------------


def _build_sequence_model(
    model_dir: str,
    threads: int,
    primary_label: str,
    expected_sha256: Optional[str] = None,
    max_length: int = _DEFAULT_TRUNCATION_MAX_LENGTH,
) -> _SequenceModel:
    """Build and load the sequence classifier. All torch/transformers
    imports live inside this body.

    Raises ``_ModelLoadError`` for validation failures and ``ImportError``
    when torch/transformers are unavailable; everything else propagates for
    the loader to classify.
    """
    identity = _read_sequence_identity(model_dir, expected_sha256, primary_label)

    import torch
    from transformers import AutoModelForSequenceClassification, AutoTokenizer

    tokenizer = AutoTokenizer.from_pretrained(model_dir)
    model, loading_info = AutoModelForSequenceClassification.from_pretrained(model_dir, output_loading_info=True)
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

    num_labels = int(getattr(model.config, 'num_labels', len(identity.label_names)))
    if not 0 <= identity.primary_index < num_labels:
        raise _ModelLoadError(f'primary index {identity.primary_index} out of range for {num_labels} model labels')

    return _SequenceModel(tokenizer=tokenizer, model=model, torch_mod=torch, identity=identity, max_length=max_length)


def _build_student_model(
    checkpoint_dir: str,
    encoder_dir: str,
    threads: int,
    expected_sha256: Optional[str] = None,
) -> _StudentModel:
    """Build and load the pooled-student classifier. All torch/transformers
    imports live inside this body. Construction mirrors the lab integration
    guide / ``train_student.build_model`` exactly.

    Raises ``_ModelLoadError`` for validation failures and ``ImportError``
    when torch/transformers are unavailable; everything else propagates for
    the loader to classify.
    """
    identity = _read_student_identity(checkpoint_dir, expected_sha256)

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

    return _StudentModel(
        tokenizer=tokenizer,
        model=model,
        torch_mod=torch,
        temperature=identity.temperature,
        model_id=identity.model_id,
    )


# ---------------------------------------------------------------------------
# Backends
# ---------------------------------------------------------------------------


class LocalBackend:
    """Shared machinery for the local torch families: presence guard →
    bounded admission → per-classifier single-worker executor bridge →
    lazy single-flight load with 60 s retry suppression → fail-open scoring.

    One instance per configured classifier; all state is per-instance —
    multiple classifiers in one process
    must not share loaders, executors, or admission counters. The
    ``model_factory`` constructor kwarg is the test seam: it stands in for
    the real torch builder so tests can fake loading and inference without
    importing torch.
    """

    def __init__(
        self,
        classifier_id: str,
        *,
        torch_threads: Any = None,
        score_timeout: Any = None,
        max_in_flight: Any = None,
        model_factory: Optional[Callable[[], Any]] = None,
    ):
        self.classifier_id = classifier_id
        # Each tuning value degrades INDEPENDENTLY with a warning: one
        # malformed value must never skip the others.
        self.torch_threads = _parse_torch_threads(torch_threads, classifier_id)
        self.score_timeout = _parse_score_timeout(score_timeout, classifier_id)
        self.max_in_flight = _parse_max_in_flight(max_in_flight, classifier_id)
        self._model_factory = model_factory

        self._executor_lock = threading.Lock()
        self._executor_instance: Optional[ThreadPoolExecutor] = None

        self._admission_lock = threading.Lock()
        self._in_flight = 0

        self._load_lock = threading.Lock()
        self._model: Optional[Any] = None
        self._model_load_failed_at: Optional[float] = None
        self._last_load_outcome: Optional[str] = None

    # -- artifact presence (guard tier; stat-only, pre-admission) ----------

    def _artifacts_present(self) -> bool:
        raise NotImplementedError

    # -- kinds surface ------------------------------------------------------

    @property
    def kinds(self) -> Optional[Tuple[str, ...]]:
        """Kinds this backend can score, when known without loading.
        ``None`` means unknown-until-loaded (sequence classification derives
        kinds from id2label at load)."""
        return None

    # -- lazy single-worker executor bridge ---------------------------------

    def _executor(self) -> ThreadPoolExecutor:
        """The per-classifier bridge, created lazily under a lock: one worker
        = single-flight inference (the model is an instance-wide singleton)
        and no CPU oversubscription on top of ``torch_threads``; the event
        loop stays responsive while weights load / forward passes run."""
        executor = self._executor_instance
        if executor is not None:
            return executor
        with self._executor_lock:
            if self._executor_instance is None:
                self._executor_instance = ThreadPoolExecutor(
                    max_workers=1,
                    thread_name_prefix=f'classifier-{self.classifier_id}',
                )
            return self._executor_instance

    def shutdown(self) -> None:
        """Shut down this backend's executor if one was created (idempotent;
        a worker process never calls this — it is a test-drain seam)."""
        with self._executor_lock:
            executor = self._executor_instance
            self._executor_instance = None
        if executor is not None:
            executor.shutdown(wait=True)

    # -- bounded admission (worker-owned slot lifecycle) --------------------

    def _try_acquire(self) -> bool:
        """Nonblocking try-acquire against the per-classifier in-flight cap."""
        with self._admission_lock:
            if self._in_flight >= self.max_in_flight:
                return False
            self._in_flight += 1
            return True

    def _release(self) -> None:
        with self._admission_lock:
            self._in_flight = max(0, self._in_flight - 1)

    # -- lazy single-flight loader with retry suppression -------------------

    def _build(self) -> Any:
        """Run the model factory (torch import + checkpoint load). Called
        only from the loader, on the bridge thread, under ``_load_lock``."""
        factory = self._model_factory
        if factory is None:
            raise NotImplementedError('subclass must provide a model factory')
        return factory()

    def _get_loaded_model(self) -> Tuple[Optional[Any], Optional[str]]:
        """Return ``(model, load_outcome)``; ``model is None`` iff
        ``load_outcome`` is not None.

        Single-flight lazy load: the first caller builds the model under the
        lock while concurrent tasks wait on it. A failed load is remembered
        and retried at most once per ``_LOCAL_MODEL_RETRY_SECONDS`` — within
        the window the cached failure is returned (same outcome label)
        without re-attempting the load. A successful load is cached for the
        process lifetime.

        Called from the executor bridge thread (load events are
        classifier-scoped, not execution-scoped).
        """
        if self._model is not None:
            return self._model, None

        with self._load_lock:
            if self._model is not None:
                return self._model, None

            now = _now()
            if (
                self._model_load_failed_at is not None
                and self._last_load_outcome is not None
                and (now - self._model_load_failed_at) < _LOCAL_MODEL_RETRY_SECONDS
            ):
                # Retry suppression window: fail open against the cached failure.
                return None, self._last_load_outcome

            started = now
            try:
                model = self._build()
            except ImportError:
                _warn_dependency_once()
                outcome = OUTCOME_DEPENDENCY_MISSING
            except _ModelLoadError as exc:
                # str(exc) is static by construction (file names, digests).
                _safe_log(
                    logging.WARNING,
                    'classifier %r: local model failed validation, failing open (reason=%s)',
                    self.classifier_id,
                    str(exc),
                )
                outcome = OUTCOME_MODEL_LOAD_FAILED
            except Exception as exc:
                # Exception type only — load errors could embed filesystem paths.
                _safe_log(
                    logging.WARNING,
                    'classifier %r: local model failed to load, failing open (exception=%s)',
                    self.classifier_id,
                    type(exc).__name__,
                )
                outcome = OUTCOME_MODEL_LOAD_FAILED
            else:
                self._model = model
                self._model_load_failed_at = None
                self._last_load_outcome = None
                # getattr defaults: observability must never fail a load
                # that has already been successfully cached.
                _safe_log(
                    logging.INFO,
                    'classifier %r: local model loaded (%s, load_seconds=%.2f)',
                    self.classifier_id,
                    self._describe_model(model),
                    _now() - started,
                )
                return self._model, None

            self._model_load_failed_at = _now()
            self._last_load_outcome = outcome
            return None, outcome

    def _describe_model(self, model: Any) -> str:
        """Static, content-free facts for the load log (operator-controlled
        names only — never document content, paths, or credentials)."""
        return type(model).__name__

    # -- scoring -------------------------------------------------------------

    def _resolve_and_score(self, model: Any, text: str, kind: Optional[str]) -> Tuple[str, Optional[float]]:
        """Resolve ``kind`` against the loaded model and score. Returns
        ``(OUTCOME_SKIPPED_INVALID_KIND, None)`` for a kind the loaded model
        cannot answer; any exception propagates for the wrapper to classify."""
        raise NotImplementedError

    def _worker_execute(self, text: str, kind: Optional[str]) -> Tuple[str, Optional[float], Optional[float]]:
        """Thread-side worker wrapper: load (single-flight) + score.

        Returns a structured ``(outcome, score, duration)`` result and
        publishes NO metrics — the caller owns outcome publication so a
        timed-out caller can drop this late result without double-counting.
        The admission slot is owned by THIS wrapper: released in the
        ``finally`` when the callable actually finishes, whether it ran
        immediately or was queued first. Never raises: every failure becomes
        an outcome label.
        """
        try:
            model, load_outcome = self._get_loaded_model()
            if model is None:
                # The loader already classified the failure (fresh or within
                # the retry-suppression window); hand the outcome to the caller.
                return (load_outcome or OUTCOME_MODEL_LOAD_FAILED, None, None)

            started = _now()
            try:
                outcome, score = self._resolve_and_score(model, text, kind)
            except Exception as exc:
                # Inference errors are process-local (CPU forward pass);
                # exception TYPE only — messages could carry post content.
                _safe_log(
                    logging.WARNING,
                    'classifier %r: inference failed, failing open (exception=%s)',
                    self.classifier_id,
                    type(exc).__name__,
                )
                return (OUTCOME_INFERENCE_ERROR, None, None)

            if outcome != OUTCOME_SCORE:
                # A requested kind the loaded model cannot answer. The kind
                # name is an operator-controlled config value, safe to log.
                _safe_log(
                    logging.WARNING,
                    'classifier %r: cannot score kind %r (loaded kinds: %s)',
                    self.classifier_id,
                    kind,
                    ', '.join(self._loaded_kind_names(model)),
                )
                return (outcome, None, None)

            duration = _now() - started
            if not _is_finite_number(score) or not isinstance(score, float) or not 0.0 <= float(score) <= 1.0:
                # Non-finite or out-of-range output from a nominally
                # successful forward pass (softmax columns and the
                # temperature sigmoid are both in [0, 1] by construction, so
                # anything else is a broken model, not a score).
                _safe_log(logging.WARNING, 'classifier %r: non-finite model output, failing open', self.classifier_id)
                return (OUTCOME_INFERENCE_ERROR, None, None)

            return (OUTCOME_SCORE, score, duration)
        except Exception as exc:
            # Fail open on unexpected worker errors. Exception text may
            # contain document content; report the type only.
            _safe_log(
                logging.WARNING,
                'classifier %r: unexpected internal failure; failing open (exception=%s)',
                self.classifier_id,
                type(exc).__name__,
            )
            return (OUTCOME_INFERENCE_ERROR, None, None)
        finally:
            self._release()

    def _loaded_kind_names(self, model: Any) -> Tuple[str, ...]:
        """Kind names the loaded model can answer (for diagnostics logs)."""
        return ()

    # -- async entry point ---------------------------------------------------

    async def evaluate(self, text: str, kind: Optional[str] = None) -> LocalScoreResult:
        """Score ``text`` (optionally a non-primary ``score_kind``), fail-open.

        Guard order: presence guard (zero side effects — no admission, no
        loader, no torch import) → bounded admission → executor bridge →
        internal deadline. Only caller cancellation propagates.
        """
        if not self._artifacts_present():
            return LocalScoreResult(OUTCOME_SKIPPED_UNCONFIGURED)

        if not self._try_acquire():
            return LocalScoreResult(OUTCOME_SKIPPED_OVERLOADED)

        loop = asyncio.get_running_loop()
        try:
            inner = loop.run_in_executor(self._executor(), self._worker_execute, text, kind)
        except Exception as exc:
            # Submission failure (e.g. executor shutdown): the slot was
            # acquired but no wrapper exists to release it — release inline
            # and fail open. Exception type only.
            self._release()
            _safe_log(
                logging.WARNING,
                'classifier %r: executor submission failed, failing open (exception=%s)',
                self.classifier_id,
                type(exc).__name__,
            )
            return LocalScoreResult(OUTCOME_INFERENCE_ERROR)

        # shield() makes the timeout safe: on expiry wait_for cancels only
        # the outer shield — the admitted thread work continues to
        # completion and its wrapper releases the slot. Repeated timed-out
        # calls therefore cannot pile up executor work beyond max_in_flight.
        try:
            outcome, score, duration = await asyncio.wait_for(asyncio.shield(inner), timeout=self.score_timeout)
        except asyncio.TimeoutError:
            # Late worker result is deliberately DISCARDED (not published):
            # outcome publication stays single-count per execution.
            return LocalScoreResult(OUTCOME_INFERENCE_TIMEOUT)
        except asyncio.CancelledError:
            # External cancellation propagates to the caller. Cleanup NEVER
            # awaits worker completion (that would defeat the internal
            # deadline): the admitted work keeps running so its wrapper
            # releases the slot.
            raise
        except Exception as exc:
            # The wrapper never raises by contract; a belt-and-braces
            # fail-open for infrastructure surprises. Type only.
            _safe_log(
                logging.WARNING,
                'classifier %r: bridge await failed, failing open (exception=%s)',
                self.classifier_id,
                type(exc).__name__,
            )
            return LocalScoreResult(OUTCOME_INFERENCE_ERROR)

        return LocalScoreResult(outcome if outcome else OUTCOME_INFERENCE_ERROR, score, duration)


class SequenceClassificationBackend(LocalBackend):
    """``backend: local`` / ``family: sequence_classification`` — a HF
    ``*ForSequenceClassification`` checkpoint whose ``id2label`` is
    authoritative. ``score_kind=None`` scores ``primary_label``; any other
    configured label name selects its column."""

    def __init__(
        self,
        spec: SequenceClassificationSpec,
        model_factory: Optional[Callable[[], Any]] = None,
    ):
        super().__init__(
            spec.classifier_id,
            torch_threads=spec.torch_threads,
            score_timeout=spec.score_timeout,
            max_in_flight=spec.max_in_flight,
            model_factory=model_factory,
        )
        self.model_dir = spec.model_dir
        self.expected_sha256 = spec.sha256
        self.primary_label = spec.primary_label
        self.max_length_tokens = _parse_truncation_max_length(spec.truncation_max_length, spec.classifier_id)
        if model_factory is None:
            self._model_factory = lambda: _build_sequence_model(
                self.model_dir,
                self.torch_threads,
                self.primary_label,
                self.expected_sha256,
                self.max_length_tokens,
            )

    def _artifacts_present(self) -> bool:
        return _sequence_artifacts_present(self.model_dir)

    @property
    def kinds(self) -> Optional[Tuple[str, ...]]:
        model = self._model
        if model is None:
            return None
        return model.label_names

    def _resolve_and_score(self, model: Any, text: str, kind: Optional[str]) -> Tuple[str, Optional[float]]:
        index = model.primary_index if kind is None else model.label_index(kind)
        if index is None:
            return OUTCOME_SKIPPED_INVALID_KIND, None
        return OUTCOME_SCORE, model.score(text, index)

    def _loaded_kind_names(self, model: Any) -> Tuple[str, ...]:
        return model.label_names

    def _describe_model(self, model: Any) -> str:
        return f'primary_label={model.label_names[model.primary_index]!r}'


class PooledStudentBackend(LocalBackend):
    """``backend: local`` / ``family: pooled_student`` — the distilled
    student classifier (HF encoder + masked mean pooling + single-logit
    head, temperature-calibrated). One implicit kind (``score``)."""

    def __init__(
        self,
        spec: PooledStudentSpec,
        model_factory: Optional[Callable[[], Any]] = None,
    ):
        super().__init__(
            spec.classifier_id,
            torch_threads=spec.torch_threads,
            score_timeout=spec.score_timeout,
            max_in_flight=spec.max_in_flight,
            model_factory=model_factory,
        )
        self.checkpoint_dir = spec.checkpoint_dir
        self.encoder_dir = spec.encoder_dir
        self.expected_sha256 = spec.sha256
        if model_factory is None:
            self._model_factory = lambda: _build_student_model(
                self.checkpoint_dir,
                self.encoder_dir,
                self.torch_threads,
                self.expected_sha256,
            )

    def _artifacts_present(self) -> bool:
        return _student_artifacts_present(self.checkpoint_dir, self.encoder_dir)

    @property
    def kinds(self) -> Optional[Tuple[str, ...]]:
        return (POOLED_STUDENT_KIND,)

    def _resolve_and_score(self, model: Any, text: str, kind: Optional[str]) -> Tuple[str, Optional[float]]:
        if kind is not None and kind != POOLED_STUDENT_KIND:
            return OUTCOME_SKIPPED_INVALID_KIND, None
        return OUTCOME_SCORE, model.score(text)

    def _loaded_kind_names(self, model: Any) -> Tuple[str, ...]:
        return (POOLED_STUDENT_KIND,)

    def _describe_model(self, model: Any) -> str:
        return f'model_id={getattr(model, "model_id", None)!r}, temperature={getattr(model, "temperature", None)!r}'


# ---------------------------------------------------------------------------
# One-time dependency warning (process-wide; the message never quotes the
# exception: its text could carry paths)
# ---------------------------------------------------------------------------

_DEPENDENCY_WARNED = False


def _warn_dependency_once() -> None:
    global _DEPENDENCY_WARNED
    if _DEPENDENCY_WARNED:
        return
    _DEPENDENCY_WARNED = True
    _safe_log(
        logging.WARNING,
        'classifier framework: torch/transformers unavailable in this image; '
        'local classifier backends are disabled until the dependency is installed',
    )
