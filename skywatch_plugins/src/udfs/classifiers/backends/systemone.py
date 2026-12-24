# pattern: Imperative Shell
"""System One backend for the generic classifier framework (Jev / CoPE-B-S1).

Speaks the System One HTTP primitive for ``backend: systemone`` specs:
``POST {base_url}/v1/systemone`` with Bearer auth, where ``base_url`` is a
Jev cloud root (e.g. ``https://api.typesafe.ai``) or a self-hosted
System One-spec server root (e.g. the CoPE-B-S1 SGLang container,
``zentropiai/cope-s1-sglang``). One Noul question per declared kind is asked
in ONE request (CoPE-B-S1 answers up to 26 typed questions per pass — the
≤26 limit is enforced at parse tier; Jev runs them in parallel), and the
response carries ``answers.{kind}.noul`` = P(yes) per question.

Interface (shared with the local families)
------------------------------------------

``await backend.evaluate(text, kind=None) -> LocalScoreResult`` — the same
structured result contract as ``backends/local.py`` and ``backends/http.py``:

- ``outcome`` — ``'score'`` on success; otherwise the fail-open
  classification: ``'skipped_unconfigured'`` (empty ``base_url``: zero I/O,
  no session, no breaker interaction — this is what keeps every hosted
  example inert by default), ``'skipped_invalid_kind'`` (``kind`` not among
  the declared kinds), ``'skipped_breaker_open'`` (breaker fast-fail), or
  one of the transport/HTTP/parse labels from
  ``udfs.classifiers.breaker.Outcome`` (``connection_error``,
  ``connect_timeout``, ``read_timeout``, ``http_429``, ``http_5xx``,
  ``http_4xx``, ``invalid_json``, ``malformed_response``).
- ``score`` — set only alongside ``'score'``: the ``noul`` P(yes) value for
  ``kind`` (``None`` resolves to the spec's ``primary`` kind).
- ``duration`` — wall time of the request that produced the score, set only
  alongside a score. Memo hits carry the duration of the original request.

The backend publishes NO metrics and NO in-flight gauges — the
``ClassifierScore`` UDF owns ``osprey_classifier_*`` publication exactly once
per result; the structured ``outcome`` label is the gauge/metric integration
surface.

Exact request
-------------

::

    POST {base_url}/v1/systemone
    Content-Type: application/json
    Authorization: Bearer <key>            # only when api_key_env resolves

    {
      "model": "<spec.model>",
      "state": <spec.state_field ? {state_field: text} : text>,
      "questions": {
        "<kind>": {"type": "noul", "instructions": "<kinds.<kind>>"}
      }
    }

``criteria`` is omitted (the ruleset schema carries ``instructions`` only).
The URL joins ``base_url.rstrip('/') + '/v1/systemone'`` — operators point
``base_url`` at the server ROOT, not at a versioned path.

Memo + single-flight (via ``shared_fetch``): one request
answers ALL kinds, so the key is ``kind_shared_key(classifier_id,
sha256(text))`` and the cached value is the full kind→score map — sibling
``score_kind`` invocations for the same text share the one request.
Failures are never memoized. Only the exception TYPE of an infrastructure
surprise is ever logged — its text could embed the endpoint or payload
paths.

Circuit breaker + outcome classification: identical
to ``backends/http.py`` — 429/5xx/transport/timeout/malformed responses
count toward tripping; deterministic 4xx capability failures do not.
Redirects are refused (a 307/308 must not replay this POST — including its
auth header and the text — to another origin); any 3xx is
``malformed_response``; non-2xx fails open.

Timeout: the raw ``timeout`` tuning value degrades independently at
construction (absent → 10 s default silently; invalid/out-of-range →
default with a warning; must stay strictly below the ``ClassifierScore``
60 s class budget, which backstops it — including aiohttp's rounding of
the request's absolute deadline UP to the next whole second, so only
values whose rounded deadline stays below the budget are accepted).

Cancellation: only caller cancellation propagates out of
:meth:`SystemOneBackend.evaluate`; a cancelled request abandons any granted
HALF_OPEN breaker probe (so the breaker cannot strand) and re-opens with a
fresh cooldown. Every path past the POST — status errors, parse and
validation failures, unexpected internal faults, and cancellation mid-body —
releases the response before returning, so an unread streaming error body
cannot pin a bounded connector slot.
"""

