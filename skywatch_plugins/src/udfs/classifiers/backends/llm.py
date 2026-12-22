# pattern: Imperative Shell
"""``backend: llm`` — OpenAI-compatible chat completions with P(yes) from
label-token logprobs.

The ``instruct`` and each kind's ``query`` live in the classifier config
(``LlmClassifierSpec``), not in UDF arguments, and every configured kind is
asked as its OWN yes/no question — sibling kinds deliberately do NOT share a
request, so the memo/single-flight key is
``kind_specific_key(classifier_id, kind, sha256(text))``.

Score semantics
---------------

The model is prompted with the Shieldstral template (system prompt +
``<Instruct>: …\\n\\n<Query>: …\\n\\n<Document>: …`` user message) and
constrained to answer yes or no. Two scoring transports exist, selected via
the config ``scoring`` field:

- ``exact`` (default): the canonical label token ids (lowercase ``yes`` /
  ``no``, resolved via the endpoint's ``/tokenize`` and cached per
  ``(tokenize_url, model)`` with a TTL re-validation bound) are requested
  explicitly with ``logprob_token_ids`` + ``return_tokens_as_token_ids``, and
  the score is ``sigmoid(logprob_yes - logprob_no)``. The full-vocab
  normalization term cancels in the difference, so this is the exact
  binary-normalized yes-probability. Requires vLLM-style ``/tokenize`` +
  ``logprob_token_ids`` support.
- ``topk``: generic compatibility mode for other OpenAI-compatible servers.
  The score is ``sigmoid(lse(yes_variants) - lse(no_variants))`` from the
  ``top_logprobs`` list — approximate, and it fails open when only one class
  appears in the top-k.

Contracts
---------

**Fail-open**: every skip, misconfiguration, timeout, breaker trip, transport
failure, or parse failure resolves to a non-``score`` outcome — never a
raised exception and never a fabricated 0.0/0.5/1.0. Only caller cancellation
propagates out of :meth:`LlmBackend.evaluate`.

**Inert by default**: an empty ``base_url`` keeps the classifier inert — no
requests, no DNS, no sockets (``skipped_unconfigured``).

**Circuit breaker**: one per-classifier :class:`CircuitBreaker` instance.
Transport failures, 429/5xx, and malformed responses are breaker-worthy;
deterministic capability failures (other 4xx, exact-mode feature gaps) are
not. ``begin_request`` is the atomic admission boundary for every outbound
POST (tokenize and inference alike); a cancelled caller abandons its granted
probe so HALF_OPEN cannot strand.

**Redirects refused** on both tokenize and inference POSTs: a 3xx would
replay the auth header and the document to another origin.

**Security**: error logging carries exception types and operator-controlled
names only — never post text, endpoints, or keys. The ``Authorization``
header is omitted when ``api_key_env`` resolves to nothing. The memo keys
are ``sha256(text)`` digests, never raw text.

**Timeouts**: ``read_timeout`` (default 10 s) is each POST's aiohttp total;
``connect_timeout`` (default 2 s, clamped to ``read_timeout`` and to the
remaining aggregate budget) is applied as the aiohttp ``connect`` budget on
every POST, so the connection-establishment phase fails fast into the
``connect_timeout`` outcome while the overall request keeps the
``read_timeout`` total. Values arrive raw from the spec and degrade independently with
a warning (one malformed value never skips the others). Each is enforced
independently to ``0 < value < 60``: a >= 60 s operator budget would let the
``ClassifierScore`` UDF's 60 s class backstop override the backend's own
fail-open classification, so it degrades to the default instead. Every POST's
wire total is additionally clamped to ``_MAX_WIRE_SECONDS`` (59 s): aiohttp
rounds totals above its whole-second ceiling threshold UP (deadline =
``ceil(loop_time + total)``), so an unclamped fractional budget just under
60 s — e.g. ``read_timeout: 59.9`` — could still wait past the backstop.

**Aggregate budget (exact mode)**: one evaluation issues up to THREE POSTs
(two tokenize + one inference). Their individual budgets additionally share
an aggregate deadline that starts at ``evaluate`` entry and covers every
wait — including the per-key tokenize-resolution lock — capped at
``min(3 * read_timeout, 58)`` seconds, strictly below the 60 s class
backstop. Each POST's wire total is capped by the remaining budget, so the
evaluation always classifies its own fail-open outcome before the UDF's
backstop could cancel it. Budget expiry (``read_timeout`` outcome) is
recorded WITHOUT breaker evidence: no transport failure was observed by the
expiring caller, and whoever actually POSTed already recorded theirs.

**Metric publication is caller-owned**: this module classifies outcomes into
:class:`LlmScoreResult` values and publishes NO outcome counters — the
``ClassifierScore`` UDF owns ``osprey_classifier_*`` publication exactly once
per outcome. In-flight accounting is tracked per instance and mirrored to an
injectable ``publish_in_flight(current, high_water)`` seam (default: tracked
only), which the factory wires to the ``classifier_in_flight`` gauges.
"""

import asyncio
import logging
import math
import threading
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Optional
from urllib.parse import urlsplit, urlunsplit

import aiohttp
from osprey.worker.lib.singletons import CONFIG
from shared.async_http import get_shared_session
from udfs.classifiers.breaker import (
    BREAKER_WORTHY_KINDS,
    OUTCOME_FAILURE_KIND,
    CircuitBreaker,
    FailureKind,
    Outcome,
)
from udfs.classifiers.config import LlmClassifierSpec
from udfs.classifiers.shared_fetch import (
    ScoreMemo,
    SingleFlight,
    kind_specific_key,
    text_sha256,
)

logger = logging.getLogger(__name__)


def _safe_log(level: int, msg: str, *args, **kwargs) -> None:
    """Logging call that can never raise — not even from a broken handler.

    Used for every log reachable from a scoring path: the fail-open contract
    forbids observability (logging included) from altering an execution's
    outcome or its breaker resolution. Never recursively logs its own failure.
    """
    try:
        logger.log(level, msg, *args, **kwargs)
    except Exception:
        pass


# Module-level indirection so tests can inject a latency clock; never patch
# time.monotonic itself (shared stdlib state under ddtrace).
_now = time.monotonic


def _release_response(response: Any) -> None:
    """Best-effort synchronous release of an aiohttp client response.

    Runs on EVERY exit from a response's lifetime — success, HTTP error
    status, non-JSON or malformed body, transport error after the POST
    returned, or cancellation mid-body — so no connection is ever held past
    the request that opened it. ``release()`` returns the connection to the
    pool when the payload was fully consumed and lets aiohttp close it
    otherwise; being synchronous it is safe to run while a cancellation is
    already propagating. Never raises: connection cleanup must not alter an
    execution's classified outcome (and test doubles may not implement
    ``release`` at all).
    """
    try:
        response.release()
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_SYSTEM_PROMPT = (
    'Judge whether the Document meets the requirements based on the Query '
    'and the Instruction provided. Note that the answer can only be "yes" or "no".'
)

# Variant families used ONLY by the generic top-k compatibility mode
# (_compute_score_topk). Exact mode matches the two canonical label token ids
# instead and deliberately ignores variants.
_YES_TOKENS = ('yes', 'yes.', '"yes"', "'yes'")
_NO_TOKENS = ('no', 'no.', '"no"', "'no'")

_SCORING_EXACT = 'exact'
_SCORING_TOPK = 'topk'

# How long resolved canonical yes/no token ids stay cached before the next
# evaluation re-resolves them. Bounds the scoring drift if the endpoint is
# redeployed with a different tokenizer under the same model name.
_TOKEN_ID_TTL_SECONDS = 60 * 60

# Hard upper bound on serving a cached pair whose re-validation keeps
# failing. Within this grace window a failed re-validation falls back to the
# cached ids; beyond it the backend fails open rather than risk scoring
# against vocabulary positions that may no longer decode to 'yes'/'no'.
_TOKEN_ID_MAX_STALE_SECONDS = 24 * 60 * 60

