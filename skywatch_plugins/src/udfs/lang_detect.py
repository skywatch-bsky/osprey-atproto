"""Detect the language of post, embed-card, or profile text with lingua.

``SkywatchDetectLanguage`` returns the lowercase ISO 639-1 code of the
detected language (e.g. ``'fr'``, ``'en'``; ISO 639-3 when a language has no
two-letter code), so SML rules can gate English-only lexicon rules (slurs,
hate speech) on *detected* language instead of the client-declared ``langs``
field — which is absent on embed cards and unreliable in general. The
classifier is lingua 2.x (Rust/PyO3, FST models for 75 languages, no runtime
dependencies, fully offline).

Motivating case: the French COP31 news post
``at://did:plc:uhsv3u2ewlchgh3uzzy3bjp2/app.bsky.feed.post/4blhmldch5ais``
was labeled ``contains-slur`` by ``ContainsSlurEmbedPostRule`` because the
embed card title "La « pire de toutes les COP » touche à sa fin sans accord
et avec un **retard** historique" contains "retard" (French for "delay") —
an English slur-list hit on a rule with no language gate at all. The
rules-integration guide (``skywatch_plugins/docs/language-detection.md``)
documents the gate recipes and the not-English footgun; rule changes
themselves live in the ruleset — production rules in the separate private
``skywatch-bsky/osprey-ruleset`` repository — and are out of scope here.

Score semantics
---------------
Input contract: the raw text to classify (post text, embed-card
title/description, or profile description — pass ``str``, unwrapping
``Optional[str]`` sources via ``ResolveOptional`` first), truncated to the
first ``_MAX_TEXT_CHARS`` (8192) characters — record fields are
attacker-controlled and unbounded, and detection is ngram-frequency-based
so a prefix carries the signal; the bound keeps guard/memo/classifier work
linear and small even on hostile input. lingua's
confidence is RELATIVE among its 75 supported languages, not an
out-of-distribution probability: text in an unsupported language can be
confidently assigned to a near neighbor (possibly ``'en'``). The result is
returned only when the top confidence clears
``OSPREY_LANG_MIN_CONFIDENCE`` (default 0.5); a URL/mention/emoji-only text
is skipped deterministically by the no-linguistic-content guard instead of
trusting the classifier (the recorded noise input "🚨🚨🚨 🔥
https://example.com/whatever" scores ENGLISH 0.281 — a real assignment, not
a rejection).

Everything fails open: a disabled flag, empty text, no linguistic content,
a false ``when_all`` item, a saturated admission gate, an expired internal
deadline, missing lingua, a failed load, or any inference error returns
``None`` — never a raised exception and never a fabricated code.
**Caller cancellation is the one exception to the ``None`` contract**: the
``CancelledError`` propagates to the caller (who cancelled and never
observed a result), nothing is published, and the already-admitted thread
work runs to completion so it can release its admission slot.

Loading
-------
The detector builds lazily inside the executor bridge on the first
execution that needs it, once per process, under a single lock
(single-flight). A failed load is retried at most once per 60 s; within
that window executions fail open against the cached failure. A successful
load is cached for the process lifetime.

Threading note and admission control
------------------------------------
lingua's native compute is not known to release the GIL, so detection runs
inside a dedicated single-worker ``ThreadPoolExecutor`` bridge — the event
loop stays responsive to the extent the measurement shows, not by
assumption. The bridge design was settled by a per-scenario
fresh-process heartbeat measurement on the dev host (2026-11-25, recorded
with its methodology in ``models/README.md``): LAZY model loading
(``from_all_languages().build()``, no eager preload) — the worst observed
event-loop stall is ~19-23 ms under sustained warm load and ~15-16 ms at
genuinely-cold first encounters, far under the 50 ms budget, while eager
preloading buys nothing (the one-time build is ~0.1 s either way). The
measurement demonstrates bounded observed stalls, not GIL release:
``scripts/smoke_lang_detect_gil_heartbeat.py`` (per-scenario fresh
subprocesses) and the fresh-interpreter heartbeat test in
``tests/udfs/test_lang_detect.py`` are the deployment-host regression
gates. If a deployment host ever fails the recorded budget, the escalation
(single-child process bridge) is documented as future work in
``models/README.md``.

Admission: at most ``_MAX_IN_FLIGHT`` calls (wider than hate_score's 2 —
detection is sub-millisecond-typical against torch's ~60 ms forward pass)
are admitted per process; further calls return ``None`` with the
``skipped_overloaded`` outcome immediately. The slot is owned by the
submitted worker wrapper — its thread-side ``finally`` releases it when the
callable actually finishes, so a timed-out or cancelled caller can never
free a slot early. The await uses
``asyncio.wait_for(asyncio.shield(inner), ...)``: on expiry only the outer
shield is cancelled while the admitted work continues to completion.
Outcome publication is caller-owned: the wrapper returns a structured
``(outcome, code, confidence, duration)`` result and ``async_execute``
publishes every counter/histogram exactly once — a late-completing
timed-out thread's result is discarded instead of double-counted.

Memoization
-----------
Detection is a deterministic pure function of the text, so a bounded
process-wide LRU memo (lock-guarded ``OrderedDict``, 4096 entries keyed by
a 16-byte digest of the text so the keys cannot pin unbounded RSS, no TTL)
stores the RAW ``(code, confidence)`` and every caller re-applies its own
instance's threshold — a differently-configured instance sharing the
process-wide memo re-decides from the stored raw values and memo entries
never need invalidation when the threshold changes. The memo lives in front
of the admission gate: a hit costs no slot and no thread work. It mirrors
``resolve_host_ips.py``'s memo pattern minus the TTL (no staleness —
determinism), and deliberately differs from hate/spam scores, which are
never memoized.

Dependency invariant
--------------------
Registration imports every UDF module at startup and the worker/UI images
share the same plugin code, so this module must import cleanly with lingua
absent. All lingua imports live inside the detector factory body — never at
module top level. Models ship inside the wheel itself: provenance is the
``uv.lock`` pin, there is no ``OSPREY_*_MODEL_DIR`` to stage or digest, and
the UDF is enabled by default with an env kill switch
(``OSPREY_LANG_DETECT_ENABLED``).
"""