import asyncio
import contextlib
import logging
import math
import time
from collections.abc import Mapping  # noqa: TC003  # annotation runtime-resolved (get_type_hints)
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import aiohttp
from osprey.worker.lib.singletons import CONFIG
from shared.async_http import get_shared_session
from udfs.classifiers.backends.local import LocalScoreResult
from udfs.classifiers.breaker import (
    BREAKER_WORTHY_KINDS,
    DEFAULT_COOLDOWN_SECONDS,
    DEFAULT_FAILURE_THRESHOLD,
    OUTCOME_FAILURE_KIND,
    CircuitBreaker,
    Outcome,
)
from udfs.classifiers.shared_fetch import (
    ScoreMemo,
    SingleFlight,
    kind_shared_key,
    text_sha256,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from udfs.classifiers.config import SystemOneClassifierSpec
logger = logging.getLogger(__name__)


def _safe_log(level: int, msg: str, *args, **kwargs) -> None:
    """Logging call that can never raise — not even from a broken handler.

    Used for every log reachable from backend execution: the fail-open
    contract forbids observability (logging included) from altering an
    execution's outcome. Never recursively logs its own failure.
    """
    with contextlib.suppress(Exception):
        logger.log(level, msg, *args, **kwargs)


def _release_response(response: aiohttp.ClientResponse | None) -> None:
    """Hand a response's connector slot back on every path past the POST.

    A status error, parse failure, or caller cancellation that abandons the
    ``ClientResponse`` leaves its connection in the connector's acquired set:
    an unread streaming error body then pins that slot until the connector is
    torn down, starving a bounded pool. ``release()`` frees the slot
    immediately — for a payload not read to EOF, aiohttp closes the
    connection instead of pooling it, so nothing has to drain an error body —
    and is a no-op after a fully read payload. It is synchronous in the
    pinned aiohttp, so it completes even while a cancellation unwinds. It
    must never raise: a release fault must not alter the classified outcome.
    """
    if response is None:
        return
    with contextlib.suppress(Exception):
        response.release()


_now = time.monotonic

_DEFAULT_TIMEOUT = 10.0
_MAX_TIMEOUT = 60.0

_SYSTEMONE_PATH = '/v1/systemone'
_USER_AGENT = 'skywatch-osprey-classifier/1.0'

OUTCOME_SCORE = 'score'
OUTCOME_SKIPPED_UNCONFIGURED = 'skipped_unconfigured'
OUTCOME_SKIPPED_INVALID_KIND = 'skipped_invalid_kind'
OUTCOME_SKIPPED_BREAKER_OPEN = 'skipped_breaker_open'
OUTCOME_INFERENCE_ERROR = 'inference_error'
OUTCOME_SCORE_UNAVAILABLE = 'score_unavailable'


def _is_finite_number(value: object) -> bool:
    """Overflow-safe finiteness check.

    ``math.isfinite`` raises OverflowError on huge ints (e.g. JSON integer
    ``10**1000``), which must fail open rather than escape a scoring path.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _contains_connect_timeout(exc: BaseException) -> bool:
    """Return whether an aiohttp transport exception carries a connect-phase
    timeout.

    ``ClientConnectorError`` nests
    the concrete cause (asyncio.TimeoutError or an OSError) in
    ``__cause__``/``.exc``; a plain TimeoutError node anywhere in the graph
    of a connector/connection error is a connect timeout. Bound traversal
    prevents hostile exception graphs from looping or consuming unbounded
    work.
    """
    root_is_transport = isinstance(exc, (aiohttp.ClientConnectorError, aiohttp.ClientConnectionError))
    seen: set[int] = set()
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


def _parse_timeout(value: Any, classifier_id: str, default: float = _DEFAULT_TIMEOUT) -> float:
    """Validate the raw ``timeout`` tuning value (field-level degradation).

    Must be a finite number whose REAL deadline stays strictly below
    ``_MAX_TIMEOUT``: aiohttp rounds the request's absolute deadline UP to
    the next whole second once the total reaches its ceil threshold, so the
    actual wait can overshoot the requested value by nearly one second. The
    acceptance bound is therefore ``0 < value`` and ``ceil(value) <
    _MAX_TIMEOUT`` — anything else (NaN, ±inf, ≤ 0, a near-budget value
    whose rounded deadline would reach the ClassifierScore class backstop,
    or an int too large for float()) falls back to the default with a
    warning. Absent (None) → default silently. Each tuning value degrades
    independently.
    """
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        _safe_log(
            logging.WARNING,
            'classifier %r: invalid timeout=%r; using default %r',
            classifier_id,
            value,
            default,
        )
        return default
    try:
        numeric = float(value)
    except OverflowError:
        numeric = math.inf
    if not math.isfinite(numeric) or numeric <= 0 or math.ceil(numeric) >= _MAX_TIMEOUT:
        _safe_log(
            logging.WARNING,
            'classifier %r: invalid timeout=%r; using default %r',
            classifier_id,
            value,
            default,
        )
        return default
    return float(value)


def _validate_noul(raw: object) -> float | None:
    """Validate one ``answers.<kind>.noul`` value: numeric (bool excluded),
    finite, and within [0.0, 1.0] — a P(yes) probability. Anything else is
    an unusable response. The finiteness check is overflow-safe."""
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    if not _is_finite_number(raw):
        return None
    value = float(raw)
    if value < 0.0 or value > 1.0:
        return None
    return value


def _systemone_url(base_url: str) -> str:
    """Join the server-root ``base_url`` with the System One endpoint path.
    Operators configure the ROOT (``https://api.typesafe.ai``), so a
    trailing slash must not produce a double slash."""
    return base_url.rstrip('/') + _SYSTEMONE_PATH


@dataclass(frozen=True)
class _FetchResult:
    """The memoized single-request value: the validated kind→score map.
    ``SingleFlight`` memoizes successes only — failures return bare ``None``
    and are never cached. The request's duration is NOT carried here: it
    belongs to the one invocation whose request produced the map (written to
    that invocation's cell), so memo hits and sibling joins never re-observe
    a stale latency."""

    scores: Mapping[str, float]


class SystemOneBackend:
    """``backend: systemone`` — one ``POST {base_url}/v1/systemone`` asks a
    Noul question per declared kind and answers all of them at once.

    One instance per configured classifier; all state is per-instance
    (memo, single-flight map, breaker — no module singletons, so multiple
    systemone classifiers in one process stay isolated). ``clock``,
    ``failure_threshold``, and ``cooldown_seconds`` are diagnostic/test
    seams (defaults: 5 failures / 60 s cooldown).
    """

    def __init__(
        self,
        spec: SystemOneClassifierSpec,
        *,
        clock: Callable[[], float] | None = None,
        failure_threshold: int = DEFAULT_FAILURE_THRESHOLD,
        cooldown_seconds: float = DEFAULT_COOLDOWN_SECONDS,
    ):
        self.classifier_id = spec.classifier_id
        self._log_name = f'ClassifierScore[{self.classifier_id}]'
        self.base_url = spec.base_url
        self.model = spec.model
        self.state_field = spec.state_field
        self.kinds_map: dict[str, str] = dict(spec.kinds)
        self.primary = spec.primary
        self.timeout = _parse_timeout(spec.timeout, self.classifier_id)
        self.api_key = self._resolve_api_key(spec.api_key_env)

        clock_fn: Callable[[], float] = clock if clock is not None else _now
        self._breaker = CircuitBreaker(
            failure_threshold=failure_threshold,
            cooldown_seconds=cooldown_seconds,
            clock=clock_fn,
            log_name=self._log_name,
        )
        self._memo = ScoreMemo(clock=clock_fn)
        self._flights = SingleFlight(memo=self._memo, log_name=self._log_name)

    @property
    def kinds(self) -> tuple[str, ...]:
        """Kinds this backend can score (all declared at parse time; the
        parse tier already enforced the ≤26 Noul-question request limit)."""
        return tuple(self.kinds_map)

    def _resolve_api_key(self, api_key_env: str | None) -> str | None:
        """Resolve the credential VALUE from the env var NAMED in the spec,
        at construction, through ``CONFIG.instance()``. Unreadable config
        means no credential (header omitted) — never a crash and never a
        logged value."""
        if not api_key_env:
            return None
        try:
            return CONFIG.instance().get_optional_str(api_key_env)
        except Exception as exc:
            _safe_log(
                logging.WARNING,
                '%s: failed to read config, continuing without credential (exception=%s)',
                self._log_name,
                type(exc).__name__,
            )
            return None

    def _fail(self, outcome: Outcome, permit: int | None, cell: dict) -> None:
        """Record a failed-open inference: breaker resolution + log — no-throw.
        The breaker resolves FIRST so terminal completion never depends on
        logging health. The outcome lands in THIS invocation's cell (never a
        shared attribute), so each flight's classification stays attributable
        to its own key under concurrency. No metrics: the caller owns
        publication."""
        kind = OUTCOME_FAILURE_KIND[outcome]
        self._breaker.record_failure(kind, permit)
        cell['outcome'] = outcome.value
        if kind in BREAKER_WORTHY_KINDS:
            _safe_log(
                logging.WARNING, '%s: inference failed open (outcome=%s)', self._log_name, outcome.value
            )
        else:
            _safe_log(
                logging.INFO,
                '%s: inference failed open (outcome=%s); not counted toward the circuit breaker',
                self._log_name,
                outcome.value,
            )
        return None

    def _skip_breaker(self, cell: dict) -> None:
        """Fast-fail while the breaker is open. No request, no breaker
        mutation."""
        cell['outcome'] = OUTCOME_SKIPPED_BREAKER_OPEN
        _safe_log(
            logging.INFO,
            '%s: circuit breaker open; fast-failing open (outcome=%s)',
            self._log_name,
            OUTCOME_SKIPPED_BREAKER_OPEN,
        )
        return None

    async def evaluate(self, text: str, kind: str | None = None) -> LocalScoreResult:
        """Score ``text`` for ``kind`` (``None`` → the spec's primary kind),
        fail-open; only caller cancellation propagates.

        Guard order: unconfigured ``base_url`` (zero I/O — no session
        acquisition, no breaker interaction) → kind resolution →
        memo/single-flight.
        """
        if not self.base_url:
            return LocalScoreResult(OUTCOME_SKIPPED_UNCONFIGURED)

        resolved = self.primary if kind is None else kind
        if resolved not in self.kinds_map:
            return LocalScoreResult(OUTCOME_SKIPPED_INVALID_KIND)

        key = kind_shared_key(self.classifier_id, text_sha256(text))
        cell: dict = {}
        fetched = await self._flights.run(key, lambda: self._fetch_all(text, cell))
        if fetched is None:
            return LocalScoreResult(cell.get('outcome') or OUTCOME_SCORE_UNAVAILABLE)
        return LocalScoreResult(OUTCOME_SCORE, fetched.scores[resolved], cell.get('duration'))

    def _build_payload(self, text: str) -> dict[str, Any]:
        """The exact System One request body: one Noul question per kind,
        all kinds in one request (the ≤26 cap is a parse-tier guarantee)."""
        if self.state_field is not None:
            state: Any = {self.state_field: text}
        else:
            state = text
        questions = {
            kind: {'type': 'noul', 'instructions': instructions}
            for kind, instructions in self.kinds_map.items()
        }
        return {'model': self.model, 'state': state, 'questions': questions}

    async def _fetch_all(self, text: str, cell: dict) -> _FetchResult | None:
        """One breaker-gated POST round trip answering every declared kind;
        ``None`` on any failure. Never raises except caller cancellation
        (which abandons a granted HALF_OPEN probe before propagating)."""
        permit = self._breaker.allow_request()
        if permit is None:
            return self._skip_breaker(cell)
        try:
            return await self._fetch_cycle(text, permit, cell)
        except asyncio.CancelledError:
            self._breaker.abandon_probe(permit)
            raise
        except Exception as exc:
            _safe_log(
                logging.WARNING,
                '%s: unexpected internal failure; failing open (exception=%s)',
                self._log_name,
                type(exc).__name__,
            )
            return self._fail(Outcome.MALFORMED_RESPONSE, permit, cell)

    async def _fetch_cycle(self, text: str, permit: int, cell: dict) -> _FetchResult | None:
        headers = {'Content-Type': 'application/json', 'User-Agent': _USER_AGENT}
        if self.api_key:
            headers['Authorization'] = f'Bearer {self.api_key}'
        payload = self._build_payload(text)

        if not self._breaker.begin_request(permit):
            return self._skip_breaker(cell)

        try:
            start_value = _now()
            start = float(start_value) if _is_finite_number(start_value) else None
        except Exception:
            start = None

        session = await get_shared_session()
        transport_outcome: Outcome | None = None
        response: aiohttp.ClientResponse | None = None
        try:
            response = await session.post(
                _systemone_url(self.base_url),
                json=payload,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=self.timeout),
                allow_redirects=False,
            )
        except aiohttp.ClientConnectorError as exc:
            transport_outcome = (
                Outcome.CONNECT_TIMEOUT if _contains_connect_timeout(exc) else Outcome.CONNECTION_ERROR
            )
        except TimeoutError:
            transport_outcome = Outcome.READ_TIMEOUT
        except aiohttp.ClientConnectionError as exc:
            transport_outcome = (
                Outcome.CONNECT_TIMEOUT if _contains_connect_timeout(exc) else Outcome.CONNECTION_ERROR
            )
        except aiohttp.ClientError:
            transport_outcome = Outcome.CONNECTION_ERROR

        if transport_outcome is not None:
            return self._fail(transport_outcome, permit, cell)
        if response is None:
            return self._fail(Outcome.CONNECTION_ERROR, permit, cell)

        try:
            status = response.status
            if status == 429:
                return self._fail(Outcome.HTTP_429, permit, cell)
            if status >= 500:
                return self._fail(Outcome.HTTP_5XX, permit, cell)
            if status >= 400:
                return self._fail(Outcome.HTTP_4XX, permit, cell)
            if status >= 300:
                return self._fail(Outcome.MALFORMED_RESPONSE, permit, cell)

            try:
                data = await response.json()
            except ValueError, aiohttp.ContentTypeError:
                return self._fail(Outcome.INVALID_JSON, permit, cell)
            except TimeoutError:
                return self._fail(Outcome.READ_TIMEOUT, permit, cell)
            except aiohttp.ClientPayloadError:
                return self._fail(Outcome.CONNECTION_ERROR, permit, cell)
            except aiohttp.ClientConnectionError:
                return self._fail(Outcome.CONNECTION_ERROR, permit, cell)
            except aiohttp.ClientError:
                return self._fail(Outcome.CONNECTION_ERROR, permit, cell)
            if not isinstance(data, dict):
                return self._fail(Outcome.INVALID_JSON, permit, cell)

            answers = data.get('answers')
            if not isinstance(answers, dict):
                return self._fail(Outcome.MALFORMED_RESPONSE, permit, cell)

            scores: dict[str, float] = {}
            for kind_name in self.kinds_map:
                entry = answers.get(kind_name)
                if not isinstance(entry, dict):
                    return self._fail(Outcome.MALFORMED_RESPONSE, permit, cell)
                value = _validate_noul(entry.get('noul'))
                if value is None:
                    return self._fail(Outcome.MALFORMED_RESPONSE, permit, cell)
                scores[kind_name] = value

            self._breaker.record_success(permit)

            if start is not None:
                try:
                    raw = _now() - start
                    if _is_finite_number(raw) and raw >= 0:
                        cell['duration'] = float(raw)
                except Exception:
                    pass
            return _FetchResult(scores=scores)
        finally:
            _release_response(response)