_DEFAULT_READ_TIMEOUT = 10.0
_DEFAULT_CONNECT_TIMEOUT = 2.0
# Per-request budgets must stay strictly below the ClassifierScore UDF's
# 60 s class budget (the executor's backstop that steady state must never
# reach); a >= 60 value would let the caller's outer timeout override the
# backend's own fail-open classification, so it degrades to the default.
_MAX_TIMEOUT = 60.0
# aiohttp rounds every total above its whole-second ceiling threshold UP to
# the next full second (deadline = ceil(loop_time + total), threshold 5 s),
# adding up to — but strictly less than — one extra second. A fractional
# operator budget just under _MAX_TIMEOUT (e.g. read_timeout: 59.9) could
# therefore wire a deadline past 60 s even though the value itself passed
# the "< 60" validation. Every wire total is clamped to this bound: with
# total <= 59.0 the ceiling-rounded deadline always finishes strictly
# before the 60 s class backstop.
_MAX_WIRE_SECONDS = _MAX_TIMEOUT - 1.0
# Aggregate wall-clock budget for ONE evaluation's internal calls. Exact mode
# stacks up to three POSTs (two tokenize + one inference); without a shared
# bound their full budgets could sum to ~3x read_timeout and let the UDF's
# 60 s backstop cancel the evaluation before this backend classified its own
# fail-open outcome. The 58 s cap leaves headroom for aiohttp's whole-second
# timer ceiling (a total >= ceil_threshold rounds its deadline up by up to
# one second), so even a fully-consumed budget stays strictly below 60 s.
_MAX_TOTAL_BUDGET = 58.0
# Call count the aggregate budget covers: exact mode (two tokenize POSTs +
# one inference POST). topk mode makes a single call already bounded by
# read_timeout < 60 and tracks no aggregate deadline.
_EXACT_MODE_CALLS = 3
# Below this much remaining aggregate budget a further POST is never issued
# (it could not complete meaningfully before the deadline); the evaluation
# classifies its own read_timeout outcome instead. A 0-total aiohttp timer
# would DISABLE the timeout, so expiry must gate the call itself.
_MIN_CALL_SECONDS = 0.5

# Result-outcome values for skips and non-request failures (the failure
# outcomes are the ``breaker.Outcome`` enum values themselves).
OUTCOME_SCORE = 'score'
OUTCOME_SCORE_UNAVAILABLE = 'score_unavailable'
OUTCOME_SKIPPED_UNCONFIGURED = 'skipped_unconfigured'
OUTCOME_SKIPPED_EMPTY_TEXT = 'skipped_empty_text'
OUTCOME_SKIPPED_INVALID_KIND = 'skipped_invalid_kind'
OUTCOME_SKIPPED_BREAKER_OPEN = 'skipped_breaker_open'


# ---------------------------------------------------------------------------
# Structured result (caller-owned metric publication contract)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LlmScoreResult:
    """Structured result handed to the caller (the ClassifierScore UDF).

    ``outcome`` carries the fail-open classification: ``score`` on success,
    a ``skipped_*`` value for non-request skips, or a ``breaker.Outcome``
    value (``connection_error``, ``read_timeout``, ``http_429``, …) for a
    failed request. ``score`` is set only for ``OUTCOME_SCORE``.
    ``duration`` is the inference round-trip wall time in seconds, set only
    alongside a FRESH score — a memoized sibling hit reuses the cached score
    with ``duration=None`` so the caller never observes a fake latency. The
    UDF publishes metrics from this — exactly once — so a result is never
    double-counted.
    """

    outcome: str
    score: Optional[float] = None
    duration: Optional[float] = None


# ---------------------------------------------------------------------------
# Pure helper functions (module-level for testability)
# ---------------------------------------------------------------------------


def _build_user_message(instruct: str, query: str, document: str) -> str:
    return f'<Instruct>: {instruct}\n\n<Query>: {query}\n\n<Document>: {document}'


def _build_messages(instruct: str, query: str, document: str) -> list[dict]:
    return [
        {'role': 'system', 'content': _SYSTEM_PROMPT},
        {'role': 'user', 'content': _build_user_message(instruct, query, document)},
    ]