import asyncio
import hashlib
import logging
import math
import re
import threading
import time
from collections import OrderedDict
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

# No-linguistic-content guard: the minimum alphabetic characters that must
# remain after stripping URL-like spans and @mentions before the classifier
# is trusted with the text. Below this, detection is skipped deterministically.
_MIN_ALPHA_CHARS = 3

_LOCAL_MODEL_RETRY_SECONDS = 60.0

# Bounded admission. Detection is sub-millisecond-typical (measured warm
# p50 ~0.9-1.7 ms) against hate_score's ~60 ms torch forward pass, so a wider
# bound than hate's 2 is right: 8 admitted calls (one running + seven queued)
# before overload fails open.
_MAX_IN_FLIGHT = 8

# Internal deadline for one admitted execution (queue wait + load-or-cache +
# detection). The class-level ``timeout`` below stays purely a backstop
# above this; the measured one-time lazy build is 0.10 s and steady state is
# sub-millisecond, so 5 s already covers pathological cold-start disks.
_DEFAULT_LANG_TIMEOUT = 5.0
_CLASS_TIMEOUT = 60.0

_DEFAULT_MIN_CONFIDENCE = 0.5

# Input bound (review finding): record text fields are attacker-controlled
# and unbounded at the record layer, so every downstream cost (guard scan,
# alpha count, memo key, lingua inference) is paid on a prefix of at most
# this many characters. Detection is ngram-frequency-based — text beyond a
# few hundred characters adds no signal — so an 8 KB prefix loses nothing
# real while capping hostile-input work on the event loop.
_MAX_TEXT_CHARS = 8192

# Bounded LRU memo: text-digest -> (iso_code, top_confidence). Detection is a
# deterministic pure function of the text, so no TTL (unlike
# resolve_host_ips' DNS memo); the entry cap bounds cardinality and the
# DIGEST keys bound footprint — raw text keys would let a hostile stream
# pin entry-count x input-bound characters of RSS (measured up to
# ~128 MiB at the caps), while 16-byte digests hold the whole memo under
# ~1 MiB.
_MEMO_MAX_ENTRIES = 4096