def _is_finite_number(value: object) -> bool:
    """Overflow-safe finiteness check.

    ``math.isfinite`` raises OverflowError on huge ints (e.g. JSON integer
    ``10**1000``), which must fail open rather than escape evaluate().
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _contains_connect_timeout(exc: BaseException) -> bool:
    """Return whether an aiohttp transport exception carries a connect-phase timeout.

    ``ClientConnectorError`` nests the concrete cause (asyncio.TimeoutError or
    an OSError) in ``__cause__``/``.exc``; a plain TimeoutError node anywhere
    in the graph of a connector/connection error is a connect timeout. Bound
    traversal prevents hostile exception graphs from looping or consuming
    unbounded work.
    """
    root_is_transport = isinstance(exc, (aiohttp.ClientConnectorError, aiohttp.ClientConnectionError))
    seen: set[int] = set()
    # Two priority queues share one hard node budget. Every discovered
    # exception contributes explicit cause/context edges before arbitrary args,
    # including exceptions that were themselves found through args.
    explicit: list[object] = [exc]
    arbitrary: list[object] = []
    explicit_enqueued = 1
    arbitrary_enqueued = 0
    while (explicit or arbitrary) and len(seen) < 64:
        current = explicit.pop(0) if explicit else arbitrary.pop(0)
        if id(current) in seen:
            continue
        seen.add(id(current))
        if root_is_transport and isinstance(current, asyncio.TimeoutError):
            return True
        if isinstance(current, aiohttp.ClientConnectorError) and isinstance(
            getattr(current, 'exc', None), asyncio.TimeoutError
        ):
            return True
        if not isinstance(current, BaseException):
            continue
        explicit_slots = max(0, 32 - explicit_enqueued)
        for linked in (current.__cause__, current.__context__)[:explicit_slots]:
            explicit.append(linked)
            explicit_enqueued += 1
        arg_slots = max(0, 32 - arbitrary_enqueued)
        args = current.args[:arg_slots]
        arbitrary.extend(args)
        arbitrary_enqueued += len(args)
    return False


def _compute_binary_score(yes_logprob: float, no_logprob: float) -> Optional[float]:
    """Exact binary-normalized yes-probability.

    ``score = sigmoid(logprob_yes - logprob_no)`` — the full-vocab
    normalization term cancels in the difference. Returns ``None`` when either
    input is non-finite (NaN/±Inf/huge ints). Mathematically the result is in
    [0, 1]; the two-branch form avoids overflow for any finite inputs.
    """
    if not _is_finite_number(yes_logprob) or not _is_finite_number(no_logprob):
        return None
    diff = float(yes_logprob) - float(no_logprob)
    if diff >= 0:
        return 1.0 / (1.0 + math.exp(-diff))
    e = math.exp(diff)
    return e / (1.0 + e)


def _logsumexp(logprobs: list[float]) -> float:
    """Numerically stable log-sum-exp for aggregating log-probabilities."""
    m = max(logprobs)
    return m + math.log(sum(math.exp(lp - m) for lp in logprobs))


def _compute_score_topk(top_logprobs: list[dict]) -> Optional[float]:
    """Approximate yes-probability from a generic top-k logprobs list.

    Compatibility mode only (the model card's own serving recipe): both
    classes present -> ``sigmoid(lse(yes_variants) - lse(no_variants))``.
    When only one class (or neither) appears in the top-k, returns ``None``
    — absence from the top-k is not zero probability, so the backend fails
    open instead of fabricating 1.0/0.0. Non-finite entries are ignored.

    A compliant top-logprobs list is vocabulary-ranked and never repeats a
    token entry. Decoded strings alone cannot establish distinct vocabulary
    identity — 'yes' and ' Yes' might be one token listed twice or two
    tokens — so a repeated class-equivalent NORMALIZED spelling is treated
    as a duplicate and is malformed/hostile (summing duplicates as
    independent probability mass would let a broken server amplify one
    class across the labeling threshold) and raises ``_ParseError`` so the
    backend fails open, mirroring the duplicate rejection in
    ``_parse_exact_response``. Surface variants that normalize DIFFERENTLY
    ('yes' vs 'yes.' vs '"yes"') remain distinct class entries and still
    aggregate via logsumexp.
    """
    yes_logprobs: list[float] = []
    no_logprobs: list[float] = []
    seen_class_tokens: set = set()
    for tok in top_logprobs:
        if not isinstance(tok, dict):
            continue
        lp = tok.get('logprob')
        if isinstance(lp, bool) or not isinstance(lp, (int, float)):
            continue
        # Overflow-safe: math.isfinite raises OverflowError on huge JSON ints.
        if not _is_finite_number(lp):
            continue
        t = str(tok.get('token', '')).strip().lower()
        if t in _YES_TOKENS or t in _NO_TOKENS:
            if t in seen_class_tokens:
                raise _ParseError(Outcome.MALFORMED_RESPONSE)
            seen_class_tokens.add(t)
        if t in _YES_TOKENS:
            yes_logprobs.append(float(lp))
        elif t in _NO_TOKENS:
            no_logprobs.append(float(lp))

    if yes_logprobs and no_logprobs:
        return _compute_binary_score(_logsumexp(yes_logprobs), _logsumexp(no_logprobs))
    return None


def _derive_tokenize_url(endpoint: str) -> str:
    """Derive the vLLM /tokenize URL from the chat-completions endpoint URL.

    vLLM mounts ``/tokenize`` at the server root (not under ``/v1``), so
    ``http://shield:8000/v1/chat/completions`` -> ``http://shield:8000/tokenize``.
    Parsed with urllib (not raw suffix stripping) so trailing slashes and
    extra path prefixes survive: ``http://h/prefix/v1/chat/completions/`` ->
    ``http://h/prefix/tokenize``. Any query string or fragment is dropped
    deliberately (tokenize is identified by path, not query). Building the
    tokenize URL as ``base_url + '/tokenize'`` would produce ``/v1/tokenize``
    and break exact mode on vLLM — this derivation is the contract.
    """
    parts = urlsplit(endpoint)
    path = parts.path or '/'
    path = path.rstrip('/')
    for suffix in ('/chat/completions', '/v1'):
        if path.endswith(suffix):
            path = path[: -len(suffix)]
    path = path.rstrip('/')
    return urlunsplit((parts.scheme, parts.netloc, path + '/tokenize', '', ''))


# ---------------------------------------------------------------------------
# Canonical label-token resolution (exact mode)
# ---------------------------------------------------------------------------


class _TokenizeTransportError(Exception):
    """Transport-level failure on /tokenize; breaker-worthy via ``outcome``."""

    def __init__(self, outcome: Outcome, *, breaker_recorded: bool = False):
        super().__init__(outcome.value)
        self.outcome = outcome
        self.breaker_recorded = breaker_recorded


class _LabelCapabilityError(Exception):
    """Deterministic, non-breaker-worthy exact-scoring capability failure."""


class _PermitRevoked(Exception):
    """An admitted caller became stale while waiting for token resolution."""


class _TokenizeBudgetExpired(Exception):
    """The evaluation's aggregate internal budget expired before a tokenize
    POST could be issued.

    This is the backend's own scheduling constraint, NOT endpoint evidence:
    no I/O was observed failing, so resolving must not record a failed
    attempt (the next evaluation must still retry) and the backend
    classifies the ``read_timeout`` fail-open outcome WITHOUT breaker
    evidence — whichever caller's POSTs actually timed out already recorded
    that. A cached pair inside the revalidate grace window still falls back,
    exactly as a transport failure would: budget expiry says nothing about
    cached ids' validity.
    """


class _LabelTokens:
    """Resolution and caching of the canonical yes/no token ids.

    The cache is keyed by ``(tokenize_url, model)`` and log lines carry an
    injectable owner prefix. The module-level ``_LABEL_TOKENS`` instance below
    is shared
    by every ``llm`` backend, so two classifiers pointing at the same
    endpoint+model resolve the label tokens once per process.

    Successful resolutions are cached per ``(tokenize_url, model)``.
    ``_TOKEN_ID_TTL_SECONDS`` after the last SUCCESSFUL resolution, the next
    evaluation re-validates (bounding tokenizer-drift exposure); failures are
    NOT cached while unresolved — at most 2 tokenize POSTs per evaluation,
    and at most one re-validation attempt per TTL window once a pair is
    cached. Transport failures are breaker-worthy (a fully-down host trips
    the breaker even in exact mode); capability failures are not.

    A failed re-validation within ``_TOKEN_ID_MAX_STALE_SECONDS`` of the last
    successful resolution falls back to the cached ids — a momentarily
    unreachable or changed /tokenize route says nothing about the ids'
    validity — but the successful-resolution timestamp is NOT renewed, so
    the grace window only ever shrinks. Beyond it the backend fails open: a
    cached pair whose validity can no longer be confirmed must not keep
    producing fully-validated-looking scores against a possibly-remapped
    vocabulary. Recovery requires one successful re-validation. Retry is
    suppressed to at most one re-validation attempt per TTL window in every
    state, including past hard expiry (a permanently broken /tokenize route
    must not be re-queried on every evaluation).

    A clock fault at the commit of a successful resolution caches the pair
    with unknown timestamps; the first reliable clock read re-anchors a
    fresh TTL window (the pair resolved only moments ago) instead of
    guessing its age.
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic, log_name: str = 'ClassifierScore'):
        # Per-(tokenize_url, model) asyncio locks. Resolution awaits network
        # I/O INSIDE its critical section, so the coordination primitive must
        # be async: a threading.Lock held across an await blocks the event
        # loop thread itself — the second contender's synchronous acquire
        # would wedge the whole worker while the holder waits on network I/O
        # that can now never run. asyncio.Lock is cancellation-safe: a waiter
        # cancelled while queued never wedges the lock, and a holder
        # cancelled mid-resolution releases it through the async-with exit.
        # The guard below only ever protects synchronous dict operations
        # (get-or-create has no await inside), the same single-loop-thread
        # rationale shared_fetch.py records for its threading.Lock.
        # Resolutions for DIFFERENT endpoint+model pairs proceed in parallel;
        # the (loop, lock) pair lets a fresh loop in tests re-bind without
        # reusing a lock bound to a closed loop.
        self._key_locks: dict = {}
        self._key_locks_guard = threading.Lock()
        self._clock = clock
        self._log_name = log_name
        # (tokenize_url, model) -> (yes_id, no_id, resolved_at, last_attempt_at);
        # timestamps are None only for a commit that happened during a clock
        # fault (re-anchored on the next reliable read).
        self._cache: dict = {}

    def _key_lock(self, key: tuple) -> asyncio.Lock:
        """Return the per-key resolution lock for THIS running loop.

        One lock per (tokenize_url, model): concurrent callers for the same
        endpoint+model serialize their resolution (the first resolves while
        the rest queue on the async lock, then serve from the cache), while
        different endpoint+model pairs never block each other. Locks bind to
        the loop they were created under; if the instance is reused on a new
        loop (tests), a fresh lock is minted rather than failing on the old
        loop's binding.
        """
        loop = asyncio.get_running_loop()
        with self._key_locks_guard:
            entry = self._key_locks.get(key)
            if entry is not None and entry[0] is loop:
                return entry[1]
            lock = asyncio.Lock()
            self._key_locks[key] = (loop, lock)
            return lock

    def _now_or_none(self) -> Optional[float]:
        """Clock read; ``None`` on a clock fault (never fails scoring)."""
        try:
            value = float(self._clock())
            if math.isfinite(value):
                return value
        except Exception:
            pass
        return None

    def _plan(self, cached: Optional[tuple]) -> str:
        """What to do with a cached pair.

        Returns ``'serve'`` (within the TTL, retry not yet due, or clock
        fault — availability over strictness when time is unknown),
        ``'revalidate'`` (TTL elapsed, retry due, still inside the grace
        window: attempt re-validation, fall back to the cached pair on
        failure), ``'expired'`` (past the hard max-stale bound and an
        attempt is due: attempt re-validation, fail open on failure — no
        fallback), ``'expired_wait'`` (past the hard bound but the last
        attempt failed recently: fail open WITHOUT I/O until the retry is
        due — a permanently broken /tokenize route must not be hammered on
        every evaluation), or ``'reanchor'`` (unknown timestamps from a
        clock fault at commit).
        """
        if cached is None:
            return 'revalidate'
        if cached[2] is None or cached[3] is None:
            # Unknown timestamps (clock fault at commit): resolve() re-anchors
            # under the lock; never serve straight from the lock-free path or
            # the re-anchor would be starved.
            return 'reanchor'
        now = self._now_or_none()
        if now is None:
            return 'serve'
        retry_due = (now - cached[3]) >= _TOKEN_ID_TTL_SECONDS
        if now - cached[2] >= _TOKEN_ID_MAX_STALE_SECONDS:
            return 'expired' if retry_due else 'expired_wait'
        if now - cached[2] < _TOKEN_ID_TTL_SECONDS:
            return 'serve'
        return 'revalidate' if retry_due else 'serve'

    async def resolve(
        self,
        tokenize_url: str,
        model: str,
        session: 'aiohttp.ClientSession',
        headers: dict,
        timeout_seconds: float,
        begin_io: Callable[[], bool],
        record_transport_failure: Callable[[Outcome], None],
        *,
        call_budget: Optional[Callable[[], float]] = None,
        connect_timeout: float = 0.0,
    ) -> tuple[int, int]:
        """Return (yes_id, no_id), resolving and caching them if needed.

        Raises ``_TokenizeTransportError``, ``_LabelCapabilityError``,
        ``_TokenizeBudgetExpired``, or ``_PermitRevoked`` — except when a
        failed re-validation can fall back to a cached pair inside the
        max-stale grace window. Before each tokenize POST, ``begin_io``
        atomically commits the request-start boundary under the breaker
        lock — the same ``begin_request`` primitive the inference POST uses
        — so a burst admitted before an outage cannot issue queued tokenize
        I/O after another caller has opened the breaker. A POST whose
        boundary was committed is an owned request: its stale,
        generation-scoped result cannot mutate the newer breaker state.

        ``call_budget`` (when provided) is consulted before every tokenize
        POST and returns that POST's wire total in seconds — capped by the
        caller's aggregate evaluation budget so tokenize I/O can never push
        the evaluation past the UDF's class backstop; ``0.0`` means the
        budget expired and the caller must fail open without I/O
        (``_TokenizeBudgetExpired``). The same budget bounds the WAIT for
        the per-key resolution lock: a caller whose deadline expires while
        queued raises ``_TokenizeBudgetExpired`` at its own deadline, while
        external cancellation still propagates unchanged.
        ``connect_timeout`` is applied as the aiohttp ``connect`` budget on
        each POST.
        """
        key = (tokenize_url, model)
        cached = self._cache.get(key)
        if cached is not None and self._plan(cached) == 'serve':
            return cached[0], cached[1]
        # ONE budget read gates both the early expiry check and the bounded
        # lock wait below, so callers never observe an extra consumption.
        wait_budget = call_budget() if call_budget is not None else None
        if wait_budget is not None and wait_budget <= 0:
            # The aggregate budget expired before this caller even queued on
            # the resolution lock: fail open without I/O and without waiting
            # behind a holder that cannot improve the situation.
            raise _TokenizeBudgetExpired
        lock = self._key_lock(key)
        lock_held = False
        try:
            if wait_budget is None:
                await lock.acquire()
                lock_held = True
            else:
                # The QUEUE WAIT is part of the caller's aggregate budget: a
                # caller whose deadline expires behind a slow holder fails
                # open at its own deadline instead of whenever the holder
                # happens to finish. asyncio.timeout converts ONLY its own
                # expiry into TimeoutError — an externally cancelled waiter
                # propagates CancelledError unchanged (asyncio.Lock unlinks
                # the queued waiter itself) — and ``lock_held`` covers the
                # race where the acquire completed as the deadline fired, so
                # the lock is released either way and can never leak.
                try:
                    async with asyncio.timeout(wait_budget):
                        lock_held = await lock.acquire()
                except TimeoutError:
                    raise _TokenizeBudgetExpired from None
            cached = self._cache.get(key)
            if cached is not None and cached[2] is None:
                # The pair resolved successfully moments ago but its commit
                # clock read faulted, so its age is unknown. The first
                # reliable read re-anchors a fresh TTL window — a zero
                # placeholder would misjudge the age as >= MAX_STALE on any
                # worker with long uptime.
                now = self._now_or_none()
                if now is not None:
                    cached = (cached[0], cached[1], now, now)
                    self._cache[key] = cached
                else:
                    # Time still unknowable: serve the recently-resolved pair
                    # (availability posture); the next reliable read re-anchors.
                    return cached[0], cached[1]
            plan = self._plan(cached)
            if plan == 'serve' and cached is not None:
                return cached[0], cached[1]
            if plan == 'expired_wait':
                # Hard-expired and the last attempt failed less than one TTL
                # window ago: fail open without I/O rather than hammering a
                # /tokenize route that just failed (capability failures never
                # trip the breaker, so nothing else would bound the retries).
                raise _LabelCapabilityError('cached label tokens hard-expired; re-validation retry not yet due')
            try:
                if not begin_io():
                    raise _PermitRevoked
                budget = call_budget() if call_budget is not None else timeout_seconds
                if budget <= 0:
                    raise _TokenizeBudgetExpired
                yes_id = await self._tokenize_one(tokenize_url, model, session, headers, budget, connect_timeout, 'yes')
                if not begin_io():
                    raise _PermitRevoked
                budget = call_budget() if call_budget is not None else timeout_seconds
                if budget <= 0:
                    raise _TokenizeBudgetExpired
                no_id = await self._tokenize_one(tokenize_url, model, session, headers, budget, connect_timeout, 'no')
                # The pair must be valid ATOMICALLY: equal ids would collapse
                # the two token_id keys and (with the decoded-text fallback)
                # could fabricate a score from a broken tokenizer. Handled
                # below as a capability failure so the grace-window fallback
                # applies uniformly.
                if yes_id == no_id:
                    raise _LabelCapabilityError("'yes' and 'no' resolved to the same token id")
            except _TokenizeTransportError as exc:
                # Commit the breaker failure before releasing the per-key
                # resolution lock, so the next waiter cannot race ahead of
                # OPEN.
                record_transport_failure(exc.outcome)
                exc.breaker_recorded = True
                if cached is not None and plan == 'revalidate':
                    self._record_failed_attempt(key, cached)
                    return cached[0], cached[1]
                if cached is not None and plan == 'expired':
                    self._record_failed_attempt(key, cached)
                raise
            except _TokenizeBudgetExpired:
                # Budget expiry is not endpoint evidence: no POST was issued
                # by THIS caller, so no failed attempt is recorded (the next
                # evaluation must still retry) and the breaker stays
                # untouched — the backend classifies the read_timeout
                # outcome. A cached pair inside the revalidate grace window
                # still falls back: the expiry says nothing about the cached
                # ids' validity.
                if cached is not None and plan == 'revalidate':
                    return cached[0], cached[1]
                raise
            except _LabelCapabilityError:
                if cached is not None and plan == 'revalidate':
                    self._record_failed_attempt(key, cached)
                    return cached[0], cached[1]
                if cached is not None and plan == 'expired':
                    self._record_failed_attempt(key, cached)
                raise
            # Both labels resolved — cache for a fresh TTL window; only a
            # successful resolution moves the successful-resolution
            # timestamp. The tokenize URL is deliberately NOT logged (it may
            # carry userinfo or other secret-bearing components). Logging is
            # DEFERRED until the per-key resolution lock is released: a
            # synchronous/re-entrant logging handler that re-enters the
            # backend must hit the lock-free serve path (the entry is already
            # committed), never block on the resolver lock — the lock is not
            # re-entrant, so logging before the commit can deadlock the worker.
            tokens_changed = cached is not None and (cached[0], cached[1]) != (yes_id, no_id)
            now = self._now_or_none()
            if now is None:
                # Clock fault at commit: cache with unknown timestamps; the
                # next reliable read re-anchors a fresh window. The pair is
                # still returned for THIS evaluation.
                self._cache[key] = (yes_id, no_id, None, None)
            else:
                self._cache[key] = (yes_id, no_id, now, now)
        finally:
            # Every exit from the critical section — success, early serve,
            # classified failure, budget expiry, or cancellation mid-POST —
            # releases the per-key lock for the next waiter.
            if lock_held:
                lock.release()
        if tokens_changed:
            _safe_log(
                logging.WARNING,
                '%s: canonical label token ids changed on re-resolution (tokenizer redeployed under the same model?)',
                self._log_name,
            )
        _safe_log(
            logging.INFO,
            '%s: resolved canonical label tokens (yes=%d, no=%d)',
            self._log_name,
            yes_id,
            no_id,
        )
        return yes_id, no_id

    def _record_failed_attempt(self, key, cached: tuple) -> None:
        """Note a failed re-validation attempt without renewing the
        successful-resolution timestamp (the grace window only shrinks), so
        at most one attempt happens per TTL window."""
        now = self._now_or_none()
        if now is None:
            return  # clock fault: leave the entry untouched
        self._cache[key] = (cached[0], cached[1], cached[2], now)

    @staticmethod
    async def _tokenize_one(
        tokenize_url: str,
        model: str,
        session: aiohttp.ClientSession,
        headers: dict,
        timeout_seconds: float,
        connect_timeout: float,
        text: str,
    ) -> int:
        """Tokenize one label and require exactly one integer token id.

        ``add_special_tokens=False`` keeps the BOS token out of the result
        (verified against the deployed vLLM endpoint: 'yes' -> [13059],
        'no' -> [2649]). Uses the same auth headers as inference — an
        endpoint that protects chat completions usually protects /tokenize
        too. Redirects are refused so the credential is never replayed to
        another origin. ``timeout_seconds`` is the aiohttp total and
        ``connect_timeout`` the connection-establishment budget, both
        clamped to ``_MAX_WIRE_SECONDS`` so aiohttp's whole-second ceiling
        can never push the deadline to the 60 s class backstop; the
        response's connection is released on every exit, including HTTP
        errors, unparseable bodies, and cancellation mid-read.
        """
        wire_total = min(timeout_seconds, _MAX_WIRE_SECONDS)
        try:
            resp = await session.post(
                tokenize_url,
                json={'model': model, 'prompt': text, 'add_special_tokens': False},
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=wire_total, connect=min(connect_timeout, wire_total) or None),
                allow_redirects=False,
            )
        except aiohttp.ClientConnectorError as exc:
            outcome = Outcome.CONNECT_TIMEOUT if _contains_connect_timeout(exc) else Outcome.CONNECTION_ERROR
            raise _TokenizeTransportError(outcome) from None
        except asyncio.TimeoutError:
            raise _TokenizeTransportError(Outcome.READ_TIMEOUT) from None
        except aiohttp.ClientConnectionError as exc:
            outcome = Outcome.CONNECT_TIMEOUT if _contains_connect_timeout(exc) else Outcome.CONNECTION_ERROR
            raise _TokenizeTransportError(outcome) from None
        except aiohttp.ClientError as exc:
            # Other aiohttp-level failures must not escape evaluate() —
            # map them to a transport outcome like the inference POST does.
            raise _TokenizeTransportError(Outcome.CONNECTION_ERROR) from exc

        try:
            status = resp.status
            if status == 429:
                # Rate limiting is transient service pressure, not a missing
                # capability — it must stay breaker-worthy.
                raise _TokenizeTransportError(Outcome.HTTP_429)
            if status >= 500:
                raise _TokenizeTransportError(Outcome.HTTP_5XX)
            if status >= 300:
                # Redirects are disabled above; a 3xx here means a misconfigured
                # endpoint URL — deterministic, not a health signal.
                raise _LabelCapabilityError(f'/tokenize returned HTTP {status} (redirect)')
            if status >= 400:
                raise _LabelCapabilityError(f'/tokenize returned HTTP {status}')

            try:
                data = await resp.json()
            except asyncio.TimeoutError:
                # The aiohttp total covers the body read too: a timeout while
                # reading is transport evidence (read_timeout), not a missing
                # capability — the POST phase above classifies it identically.
                raise _TokenizeTransportError(Outcome.READ_TIMEOUT) from None
            except (ValueError, aiohttp.ContentTypeError):
                raise _LabelCapabilityError('/tokenize returned non-JSON') from None
            except aiohttp.ClientError:
                # Connection dropped or payload corrupted mid-body (truncated
                # chunked body, ServerDisconnectedError): transport evidence.
                # This clause must stay AFTER the ContentTypeError clause —
                # ContentTypeError is itself a ClientError subclass.
                raise _TokenizeTransportError(Outcome.CONNECTION_ERROR) from None

            ids = None
            if isinstance(data, dict):
                id_values = [data[key] for key in ('prompt_token_ids', 'token_ids') if key in data]
                if id_values:
                    if any(not isinstance(value, list) for value in id_values):
                        raise _LabelCapabilityError('/tokenize returned a malformed token id field')
                    if any(value != id_values[0] for value in id_values[1:]):
                        raise _LabelCapabilityError('/tokenize returned conflicting token id fields')
                    ids = id_values[0]
                elif isinstance(data.get('tokens'), list):
                    # Some vLLM versions use ``tokens`` for integer IDs. It is a
                    # fallback only: decoded token strings must never shadow an
                    # explicit prompt_token_ids/token_ids list.
                    ids = data['tokens']
            if ids is None:
                raise _LabelCapabilityError('/tokenize response missing a token id list')

            if (
                len(ids) != 1
                or not isinstance(ids[0], int)
                or isinstance(ids[0], bool)
                or ids[0] < 0
                or ids[0] > 1_000_000_000
            ):
                raise _LabelCapabilityError('/tokenize returned an invalid token id list for a single-word label')
            return ids[0]
        finally:
            _release_response(resp)


# One process-wide cache: keyed by (tokenize_url, model), so classifiers that
# share an endpoint+model resolve the label tokens once (shield's per-process
# cache semantics, generalized).
_LABEL_TOKENS = _LabelTokens()


# ---------------------------------------------------------------------------
# Response parsing
# ---------------------------------------------------------------------------


class _ParseError(Exception):
    """Structured parse failure carrying its metric outcome category."""

    def __init__(self, outcome: Outcome):
        super().__init__(outcome.value)
        self.outcome = outcome


def _first_content_entry(data: object) -> dict:
    """Validate choices -> logprobs -> content -> first entry and return it.

    Raises ``_ParseError(Outcome.MALFORMED_RESPONSE)`` for any structural
    problem.
    """
    choices = data.get('choices') if isinstance(data, dict) else None
    if not isinstance(choices, list) or not choices:
        raise _ParseError(Outcome.MALFORMED_RESPONSE)
    first_choice = choices[0]
    logprobs = first_choice.get('logprobs') if isinstance(first_choice, dict) else None
    content = logprobs.get('content') if isinstance(logprobs, dict) else None
    if not isinstance(content, list) or not content:
        raise _ParseError(Outcome.MALFORMED_RESPONSE)
    entry = content[0]
    if not isinstance(entry, dict):
        raise _ParseError(Outcome.MALFORMED_RESPONSE)
    return entry