# URL-like span stripping for the no-linguistic-content guard, following the
# package's URL extraction conventions (``URL_PATTERN`` in udfs.string):
# a scheme with an authority (any RFC 3986 scheme — at:// URIs are
# idiomatic in this domain — not just http/https), optional www., dotted
# domain labels, TLD, optional path/query/fragment — plus schemeless URLs
# and Bluesky @mention handles. Scheme and www. matching is
# case-insensitive ("HTTPS://…", "WWW.…" are URLs too) and the schemeless
# domain suffix consumes ``?``/``#`` runs as well as ``:``/``/`` so a
# query-string-only URL ("example.com?x=1") is fully stripped. The guard
# strips these from a COPY of the input; the classification input stays
# the original text.
#
# ReDoS discipline: the bare-domain alternative carries a
# negative lookbehind and a possessive label repetition. Without them,
# hostile near-miss input (``'a.' * n`` — a legal embed description shape)
# makes ``re.sub`` retry the unanchored label run at every start position
# and backtrack through it, quadratic in input length, measured at
# ~1 s for 16 KB — on the EVENT LOOP, before admission, so the thread
# bridge cannot bound it. The lookbehind (ASCII classes — a Unicode-aware
# ``\w`` would let accent- or CJK-glued domains escape stripping) allows a
# label run to start only at a true run boundary; the MIDDLE labels are a
# possessive run whose elements must be followed by another domain
# character, so they can never swallow the terminal TLD —
# ``example.com.`` (a link before sentence punctuation) still strips
# ``example.com`` and ``example.com./path`` strips whole, while ``++``
# refuses to give labels back after the TLD check fails. Together they
# make the scan linear (verified: 16× data → ~13× time, byte-identical
# verdicts on the guard corpus).
_URL_LIKE_PATTERN = re.compile(
    r'(?i:(?<![A-Za-z0-9+.\-@])[a-z][a-z0-9+.\-]*+://\S+)'
    r'|(?<![A-Za-z0-9_.@-])[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?\.(?:[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?\.(?=[a-zA-Z0-9]))*+[a-zA-Z]{2,}(?:[:/.?#][^\s]*)?'
    r'|@[A-Za-z0-9_.-]+'
)

# Outcome label values for lang_detect_evaluations. Load outcomes are reported
# by async_execute when the loader hands back a failure (fresh or
# suppressed); cancelled calls publish nothing (the caller never observed a
# result and the thread-side late result is dropped).
OUTCOME_DETECTED = 'detected'
OUTCOME_LOW_CONFIDENCE = 'low_confidence'
OUTCOME_SKIPPED_DISABLED = 'skipped_disabled'
OUTCOME_SKIPPED_EMPTY_TEXT = 'skipped_empty_text'
OUTCOME_SKIPPED_NO_LANGUAGE_CONTENT = 'skipped_no_language_content'
OUTCOME_SKIPPED_WHEN_ALL_FALSE = 'skipped_when_all_false'
OUTCOME_SKIPPED_OVERLOADED = 'skipped_overloaded'
OUTCOME_INFERENCE_TIMEOUT = 'inference_timeout'
OUTCOME_MODEL_LOAD_FAILED = 'model_load_failed'
OUTCOME_DEPENDENCY_MISSING = 'dependency_missing'
OUTCOME_INFERENCE_ERROR = 'inference_error'


def _has_language_content(text: str) -> bool:
    """Whether ``text`` holds enough alphabetic content to classify at all.

    URL-like spans and @mentions are stripped from a copy before counting —
    they are navigation, not language. Emoji and punctuation are not
    alphabetic and never count, so emoji-only or URL-only text is rejected
    deterministically (the classifier would otherwise happily assign it a
    language: the recorded noise input scores ENGLISH 0.281). Mixed
    URL+text passes on the strength of the prose, and the classification
    input remains the ORIGINAL text — the guard only decides whether there
    is language to detect.
    """
    residual = _URL_LIKE_PATTERN.sub(' ', text)
    return sum(1 for ch in residual if ch.isalpha()) >= _MIN_ALPHA_CHARS


def _parse_min_confidence(value: Any, default: float = _DEFAULT_MIN_CONFIDENCE) -> float:
    """Validate ``OSPREY_LANG_MIN_CONFIDENCE``.

    Must be a finite number in [0.0, 1.0) — anything else (NaN, ±inf, < 0,
    >= 1.0, bool) falls back to the default with a warning. 1.0 is excluded
    because it could never accept a decision; 0.0 accepts every decision.
    """
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(float(value))
        or not (0.0 <= float(value) < 1.0)
    ):
        _safe_log(
            logging.WARNING,
            'SkywatchDetectLanguage: invalid OSPREY_LANG_MIN_CONFIDENCE=%r; using default %r',
            value,
            default,
        )
        return default
    return float(value)