def _parse_exact_response(data: object, yes_id: int, no_id: int) -> float:
    """Extract the exact binary score from an exact-transport response.

    Matches each label by ``token_id:{id}`` (vLLM return_tokens_as_token_ids
    form) or by decoded text ``'yes'``/``'no'`` (no punctuation variants in
    exact mode). Raises ``_ParseError`` with the specific outcome for every
    failure mode. The sampled token does NOT gate the score — it may
    legitimately be a non-canonical surface form — it only earns a debug note.
    """
    entry = _first_content_entry(data)
    top = entry.get('top_logprobs')
    if not isinstance(top, list):
        raise _ParseError(Outcome.MALFORMED_RESPONSE)

    yes_key = f'token_id:{yes_id}'
    no_key = f'token_id:{no_id}'
    yes_matches: list = []
    no_matches: list = []
    for tok in top:
        if not isinstance(tok, dict):
            continue
        token = tok.get('token')
        if token == yes_key or token == 'yes':
            yes_matches.append(tok.get('logprob') if 'logprob' in tok else None)
        elif token == no_key or token == 'no':
            no_matches.append(tok.get('logprob') if 'logprob' in tok else None)

    # Exactly one usable occurrence of each canonical label is required.
    # A missing label is a missing-logprob failure; duplicate entries
    # (whether or not their values agree) make the response order-dependent —
    # a malformed/hostile server must not be able to pick the score by
    # ordering duplicates — so fail open as malformed.
    if len(yes_matches) == 0 or len(no_matches) == 0:
        raise _ParseError(Outcome.MISSING_LABEL_LOGPROB)
    if len(yes_matches) > 1 or len(no_matches) > 1:
        raise _ParseError(Outcome.MALFORMED_RESPONSE)

    yes_raw = yes_matches[0]
    no_raw = no_matches[0]

    # A present-but-unusable value (NaN/±inf/non-numeric/huge int) is a
    # distinct failure category from a malformed structure.
    if not _is_finite_number(yes_raw) or not _is_finite_number(no_raw):
        raise _ParseError(Outcome.NONFINITE_LOGPROB)

    score = _compute_binary_score(float(yes_raw), float(no_raw))
    if score is None:
        raise _ParseError(Outcome.NONFINITE_LOGPROB)

    sampled = entry.get('token')
    if sampled not in (yes_key, no_key, 'yes', 'no'):
        # Static text only: the sampled token is endpoint-controlled model
        # output and must not be echoed into logs. _safe_log so a broken
        # logging handler can never discard a valid score.
        _safe_log(
            logging.DEBUG,
            'sampled token is not a canonical label; scoring from the label logprobs',
        )
    return score


def _parse_topk_response(data: object) -> float:
    """Extract the approximate score from a generic top-k response."""
    entry = _first_content_entry(data)
    top = entry.get('top_logprobs')
    if not isinstance(top, list):
        raise _ParseError(Outcome.MALFORMED_RESPONSE)
    score = _compute_score_topk(top)
    if score is None:
        raise _ParseError(Outcome.MISSING_LABEL_LOGPROB)
    return score


# ---------------------------------------------------------------------------
# In-flight accounting (shield's gauges, instance-scoped)
# ---------------------------------------------------------------------------


class _InFlightToken:
    """Per-request ownership token for idempotent accounting cleanup."""

    def __init__(self):
        self.active = False
        self.previous_high_water = 0
        self.entered_high_water = 0


class _InFlightTracker:
    """Per-instance in-flight counter + monotone high-water mark.

    Scoped to one backend
    instance so per-classifier gauges stay independent. ``publish`` (when
    provided) receives ``(current, high_water)`` after every change; every
    publication is guarded so observability can never alter an execution's
    outcome or leak the accounting lock.
    """

    def __init__(self, publish: Optional[Callable[[float, float], None]] = None):
        self._count = 0
        self._high_water = 0
        self._lock = threading.Lock()
        self._publish = publish

    def _publish_safe(self, current: float, high_water: float) -> None:
        if self._publish is None:
            return
        try:
            self._publish(current, high_water)
        except Exception:
            _safe_log(logging.WARNING, 'in-flight gauge reporting failed')

    def _commit_entry(self, token: _InFlightToken) -> tuple[int, int]:
        with self._lock:
            token.previous_high_water = self._high_water
            self._count += 1
            self._high_water = max(self._high_water, self._count)
            token.entered_high_water = self._high_water
            token.active = True
            return self._count, self._high_water

    def _consume_token(self, token: _InFlightToken, *, rollback: bool = False) -> tuple[int, int]:
        with self._lock:
            if token.active:
                token.active = False
                self._count = max(0, self._count - 1)
                if (
                    rollback
                    and self._high_water == token.entered_high_water
                    and self._count <= token.previous_high_water
                ):
                    self._high_water = token.previous_high_water
            return self._count, self._high_water

    def snapshot(self) -> tuple[int, int]:
        with self._lock:
            return self._count, self._high_water

    def enter(self, token: _InFlightToken) -> None:
        """Commit entry once; roll it back idempotently if publication fails."""
        try:
            current, _ = self._commit_entry(token)
            self._publish_safe(current, self.snapshot()[1])
            # Re-read after publication so stale writers never lower the
            # reported high water.
            _, high_water = self.snapshot()
            self._publish_safe(current, high_water)
        except BaseException:
            current, high_water = self._consume_token(token, rollback=True)
            self._publish_safe(current, high_water)
            raise

    def exit(self, token: _InFlightToken) -> None:
        """Consume this request's accounting ownership exactly once."""
        current, _ = self._consume_token(token)
        self._publish_safe(current, self.snapshot()[1])


# ---------------------------------------------------------------------------
# Tuning-value degradation (per field)
# ---------------------------------------------------------------------------


def _coerce_positive_float(value: Any, default: float, field: str, log_name: str) -> float:
    """Degrade one raw tuning value to a finite positive float below the
    60 s class budget, or ``default``.

    Absent values take the default silently; present-but-invalid values
    (unparseable, non-finite, <= 0, or >= the ``ClassifierScore`` class
    budget) each degrade independently with a warning, so one malformed
    value never skips the others. The strict ``< 60`` bound keeps every
    request budget inside the UDF's outer timeout: the request must always
    classify its own fail-open outcome before the caller's backstop fires.
    """
    if value is None:
        return default
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError):
        parsed = None
    if parsed is None or not _is_finite_number(parsed) or parsed <= 0 or parsed >= _MAX_TIMEOUT:
        _safe_log(
            logging.WARNING,
            '%s: invalid %s=%r; using default %s',
            log_name,
            field,
            value,
            default,
        )
        return default
    return parsed


# ---------------------------------------------------------------------------
# Backend
# ---------------------------------------------------------------------------


async def _get_session() -> aiohttp.ClientSession:
    """Return the shared per-loop aiohttp session (keep-alive reuse)."""
    return await get_shared_session()