def _parse_lang_timeout(value: Any, default: float = _DEFAULT_LANG_TIMEOUT) -> float:
    """Validate ``OSPREY_LANG_DETECT_TIMEOUT``.

    Must be a finite number with ``0 < value < _CLASS_TIMEOUT`` — anything
    else (NaN, ±inf, ≤ 0, ≥ the class backstop, bool) falls back to the
    default with a warning, keeping the internal deadline safely inside the
    runtime's class-level budget (hate_score's score-timeout discipline).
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
            'SkywatchDetectLanguage: invalid OSPREY_LANG_DETECT_TIMEOUT=%r; using default %r',
            value,
            default,
        )
        return default
    return float(value)


def _iso_code(language: Any) -> Optional[str]:
    """Lowercase ISO code for a lingua ``Language``: 639-1 when present,
    639-3 otherwise (all 75 languages in lingua 2.2.0 carry a 639-1 code —
    the fallback is defensive against future language additions)."""
    iso = language.iso_code_639_1
    if iso is None:
        iso = language.iso_code_639_3
    if iso is None:
        return None
    return iso.name.lower()


def _score_text(detector: Any, text: str) -> Tuple[Optional[str], Optional[float]]:
    """``(iso_code, top_confidence)`` for one text, or ``(None, None)`` when
    the result is unusable (empty ranking or a non-finite confidence).

    Pure classification — no metrics, no logging, no memo (the worker
    wrapper owns those decisions). Raises propagate to the caller for
    classification as ``inference_error``.
    """
    values = detector.compute_language_confidence_values(text)
    if not values:
        return None, None
    top = values[0]
    confidence = float(top.value)
    if not math.isfinite(confidence):
        return None, None
    code = _iso_code(top.language)
    if code is None:
        return None, None
    return code, confidence


# ---------------------------------------------------------------------------
# Process-wide lazy loader (single-flight, fail-open, retry-suppressed)
# ---------------------------------------------------------------------------

_LOCK = threading.Lock()
_DETECTOR: Optional[Any] = None
_DETECTOR_LOAD_FAILED_AT: Optional[float] = None
_LAST_LOAD_OUTCOME: Optional[str] = None
_DEPENDENCY_WARNED = False


def _warn_dependency_once() -> None:
    """One-time static WARNING when lingua is missing. The message never
    quotes the exception: its text could carry paths."""
    global _DEPENDENCY_WARNED
    if _DEPENDENCY_WARNED:
        return
    _DEPENDENCY_WARNED = True
    _safe_log(
        logging.WARNING,
        'SkywatchDetectLanguage: lingua unavailable in this image; '
        'language detection is disabled until the dependency is installed',
    )


def _build_detector() -> Any:
    """Build the lingua detector. All lingua imports live inside this body —
    the module itself must import without lingua.

    LAZY model loading (no ``with_preloaded_language_models()``) is a
    measured decision, not an oversight: eager preloading buys nothing (the
    one-time build is ~0.1 s either way) and on a page-cache-cold install
    preloading 75 models in one GIL-held span can briefly exceed the loop
    budget, while lazy first-encounter loads stay small and interleaved
    (recorded in ``models/README.md``).

    Raises ``ImportError`` when lingua is unavailable; everything else
    propagates for the loader to classify.
    """
    from lingua import LanguageDetectorBuilder

    return LanguageDetectorBuilder.from_all_languages().build()


def _get_loaded_detector() -> Tuple[Optional[Any], Optional[str]]:
    """Return ``(detector, load_outcome)``; ``detector is None`` iff
    ``load_outcome`` is not None.

    Single-flight lazy load: the first caller builds the detector under the
    lock while concurrent tasks wait on it. A failed load is remembered and
    retried at most once per ``_LOCAL_MODEL_RETRY_SECONDS`` — within the
    window the cached failure is returned (same outcome label) without
    re-attempting the load. A successful load is cached for the process
    lifetime. Called from the executor bridge thread (load events are
    process-scoped, not execution-scoped; the gauge updates stay
    thread-side).
    """
    global _DETECTOR, _DETECTOR_LOAD_FAILED_AT, _LAST_LOAD_OUTCOME

    if _DETECTOR is not None:
        return _DETECTOR, None

    with _LOCK:
        if _DETECTOR is not None:
            return _DETECTOR, None

        now = _now()
        if (
            _DETECTOR_LOAD_FAILED_AT is not None
            and _LAST_LOAD_OUTCOME is not None
            and (now - _DETECTOR_LOAD_FAILED_AT) < _LOCAL_MODEL_RETRY_SECONDS
        ):
            # Retry suppression window: fail open against the cached failure.
            return None, _LAST_LOAD_OUTCOME

        started = now
        try:
            detector = _build_detector()
        except ImportError:
            _warn_dependency_once()
            outcome = OUTCOME_DEPENDENCY_MISSING
        except Exception as exc:
            # Exception type only — load errors could embed filesystem paths.
            _safe_log(
                logging.WARNING,
                'SkywatchDetectLanguage: lingua detector failed to load, failing open (exception=%s)',
                type(exc).__name__,
            )
            outcome = OUTCOME_MODEL_LOAD_FAILED
        else:
            _DETECTOR = detector
            _DETECTOR_LOAD_FAILED_AT = None
            _LAST_LOAD_OUTCOME = None
            try:
                prom_metrics.lang_detect_model_loaded.set(1)
            except Exception:
                _safe_log(logging.WARNING, 'SkywatchDetectLanguage: metric reporting failed')
            _safe_log(
                logging.INFO,
                'SkywatchDetectLanguage: lingua detector loaded (build_seconds=%.2f)',
                _now() - started,
            )
            return _DETECTOR, None

        _DETECTOR_LOAD_FAILED_AT = _now()
        _LAST_LOAD_OUTCOME = outcome
        try:
            prom_metrics.lang_detect_model_loaded.set(0)
        except Exception:
            _safe_log(logging.WARNING, 'SkywatchDetectLanguage: metric reporting failed')
        return None, outcome


# ---------------------------------------------------------------------------
# Bounded LRU memo of raw (code, confidence) — deterministic pure function
# ---------------------------------------------------------------------------

_MEMO: 'OrderedDict[bytes, Tuple[str, float]]' = OrderedDict()
_MEMO_LOCK = threading.Lock()


def _memo_key(text: str) -> bytes:
    """Bounded-size memo key: a 16-byte blake2b digest of the text.

    Text keys would let a hostile stream pin entry-count × input-bound
    characters of RSS (measured up to ~128 MiB at the caps); digests hold
    the memo under ~1 MiB. Detection is deterministic, so digest equality
    is text equality for every practical purpose (128-bit collision
    space); the digest of a bounded input costs microseconds.
    """
    return hashlib.blake2b(text.encode('utf-8'), digest_size=16).digest()


def _memo_get(text: str) -> Optional[Tuple[str, float]]:
    """Return the memoized ``(code, confidence)`` for ``text``, or ``None``.

    A hit moves the entry to the end (insertion order is LRU order). The
    stored tuple is immutable — safe to return without copying. No expiry:
    detection is deterministic, so an entry can never go stale (this
    deliberately differs from ``resolve_host_ips``' TTL memo, whose DNS
    answers do).
    """
    key = _memo_key(text)
    with _MEMO_LOCK:
        entry = _MEMO.get(key)
        if entry is None:
            return None
        _MEMO.move_to_end(key)
        return entry


def _memo_put(text: str, code: str, confidence: float) -> None:
    """Memoize the RAW ``(code, confidence)`` for ``text`` (never the
    threshold decision — every caller re-applies its own threshold).

    Bounded: when the cap is hit, the least-recently-used entry (the front
    of the OrderedDict) is evicted. Never called for empty or
    guard-rejected text — those never reach the worker.
    """
    key = _memo_key(text)
    with _MEMO_LOCK:
        # Pop first so a re-insertion of a present key refreshes LRU order.
        _MEMO.pop(key, None)
        if len(_MEMO) >= _MEMO_MAX_ENTRIES:
            _MEMO.popitem(last=False)
        _MEMO[key] = (code, confidence)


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
        if _IN_FLIGHT <= 0:
            # Over-release (double release, or a reset racing live workers):
            # keep the floor at zero — releasing must never raise — but make
            # the accounting bug visible instead of silently absorbing it.
            _safe_log(
                logging.WARNING,
                'SkywatchDetectLanguage: admission slot release underflow (in_flight already 0)',
            )
        _IN_FLIGHT = max(0, _IN_FLIGHT - 1)


def _reset_admission() -> None:
    global _IN_FLIGHT
    with _ADMISSION_LOCK:
        _IN_FLIGHT = 0


# Dedicated single-worker executor: the bridge for lingua's GIL-held native
# compute. One worker = single-flight detection (the detector is a
# process-wide singleton) and no CPU oversubscription; the event loop stays
# responsive to the extent the recorded heartbeat measurement shows (see
# module docs — lazy load is part of the measured design, never
# eager-preload on this bridge).
_LANG_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix='lang-detect')


def _worker_execute(text: str) -> Tuple[str, Optional[str], Optional[float], Optional[float]]:
    """Thread-side worker wrapper: load (single-flight) + score.

    Returns a structured ``(outcome, code, confidence, duration)`` result
    and publishes NO evaluation metrics — ``async_execute`` owns outcome
    publication so a timed-out caller can drop this late result without
    double-counting. The admission slot is owned by THIS wrapper: released
    in the ``finally`` when the callable actually finishes, whether it ran
    immediately or was queued first. Never raises: every failure becomes an
    outcome label.
    """
    try:
        detector, load_outcome = _get_loaded_detector()
        if detector is None:
            # The loader already classified the failure (fresh or within
            # the retry-suppression window); hand the outcome to the caller.
            return (load_outcome or OUTCOME_MODEL_LOAD_FAILED, None, None, None)

        started = _now()
        try:
            code, confidence = _score_text(detector, text)
        except Exception as exc:
            # Inference errors are process-local; exception TYPE only —
            # messages could carry post content.
            _safe_log(
                logging.WARNING,
                'SkywatchDetectLanguage: inference failed, failing open (exception=%s)',
                type(exc).__name__,
            )
            return (OUTCOME_INFERENCE_ERROR, None, None, None)
        duration = _now() - started

        if code is None or confidence is None:
            # Non-finite/empty ranking from a nominally successful pass.
            _safe_log(logging.WARNING, 'SkywatchDetectLanguage: unusable model output, failing open')
            return (OUTCOME_INFERENCE_ERROR, None, None, None)

        try:
            _memo_put(text, code, confidence)
        except Exception:
            # A memo failure must never change an execution's outcome.
            _safe_log(logging.WARNING, 'SkywatchDetectLanguage: memo write failed')
        return (OUTCOME_DETECTED, code, confidence, duration)
    except Exception as exc:
        # Fail open on unexpected worker errors. Exception text may contain
        # post content; report the type only.
        _safe_log(
            logging.WARNING,
            'SkywatchDetectLanguage: unexpected internal failure; failing open (exception=%s)',
            type(exc).__name__,
        )
        return (OUTCOME_INFERENCE_ERROR, None, None, None)
    finally:
        _release_slot()


# ---------------------------------------------------------------------------
# Arguments + UDF
# ---------------------------------------------------------------------------


class SkywatchDetectLanguageArguments(ArgumentsBase):
    text: str
    """The text to classify: post text, embed-card title/description, or profile description (unwrapped to str first)"""

    when_all: List[bool]
    """The model is only called when all values in this list are True"""


class SkywatchDetectLanguage(AsyncUDFBase[SkywatchDetectLanguageArguments, Optional[str]]):
    """Detect the language of a text with lingua and return its lowercase
    ISO 639-1 code (ISO 639-3 when a language has no two-letter code).

    Returns the code only when the top confidence clears
    ``OSPREY_LANG_MIN_CONFIDENCE`` (default 0.5); ``None`` (fail-open) on
    any skip, load failure, overload, timeout, inference error, or
    low-confidence decision. Enabled by default — models ship inside the
    lingua wheel, so unlike the torch scorers there is no model-dir to
    unset; ``OSPREY_LANG_DETECT_ENABLED=False`` is the kill switch. Config
    is read once per UDF instance at worker start: changes take effect
    after a worker restart. Rules-integration guide:
    ``skywatch_plugins/docs/language-detection.md``.
    """

    # Purely a backstop above OSPREY_LANG_DETECT_TIMEOUT (default 5 s): the
    # measured one-time lazy build is 0.10 s and steady-state detection is
    # sub-millisecond.
    timeout = _CLASS_TIMEOUT

    def __init__(self, validation_context: 'ValidationContext', arguments: SkywatchDetectLanguageArguments):
        super().__init__(validation_context, arguments)

        # Pre-initialise defaults so execute() doesn't crash if CONFIG.instance() throws
        self.enabled: bool = True
        self.min_confidence: float = _DEFAULT_MIN_CONFIDENCE
        self.lang_timeout: float = _DEFAULT_LANG_TIMEOUT

        try:
            config = CONFIG.instance()
        except Exception as exc:
            # Exception type only — a config/dependency exception's message
            # could carry paths or infrastructure details.
            _safe_log(
                logging.WARNING,
                'SkywatchDetectLanguage: failed to read config, using defaults (exception=%s)',
                type(exc).__name__,
            )
            return

        # Each field parses INDEPENDENTLY: one malformed value falls back to
        # its own default and must not skip the others. Values are fixed for
        # the worker's lifetime (read once per UDF instance); the memo
        # stores raw values precisely so threshold changes never require
        # memo invalidation across differently-configured instances.
        try:
            self.enabled = bool(config.get_bool('OSPREY_LANG_DETECT_ENABLED', True))
        except Exception as exc:
            _safe_log(
                logging.WARNING,
                'SkywatchDetectLanguage: failed to read OSPREY_LANG_DETECT_ENABLED, using default True (exception=%s)',
                type(exc).__name__,
            )
        try:
            self.min_confidence = _parse_min_confidence(
                config.get_float('OSPREY_LANG_MIN_CONFIDENCE', _DEFAULT_MIN_CONFIDENCE)
            )
        except Exception as exc:
            _safe_log(
                logging.WARNING,
                'SkywatchDetectLanguage: failed to read OSPREY_LANG_MIN_CONFIDENCE, using default (exception=%s)',
                type(exc).__name__,
            )
        try:
            self.lang_timeout = _parse_lang_timeout(
                config.get_float('OSPREY_LANG_DETECT_TIMEOUT', _DEFAULT_LANG_TIMEOUT)
            )
        except Exception as exc:
            _safe_log(
                logging.WARNING,
                'SkywatchDetectLanguage: failed to read OSPREY_LANG_DETECT_TIMEOUT, using default (exception=%s)',
                type(exc).__name__,
            )

    def _publish(self, outcome: str) -> None:
        """Exactly-once caller-side evaluation counter for non-decision outcomes."""
        try:
            prom_metrics.lang_detect_evaluations.labels(outcome=outcome).inc()
        except Exception:
            _safe_log(logging.WARNING, 'SkywatchDetectLanguage: metric reporting failed')

    def _publish_decision(
        self,
        outcome: str,
        code: Optional[str],
        confidence: Optional[float],
        duration: Optional[float],
    ) -> None:
        """Record decision observability, exactly once per published outcome.

        ``lang_detect_confidence`` and ``lang_detect_results`` fire on every
        threshold decision (detected or low-confidence, fresh or memoized —
        the tuning signal is the live decision distribution); the duration
        histogram fires only when inference actually ran (memo hits cost no
        thread work, so there is no duration to observe).
        """
        try:
            prom_metrics.lang_detect_evaluations.labels(outcome=outcome).inc()
            if confidence is not None and math.isfinite(confidence):
                prom_metrics.lang_detect_confidence.observe(confidence)
            prom_metrics.lang_detect_results.labels(language=code if code else 'unknown').inc()
            if duration is not None and math.isfinite(duration) and duration >= 0:
                prom_metrics.lang_detect_inference_duration_seconds.observe(duration)
        except Exception:
            _safe_log(logging.WARNING, 'SkywatchDetectLanguage: metric reporting failed')

    async def async_execute(
        self, execution_context: ExecutionContext, arguments: SkywatchDetectLanguageArguments
    ) -> Optional[str]:
        # Cheap guards first: zero side effects, no admission, no executor
        # work, no model load.
        if not self.enabled:
            self._publish(OUTCOME_SKIPPED_DISABLED)
            return None

        if not arguments.text:
            self._publish(OUTCOME_SKIPPED_EMPTY_TEXT)
            return None

        if not all(arguments.when_all):
            self._publish(OUTCOME_SKIPPED_WHEN_ALL_FALSE)
            return None

        # Bound the input once, then run the no-linguistic-content guard —
        # both inside the fail-open wrapper: the engine statically types
        # ``text`` as str, but the never-raises contract holds regardless
        # (the truncating subscript is the first place a non-str would
        # escape, before any executor try/except could catch it). The guard
        # rejects URL/mention/emoji-only text deterministically instead of
        # trusting the classifier (which assigns real confidences to
        # noise). Exception type only.
        try:
            text = arguments.text[:_MAX_TEXT_CHARS]
            has_language_content = _has_language_content(text)
        except Exception as exc:
            _safe_log(
                logging.WARNING,
                'SkywatchDetectLanguage: content guard failed, failing open (exception=%s)',
                type(exc).__name__,
            )
            self._publish(OUTCOME_INFERENCE_ERROR)
            return None
        if not has_language_content:
            self._publish(OUTCOME_SKIPPED_NO_LANGUAGE_CONTENT)
            return None

        # Memo hit: re-apply THIS instance's threshold to the stored raw
        # values — no admission slot, no thread work, no duration metric.
        # The digest lookup stays inside the fail-open boundary: encoding
        # raises on lone surrogates (a JSON-decodable str shape), which must
        # fail open like every other seam instead of escaping async_execute.
        try:
            memoized = _memo_get(text)
        except Exception as exc:
            _safe_log(
                logging.WARNING,
                'SkywatchDetectLanguage: memo lookup failed, failing open (exception=%s)',
                type(exc).__name__,
            )
            self._publish(OUTCOME_INFERENCE_ERROR)
            return None
        if memoized is not None:
            code, confidence = memoized
            if confidence >= self.min_confidence:
                self._publish_decision(OUTCOME_DETECTED, code, confidence, None)
                return code
            self._publish_decision(OUTCOME_LOW_CONFIDENCE, code, confidence, None)
            return None

        # Bounded admission: further calls fail open immediately — the
        # runtime would otherwise convert long queue waits into outer-timeout
        # node errors (not fail-open Nones).
        if not _acquire_slot():
            self._publish(OUTCOME_SKIPPED_OVERLOADED)
            return None

        # GIL-held native compute must never run inline on the event loop;
        # the single-worker executor is the measured bridge (see module
        # docs). The slot is now owned by the worker wrapper until its
        # callable actually finishes (its finally releases it).
        loop = asyncio.get_running_loop()
        try:
            inner = loop.run_in_executor(_LANG_EXECUTOR, _worker_execute, text)
        except Exception as exc:
            # Submission failure (e.g. executor shutdown): the slot was
            # acquired but no wrapper exists to release it — release inline
            # and fail open. Exception type only.
            _release_slot()
            _safe_log(
                logging.WARNING,
                'SkywatchDetectLanguage: executor submission failed, failing open (exception=%s)',
                type(exc).__name__,
            )
            self._publish(OUTCOME_INFERENCE_ERROR)
            return None

        # shield() makes the timeout safe: on expiry wait_for cancels only
        # the outer shield — the admitted thread work continues to
        # completion and its wrapper releases the slot. Repeated timed-out
        # calls therefore cannot pile up executor work beyond _MAX_IN_FLIGHT.
        try:
            outcome, code, confidence, duration = await asyncio.wait_for(
                asyncio.shield(inner), timeout=self.lang_timeout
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
                'SkywatchDetectLanguage: bridge await failed, failing open (exception=%s)',
                type(exc).__name__,
            )
            self._publish(OUTCOME_INFERENCE_ERROR)
            return None

        # Threshold decision on the fresh raw values (the worker already
        # memoized them for future callers).
        if outcome == OUTCOME_DETECTED and code is not None and confidence is not None:
            if confidence >= self.min_confidence:
                self._publish_decision(OUTCOME_DETECTED, code, confidence, duration)
                return code
            self._publish_decision(OUTCOME_LOW_CONFIDENCE, code, confidence, duration)
            return None

        self._publish(outcome if outcome else OUTCOME_INFERENCE_ERROR)
        return None