class LlmBackend:
    """OpenAI-compatible logprob scorer for one ``backend: llm`` classifier.

    Constructed from a validated :class:`LlmClassifierSpec` (plus injectable
    seams for tests and the backend factory). :meth:`evaluate` never raises
    except ``CancelledError``; every other failure resolves to a
    :class:`LlmScoreResult` with a non-``score`` outcome.
    """

    def __init__(
        self,
        spec: LlmClassifierSpec,
        *,
        config_provider: Optional[Callable[[], Any]] = None,
        breaker: Optional[CircuitBreaker] = None,
        memo: Optional[ScoreMemo] = None,
        single_flight: Optional[SingleFlight] = None,
        label_tokens: Optional[_LabelTokens] = None,
        session_getter: Optional[Callable[[], Awaitable[aiohttp.ClientSession]]] = None,
        clock: Callable[[], float] = time.monotonic,
        publish_in_flight: Optional[Callable[[float, float], None]] = None,
    ):
        self.classifier_id = spec.classifier_id
        self.model = spec.model
        self.instruct = spec.instruct
        self._primary = spec.primary
        self._queries: dict[str, str] = dict(spec.kinds)
        self._api_key_env = spec.api_key_env
        # Explicit None seams (e.g. a factory forwarding unset kwargs) fall
        # back to the same defaults as omitted arguments.
        self._clock = clock if clock is not None else time.monotonic
        self._log_name = f'classifier {spec.classifier_id}'

        base_url = spec.base_url.strip().rstrip('/') if isinstance(spec.base_url, str) else ''
        # The chat-completions URL is base_url + '/chat/completions'; the
        # tokenize URL is derived by stripping '/chat/completions' and/or
        # '/v1' path suffixes (vLLM mounts /tokenize at the server root).
        self._chat_url = f'{base_url}/chat/completions' if base_url else ''
        self._tokenize_url = _derive_tokenize_url(self._chat_url) if self._chat_url else None

        # Two-tier validation, runtime tier: tuning values degrade
        # independently with warnings (one malformed value never skips the
        # others). read_timeout is each POST's aiohttp total; connect_timeout
        # is applied as the aiohttp ``connect`` budget on every POST (the
        # connection-establishment phase fails fast into the connect_timeout
        # outcome), clamped to read_timeout so it can never exceed the total.
        self.read_timeout = _coerce_positive_float(
            spec.read_timeout, _DEFAULT_READ_TIMEOUT, 'read_timeout', self._log_name
        )
        connect_timeout = _coerce_positive_float(
            spec.connect_timeout, _DEFAULT_CONNECT_TIMEOUT, 'connect_timeout', self._log_name
        )
        self.connect_timeout = min(connect_timeout, self.read_timeout)

        raw_scoring = spec.scoring
        if raw_scoring is None:
            self.scoring = _SCORING_EXACT
        elif isinstance(raw_scoring, str) and raw_scoring in (_SCORING_EXACT, _SCORING_TOPK):
            self.scoring = raw_scoring
        else:
            _safe_log(
                logging.WARNING,
                "%s: invalid scoring=%r (expected 'exact' or 'topk'); falling back to 'exact'",
                self._log_name,
                raw_scoring,
            )
            self.scoring = _SCORING_EXACT

        # Aggregate wall-clock budget for one evaluation's internal calls,
        # tracked as a deadline stamped at evaluate() entry. Exact mode
        # stacks up to three POSTs (two tokenize + one inference) plus any
        # per-key tokenize-lock wait; bounding their SUM keeps every
        # evaluation's own fail-open classification strictly below the UDF's
        # 60 s class backstop even when every call consumes its full budget.
        # The 58 s cap absorbs aiohttp's whole-second timer ceiling. topk
        # mode makes a single call already bounded by read_timeout < 60
        # (wire-clamped to _MAX_WIRE_SECONDS) and tracks no deadline.
        if self.scoring == _SCORING_EXACT:
            self._request_budget = min(self.read_timeout * _EXACT_MODE_CALLS, _MAX_TOTAL_BUDGET)
        else:
            self._request_budget = None

        # Credential resolution happens at CONSTRUCTION through CONFIG (never
        # at parse time; the ruleset only ever names the env var). Failure to
        # resolve degrades to "no Authorization header" — never a raise.
        self.api_key: Optional[str] = None
        try:
            config = (config_provider or CONFIG.instance)()
            if self._api_key_env:
                self.api_key = config.get_optional_str(self._api_key_env)
        except Exception as exc:
            # Exception type only — the message could carry endpoint/auth detail.
            _safe_log(
                logging.WARNING,
                '%s: failed to resolve api_key_env %r, Authorization header omitted (exception=%s)',
                self._log_name,
                self._api_key_env,
                type(exc).__name__,
            )
            self.api_key = None

        self._breaker = breaker if breaker is not None else CircuitBreaker(log_name=self._log_name)
        self._memo = memo if memo is not None else ScoreMemo(clock=self._clock)
        self._single_flight = (
            single_flight if single_flight is not None else SingleFlight(memo=self._memo, log_name=self._log_name)
        )
        self._label_tokens = label_tokens if label_tokens is not None else _LABEL_TOKENS
        self._session_getter = session_getter if session_getter is not None else _get_session
        self._in_flight = _InFlightTracker(publish=publish_in_flight)
        # Exact-mode capability failures are deterministic config problems:
        # warn once per classifier, not per evaluation.
        self._capability_warned = False

    @property
    def kinds(self) -> tuple[str, ...]:
        """Kind names the config declares (for diagnostics; the UDF validates
        ``score_kind`` against the registry spec before dispatching)."""
        return tuple(self._queries)

    # -- failure bookkeeping -------------------------------------------------

    def _fail(self, outcome: Outcome, permit: Optional[int], cell: dict, *, record_breaker: bool = True) -> None:
        """Record a failed-open inference: breaker + outcome classification.

        The breaker is resolved FIRST so that terminal classification never
        depends on fallible observability. ``record_breaker=False`` marks an
        outcome that observed NO endpoint evidence (the aggregate budget
        expired — this backend's own scheduling constraint): the failure
        counters stay untouched, but a permit that holds the granted
        HALF_OPEN probe is still abandoned, because an unresolved probe
        would strand the breaker in HALF_OPEN forever. ``abandon_probe``
        ignores non-probe permits, so CLOSED-state and stale permits are
        unaffected. No metrics here — the caller owns outcome publication
        exactly once per evaluation.
        """
        kind = OUTCOME_FAILURE_KIND[outcome]
        if record_breaker:
            self._breaker.record_failure(kind, permit)
        elif permit is not None:
            self._breaker.abandon_probe(permit)
        cell['outcome'] = outcome.value
        if kind in BREAKER_WORTHY_KINDS:
            _safe_log(logging.WARNING, '%s: inference failed open (outcome=%s)', self._log_name, outcome.value)
        else:
            _safe_log(
                logging.INFO,
                '%s: inference failed open (outcome=%s); not counted toward the circuit breaker',
                self._log_name,
                outcome.value,
            )
        return None

    def _unsupported(self, permit: Optional[int], cell: dict) -> None:
        """Handle a deterministic capability failure (exact mode). No-throw."""
        self._breaker.record_failure(FailureKind.UNSUPPORTED_FEATURE, permit)
        cell['outcome'] = Outcome.UNSUPPORTED_FEATURE.value
        if not self._capability_warned:
            self._capability_warned = True
            _safe_log(
                logging.WARNING,
                '%s: endpoint does not support exact scoring (requires /tokenize and '
                'logprob_token_ids); failing open — configure scoring: topk for '
                'OpenAI-compatible servers without the vLLM extensions',
                self._log_name,
            )
        else:
            _safe_log(logging.DEBUG, '%s: exact scoring capability failure', self._log_name)
        return None

    # -- aggregate request budget ---------------------------------------------

    def _call_budget(self, deadline: Optional[float]) -> float:
        """Per-call aiohttp total for the next POST, capped by the remaining
        aggregate evaluation budget.

        Returns ``min(self.read_timeout, _MAX_WIRE_SECONDS)`` when no
        deadline is tracked (topk mode, or a clock fault at deadline
        stamping — per-call budgets are already strictly below the class
        backstop on their own, and the wire clamp keeps aiohttp's
        whole-second ceiling from pushing the deadline to 60 s). Returns
        ``0.0`` once the aggregate budget is exhausted: the caller must then
        classify its own ``read_timeout`` fail-open outcome instead of
        issuing a POST (a total of 0 would DISABLE aiohttp's timer, and a
        full-budget POST could push the evaluation past the UDF's 60 s
        backstop). The connect budget is separately clamped to this value at
        call sites so it can never exceed the total.
        """
        if deadline is None:
            return min(self.read_timeout, _MAX_WIRE_SECONDS)
        try:
            remaining = deadline - float(self._clock())
        except Exception:
            return min(self.read_timeout, _MAX_WIRE_SECONDS)
        if not _is_finite_number(remaining) or remaining <= _MIN_CALL_SECONDS:
            return 0.0
        return min(self.read_timeout, remaining, _MAX_WIRE_SECONDS)

    # -- async entry point ---------------------------------------------------

    async def evaluate(self, text: str, kind: Optional[str] = None) -> LlmScoreResult:
        """Score ``text`` for ``kind`` (``None`` = the primary kind), fail-open.

        Guard order: inert ``base_url`` (zero side effects) -> kind lookup ->
        empty text -> memo/single-flight -> circuit breaker (inside the
        single-flight owner path, so concurrent siblings never take permits
        and cannot strand a HALF_OPEN probe). Only caller cancellation
        propagates.
        """
        try:
            if not self._chat_url:
                return LlmScoreResult(OUTCOME_SKIPPED_UNCONFIGURED)

            kind_name = self._primary if kind is None else kind
            query = self._queries.get(kind_name)
            if query is None:
                return LlmScoreResult(OUTCOME_SKIPPED_INVALID_KIND)

            if not text:
                return LlmScoreResult(OUTCOME_SKIPPED_EMPTY_TEXT)

            key = kind_specific_key(self.classifier_id, kind_name, text_sha256(text))
            cell: dict = {}
            # Aggregate deadline for this evaluation's internal calls (exact
            # mode): every POST and every tokenize-resolution wait counts
            # against it. A clock fault degrades to per-call budgets only —
            # it must not prevent the request.
            deadline: Optional[float] = None
            try:
                deadline_start = float(self._clock())
                if _is_finite_number(deadline_start) and self._request_budget is not None:
                    deadline = deadline_start + self._request_budget
            except Exception:
                deadline = None
            score = await self._single_flight.run(key, lambda: self._fetch_and_score(text, query, cell, deadline))
            if score is not None:
                return LlmScoreResult(OUTCOME_SCORE, score, cell.get('duration'))
            return LlmScoreResult(cell.get('outcome') or OUTCOME_SCORE_UNAVAILABLE)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # Belt-and-braces over the guard/memo plumbing: the structured
            # paths classify every anticipated failure; nothing unexpected
            # may escape. Exception type only.
            _safe_log(
                logging.WARNING,
                '%s: unexpected internal failure; failing open (exception=%s)',
                self._log_name,
                type(exc).__name__,
            )
            return LlmScoreResult(OUTCOME_SCORE_UNAVAILABLE)

    async def _fetch_and_score(
        self, text: str, query: str, cell: dict, deadline: Optional[float] = None
    ) -> Optional[float]:
        """The single-flight owner path: acquire a permit, run the request,
        resolve the probe. Never raises except on cancellation. ``deadline``
        is the evaluation's aggregate internal budget (backend clock), or
        None when not tracked."""
        permit = self._breaker.allow_request()
        if permit is None:
            cell['outcome'] = OUTCOME_SKIPPED_BREAKER_OPEN
            return None

        # Flips True the moment a terminal outcome (success or classified
        # failure) is committed for this permit; the boundaries below must
        # never double-resolve or resolve a probe that already reported.
        resolved = {'value': False}
        try:
            score = await self._execute_request(text, query, permit, resolved, cell, deadline)
            resolved['value'] = True
            return score
        except Exception as exc:
            # Universal fail-open boundary: an unexpected internal failure
            # while holding a permit counts as a breaker-worthy malformed
            # response (an endpoint that crashes the caller is not healthy),
            # then fails open. Exception type only.
            if not resolved['value']:
                _safe_log(
                    logging.WARNING,
                    '%s: unexpected internal failure; failing open (exception=%s)',
                    self._log_name,
                    type(exc).__name__,
                )
                return self._fail(Outcome.MALFORMED_RESPONSE, permit, cell)
            return None
        except BaseException:
            # Cancellation (asyncio.CancelledError, KeyboardInterrupt):
            # resolve any granted probe so HALF_OPEN cannot be stranded, then
            # propagate — cancellation must not be swallowed.
            if not resolved['value']:
                try:
                    self._breaker.abandon_probe(permit)
                except Exception:
                    _safe_log(logging.WARNING, '%s: failed to resolve cancelled probe', self._log_name)
            raise

    async def _execute_request(
        self,
        text: str,
        query: str,
        permit: int,
        resolved: dict,
        cell: dict,
        deadline: Optional[float] = None,
    ) -> Optional[float]:
        """One classified request: tokenize resolution (exact mode), the
        inference POST, status/json/parse classification. Returns the score
        on success and None after writing the outcome into ``cell``;
        terminal paths flip ``resolved`` so the caller's boundaries never
        double-resolve the permit. ``deadline`` bounds the aggregate wall
        time of ALL of this evaluation's calls (including tokenize-lock
        waits) strictly below the UDF's class backstop."""
        session = await self._session_getter()
        headers = {'Content-Type': 'application/json'}
        if self.api_key:
            headers['Authorization'] = f'Bearer {self.api_key}'

        messages = _build_messages(self.instruct, query, text)

        # Exact mode: resolve the canonical label tokens (cached per
        # tokenize_url+model with a TTL re-validation bound on tokenizer
        # drift), then build the mode-specific payload. The tokenizer uses
        # the same auth headers as inference; each tokenize POST's wire
        # total is capped by the remaining aggregate budget.
        yes_id = no_id = None
        if self.scoring == _SCORING_EXACT:
            tokenize_url = self._tokenize_url
            if tokenize_url is None:
                # Unreachable: evaluate() skips unconfigured endpoints (empty
                # chat URL) before the owner path, and a non-empty chat URL
                # always derives a tokenize URL. Exact mode still refuses to
                # pass a missing URL into tokenize I/O.
                self._unsupported(permit, cell)
                resolved['value'] = True
                return None
            try:
                yes_id, no_id = await self._label_tokens.resolve(
                    tokenize_url,
                    self.model,
                    session,
                    headers,
                    self.read_timeout,
                    lambda: self._breaker.begin_request(permit),
                    lambda outcome: self._breaker.record_failure(
                        OUTCOME_FAILURE_KIND[outcome],
                        permit,
                        emit_transition_log=False,
                    ),
                    call_budget=lambda: self._call_budget(deadline),
                    connect_timeout=self.connect_timeout,
                )
            except _PermitRevoked:
                cell['outcome'] = OUTCOME_SKIPPED_BREAKER_OPEN
                resolved['value'] = True
                return None
            except _TokenizeTransportError as exc:
                # Transport failures are breaker-worthy: a fully-down host
                # trips the breaker even in exact mode.
                self._fail(exc.outcome, permit, cell, record_breaker=not exc.breaker_recorded)
                resolved['value'] = True
                return None
            except _TokenizeBudgetExpired:
                # The aggregate budget expired around the tokenize phase:
                # fail open as read_timeout WITHOUT breaker evidence — this
                # caller observed no failed transport (whoever actually
                # POSTed already recorded theirs), and the budget is this
                # backend's own scheduling constraint.
                self._fail(Outcome.READ_TIMEOUT, permit, cell, record_breaker=False)
                resolved['value'] = True
                return None
            except _LabelCapabilityError:
                self._unsupported(permit, cell)
                resolved['value'] = True
                return None

            if yes_id is None or no_id is None:
                # Unreachable: resolve() returns (int, int) or raises, and
                # every failure path above returns. Kept explicit so exact
                # mode cannot forward unset token ids into the payload or
                # the parser.
                self._unsupported(permit, cell)
                resolved['value'] = True
                return None
            # Validated token ids, bound as plain ints for the payload and
            # exact-mode parser below.
            yes_token_id, no_token_id = yes_id, no_id

            payload = {
                'model': self.model,
                'messages': messages,
                'max_tokens': 1,
                'temperature': 0.0,
                'logprobs': True,
                'logprob_token_ids': [yes_token_id, no_token_id],
                'return_tokens_as_token_ids': True,
                # vLLM only surfaces logprob_token_ids entries when top_logprobs
                # is also set (verified against the deployed endpoint).
                'top_logprobs': 2,
            }
        else:
            payload = {
                'model': self.model,
                'messages': messages,
                'max_tokens': 1,
                'temperature': 0.0,
                'logprobs': True,
                'top_logprobs': 20,
            }

        # Aggregate budget gate: a further POST could not complete before
        # this evaluation's deadline (e.g. the tokenize lock wait consumed
        # it). Classify read_timeout fail-open WITHOUT breaker evidence —
        # no transport failure was observed by this caller; the caller whose
        # POSTs actually timed out already recorded theirs. No admission is
        # consumed for a call that is never issued.
        per_call_budget = self._call_budget(deadline)
        if per_call_budget <= 0:
            self._fail(Outcome.READ_TIMEOUT, permit, cell, record_breaker=False)
            resolved['value'] = True
            return None

        # Atomically commit the request-start lease before issuing the POST.
        # A later OPEN transition does not retroactively cancel this started
        # call; its generation-scoped result remains stale and cannot mutate
        # the newer breaker state.
        if not self._breaker.begin_request(permit):
            cell['outcome'] = OUTCOME_SKIPPED_BREAKER_OPEN
            resolved['value'] = True
            return None

        in_flight_token = _InFlightToken()
        self._in_flight.enter(in_flight_token)
        try:
            # Best-effort latency anchor: a clock fault must not prevent the
            # request itself — duration is simply not reported.
            try:
                start_value = _now()
                start = float(start_value) if _is_finite_number(start_value) else None
                if start is None:
                    _safe_log(logging.WARNING, '%s: latency clock fault', self._log_name)
            except Exception:
                start = None
                _safe_log(logging.WARNING, '%s: latency clock fault', self._log_name)

            transport_outcome: Optional[Outcome] = None
            response = None
            try:
                # Redirects are refused: a 307/308 would replay this POST
                # (including any auth header and the document) to another
                # origin, breaking the one-POST-per-evaluation contract.
                # The total is capped by the remaining aggregate budget so
                # this POST can never push the evaluation past the UDF's
                # class backstop; the connect budget applies only to the
                # connection-establishment phase and can never exceed the
                # total.
                response = await session.post(
                    self._chat_url,
                    json=payload,
                    headers=headers,
                    timeout=aiohttp.ClientTimeout(
                        total=per_call_budget,
                        connect=min(self.connect_timeout, per_call_budget) or None,
                    ),
                    allow_redirects=False,
                )
            except aiohttp.ClientConnectorError as exc:
                transport_outcome = (
                    Outcome.CONNECT_TIMEOUT if _contains_connect_timeout(exc) else Outcome.CONNECTION_ERROR
                )
            except asyncio.TimeoutError:
                transport_outcome = Outcome.READ_TIMEOUT
            except aiohttp.ClientConnectionError as exc:
                transport_outcome = (
                    Outcome.CONNECT_TIMEOUT if _contains_connect_timeout(exc) else Outcome.CONNECTION_ERROR
                )
            except aiohttp.ClientError:
                transport_outcome = Outcome.CONNECTION_ERROR

            if transport_outcome is not None:
                # The POST itself failed; no response object was produced, so
                # there is nothing to release.
                self._fail(transport_outcome, permit, cell)
                resolved['value'] = True
                return None
            if response is None:
                # Defensive: the POST completed without producing a response
                # object — classify as an unexplained transport fault and
                # fail closed rather than dereference an absent response.
                self._fail(Outcome.CONNECTION_ERROR, permit, cell)
                resolved['value'] = True
                return None

            try:
                status = response.status
                if status == 429:
                    self._fail(Outcome.HTTP_429, permit, cell)
                    resolved['value'] = True
                    return None
                if status >= 500:
                    self._fail(Outcome.HTTP_5XX, permit, cell)
                    resolved['value'] = True
                    return None
                if status >= 400:
                    self._fail(Outcome.HTTP_4XX, permit, cell)
                    resolved['value'] = True
                    return None
                if status >= 300:
                    # 3xx (redirects refused above) or other unexpected statuses
                    # are unusable responses.
                    self._fail(Outcome.MALFORMED_RESPONSE, permit, cell)
                    resolved['value'] = True
                    return None

                try:
                    data = await response.json()
                except asyncio.TimeoutError:
                    # The aiohttp total covers the body read: a timeout while
                    # reading is the same read_timeout transport evidence as
                    # the POST phase — not a malformed payload.
                    self._fail(Outcome.READ_TIMEOUT, permit, cell)
                    resolved['value'] = True
                    return None
                except (ValueError, aiohttp.ContentTypeError):
                    self._fail(Outcome.INVALID_JSON, permit, cell)
                    resolved['value'] = True
                    return None
                except aiohttp.ClientError:
                    # Connection dropped or payload corrupted mid-body
                    # (truncated chunked body, ServerDisconnectedError,
                    # ClientPayloadError): transport evidence, classified
                    # like the POST phase. This clause must stay AFTER the
                    # ContentTypeError clause — ContentTypeError is itself a
                    # ClientError subclass.
                    self._fail(Outcome.CONNECTION_ERROR, permit, cell)
                    resolved['value'] = True
                    return None
                if not isinstance(data, dict):
                    self._fail(Outcome.INVALID_JSON, permit, cell)
                    resolved['value'] = True
                    return None

                try:
                    if self.scoring == _SCORING_EXACT:
                        score = _parse_exact_response(data, yes_token_id, no_token_id)
                    else:
                        score = _parse_topk_response(data)
                except _ParseError as exc:
                    self._fail(exc.outcome, permit, cell)
                    resolved['value'] = True
                    return None

                # Success — recorded only after the score is fully validated.
                # Duration (the caller-owned inference-latency signal) is set
                # only alongside a fresh, fully-validated score; a clock fault
                # leaves it unset rather than fabricating a value.
                self._breaker.record_success(permit)
                resolved['value'] = True
                try:
                    if start is not None:
                        end = _now()
                        if _is_finite_number(end):
                            duration = end - start
                            if math.isfinite(duration) and duration >= 0:
                                cell['duration'] = duration
                except Exception:
                    pass
                return score
            finally:
                # Every exit from a produced response — HTTP error status,
                # non-JSON body, malformed payload, success, or cancellation
                # mid-body — releases the connection back to the pool.
                _release_response(response)
        finally:
            self._in_flight.exit(in_flight_token)


__all__ = [
    'LlmBackend',
    'LlmScoreResult',
    'OUTCOME_SCORE',
    'OUTCOME_SCORE_UNAVAILABLE',
    'OUTCOME_SKIPPED_UNCONFIGURED',
    'OUTCOME_SKIPPED_EMPTY_TEXT',
    'OUTCOME_SKIPPED_INVALID_KIND',
    'OUTCOME_SKIPPED_BREAKER_OPEN',
    '_derive_tokenize_url',
]
