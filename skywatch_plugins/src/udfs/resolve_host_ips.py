"""Resolve a PDS host to its IP addresses (A + AAAA) for infrastructure gating.

``ResolveHostIps`` turns a bare hostname (e.g. ``$.eventMetadata.pdsHost``, like
``shimeji.us-east.host.bsky.network``) into the sorted, deduplicated list of its
A + AAAA addresses so SML rules can gate on infrastructure: exact IPs, CIDR
prefixes, or shared-VPS ranges (e.g. the ``aidgaza.site`` wildcard zone in
``skywatch_rules/models/monitored_pds.sml``).

Resolution layers, checked in order:

1. ``exclude`` glob patterns (``fnmatch`` semantics, case-insensitive) return
   ``[]`` with zero I/O -- use them for hosts whose moderation posture is
   handled elsewhere (e.g. ``*.bsky.network``).
2. A bounded, 5-minute in-process memo absorbs the Redis round-trip on hot paths
   (a busy PDS appears on every event).
3. Redis via ``cache_client``: key ``host-ip:{normalized host}``, value
   comma-joined sorted IPs, 30-day TTL. Failed lookups are negatively cached as
   the ``'-'`` sentinel with a 1-day TTL so a dead host does not generate
   per-event DNS traffic; the sentinel must be non-empty because ``get_str``'s
   miss default is ``''``.
4. DNS via dnspython with a single 2s budget shared across both address
   families. Resolution failures return ``[]`` (fail-open, same posture as
   ``resolve_urls``); an IP-literal host returns itself without any I/O.

SML usage::

    _PdsIpExclusions = ['*.bsky.network', '*.bsky.social']
    _PdsIps = ResolveHostIps(host=PdsHost, exclude=_PdsIpExclusions)
    # Whole-IP match via a YAML list; keep ``word_boundaries`` at its default
    # (True) -- ``word_boundaries=False`` is substring matching, so list entry
    # 62.169.31.8 would false-match resolved IP 62.169.31.85.
    _IsKnownBadPdsIp = ListContains(phrases=_PdsIps, list='monitored_pds_ips')
    # CIDR-prefix match via a regex list:
    _IsSharedVpsRange = RegexListContains(list='monitored_pds_ip_prefixes', phrases=_PdsIps)

An excluded host and an unresolved host are indistinguishable to rules (both
``[]``); that is intentional -- an exclusion means the rule author does not care
about the host's infrastructure.
"""

import asyncio
import ipaddress
import re
import threading
from collections import OrderedDict
from fnmatch import fnmatchcase
from time import monotonic
from typing import List, Optional, Set, Tuple
from urllib.parse import urlparse

import aiodns
from osprey.async_worker.adaptor.interfaces import AsyncUDFBase
from osprey.engine.executor.execution_context import ExecutionContext
from osprey.engine.udf.arguments import ArgumentsBase
from osprey.worker.lib.osprey_shared.logging import get_logger
from udfs.cache import DAY, MINUTE, async_cache_client

logger = get_logger('resolve_host_ips')

_CACHE_PREFIX = 'host-ip:'
_CACHE_TTL = 30 * DAY
_NEGATIVE_TTL = DAY
_NEGATIVE_MARKER = '-'
_MEMO_TTL = 5 * MINUTE
_MEMO_MAX_ENTRIES = 100_000
_DNS_LIFETIME_SECONDS = 2.0
_DNS_MIN_ATTEMPT_SECONDS = 0.2
# A scheme is only recognized at the start of the input: a ``://`` inside a
# path (``example.com/redirect/https://target.example``) must not switch the
# input into URL parsing mode.
_SCHEME_PATTERN = re.compile(r'^[a-z][a-z0-9+.-]*://')

resolver: 'aiodns.DNSResolver | None' = None


def _get_resolver() -> 'aiodns.DNSResolver':
    """Return the process DNS resolver, creating it on first use.

    ``aiodns.DNSResolver`` binds the running event loop at construction and
    module import runs before any loop exists (worker/UI import invariant),
    so construction is deferred.
    """
    global resolver
    if resolver is None:
        resolver = aiodns.DNSResolver(timeout=_DNS_LIFETIME_SECONDS)
    return resolver


# PDS hosts are FQDNs; aiodns sends no search-list suffixes (the dnspython
# ``resolver.search = []`` posture).

# dnspython → aiodns/pycares error-code mapping (classification table). aiodns
# raises ``aiodns.error.DNSError`` whose ``args[0]`` is the pycares errno:
#   dnspython NXDOMAIN      -> ENOTFOUND (host does not exist)
#   dnspython NoAnswer      -> ENODATA (host exists, no A/AAAA record)
#   dnspython Timeout       -> ETIMEOUT (query budget exhausted)
#   NoNameservers (all SERVFAIL) -> ESERVFAIL
# Anything else is a transport-level surprise and is logged + treated like a
# timeout family failure (non-fatal, empty list, fail-open).


def _classify_ares_error(exc: Exception) -> str:
    code = exc.args[0] if exc.args else None
    try:
        import pycares

        if isinstance(code, int):
            if code == pycares.errno.ARES_ENOTFOUND:
                return 'nxdomain'
            if code == pycares.errno.ARES_ENODATA:
                return 'no_answer'
            if code == pycares.errno.ARES_ETIMEOUT:
                return 'timeout'
            if code == pycares.errno.ARES_ESERVFAIL:
                return 'servfail'
    except Exception:
        pass
    return 'other'


# Injectable clock so tests can advance time without mutating the shared
# ``time`` module (house pattern: the clock classes in tests/udfs/test_shield.py).
_now = monotonic

# In-process memo in front of the Redis layer: normalized host -> (expiry, ips)
# in expiry order. Stores negative results (empty lists) too, and is bounded by
# eviction in ``_memo_put`` so a long-lived worker's RSS cannot grow with
# distinct-host cardinality. An OrderedDict is required, not a nice-to-have:
# eviction repeatedly deletes from the front, and a compact dict's
# ``next(iter(d))`` degrades quadratically over accumulated tombstones (an
# OrderedDict's linked list keeps it O(1)). All memo access runs under
# ``_MEMO_LOCK``: the check-then-act sequences here are compound, and
# GIL-atomic single dict operations do not make them safe against a concurrent
# expiry-pop racing eviction. DNS and Redis I/O happen outside the lock. The
# lock stays a ``threading.Lock`` (not asyncio): every guarded section is
# synchronous with no ``await`` inside, and the async executor runs UDFs on a
# single event-loop thread, so the lock is uncontended in practice — it exists
# to keep the compound check-then-act atomic, not to arbitrate threads.
_memo: OrderedDict[str, Tuple[float, List[str]]] = OrderedDict()
_MEMO_LOCK = threading.Lock()


class ResolveHostIpsArguments(ArgumentsBase):
    host: str
    """Host to resolve (e.g. ``$.eventMetadata.pdsHost``). Scheme prefixes,
    paths, query/fragment suffixes, ``user@`` prefixes, trailing ``:port``
    suffixes, bracketed IPv6 authorities, trailing dots, and casing are
    tolerated and normalized away."""

    exclude: List[str] = []
    """Glob patterns of hosts to skip entirely (``fnmatch`` semantics,
    case-insensitive), e.g. ``['*.bsky.network']``. Excluded hosts return ``[]``
    with no Redis or DNS I/O."""


class ResolveHostIps(AsyncUDFBase[ResolveHostIpsArguments, List[str]]):
    """Resolve a PDS host to its A + AAAA IP addresses (see module docstring)."""

    # DNS lifetime × both families plus cache round-trips.
    timeout = 15.0

    async def async_execute(
        self,
        execution_context: ExecutionContext,
        arguments: ResolveHostIpsArguments,
    ) -> List[str]:
        host = _normalize_host(arguments.host)
        if not host:
            return []

        if _is_excluded(host, arguments.exclude):
            return []

        # An IP literal resolves to itself with no memo/Redis/DNS I/O. Checked
        # after exclusions so operators can still glob-exclude literal inputs.
        if _is_ip_literal(host):
            return [host]

        memoized = _memo_get(host)
        if memoized is not None:
            return memoized

        cache_key = f'{_CACHE_PREFIX}{host}'
        cached = await async_cache_client.get_str(cache_key)
        if cached:
            # A falsy value means cache miss -- including the Redis-down
            # degradation path where ``get_str`` returns its default. The
            # negative sentinel is non-empty so a negative hit stays
            # distinguishable from a miss.
            ips = [] if cached == _NEGATIVE_MARKER else cached.split(',')
            _memo_put(host, ips)
            return ips

        ips = await _resolve_host_ips(host)
        if ips:
            await async_cache_client.set(cache_key, ','.join(ips), _CACHE_TTL)
        else:
            # Negatively cache the failure under the same key.
            await async_cache_client.set(cache_key, _NEGATIVE_MARKER, _NEGATIVE_TTL)
        _memo_put(host, ips)
        return ips


def _normalize_host(host: str) -> str:
    """Lowercase ``host`` and strip any scheme/path, trailing dot, ``user@``
    prefix, and a trailing ``:port`` suffix.

    Returns ``''`` when no hostname can be extracted (e.g. the input is empty,
    only a scheme like ``'https://'``, or the authority is malformed enough
    that URL parsing raises).
    """
    normalized = (host or '').strip().lower()
    if _SCHEME_PATTERN.match(normalized):
        try:
            normalized = urlparse(normalized).hostname or ''
        except ValueError:
            # Malformed authority (e.g. an unclosed ``[`` bracket or an NFKC-
            # confusable character): treat as unparseable input rather than
            # letting a parsing error escape the UDF's fail-open contract.
            return ''
    else:
        # Strip the path/query/fragment first: an ``@`` inside any of them
        # must not be mistaken for userinfo
        # (``evil.example/path@safe.example``). These characters can only
        # start a path/query/fragment in scheme-less input; bare IPv6 literals
        # never contain one, so this cannot corrupt them.
        normalized = re.split(r'[/?#]', normalized, maxsplit=1)[0]
        if '@' in normalized:
            normalized = normalized.rsplit('@', 1)[-1]
        # Bracketed IPv6 authority (the scheme-less form of
        # ``https://[::1]:443``): unwrap ``[addr]`` or ``[addr]:port`` when the
        # bracketed text is a valid IP literal.
        bracketed = re.fullmatch(r'\[([^\]]+)\](?::\d+)?', normalized)
        if bracketed and _is_ip_literal(bracketed.group(1)):
            normalized = bracketed.group(1)
        # urlparse would mangle a bare (unbracketed) IPv6 literal by splitting
        # at the first colon, so the ``:port`` suffix is only stripped when the
        # host is not an IP literal.
        if not _is_ip_literal(normalized):
            normalized = re.sub(r':\d+$', '', normalized)
    if normalized.endswith('.'):
        normalized = normalized[:-1]
    return normalized


def _is_ip_literal(host: str) -> bool:
    """Whether ``host`` is already an IP address (IPv4, IPv6, or scoped)."""
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


async def _resolve_host_ips(host: str) -> List[str]:
    """Resolve ``host`` to its sorted, deduplicated A + AAAA addresses.

    Both families share a single ``_DNS_LIFETIME_SECONDS`` budget: each query
    runs under ``asyncio.wait_for`` against the remaining deadline (never less
    than one short attempt), so a slow A lookup cannot stretch the worst case
    to two full timeouts. Per-family failures (NXDOMAIN, no-answer, timeout,
    SERVFAIL — classified via the mapping table above) are non-fatal and
    surface as an empty list, not an exception, so the caller can branch on
    emptiness to drive negative caching.
    """
    ips: Set[str] = set()
    deadline = _now() + _DNS_LIFETIME_SECONDS
    for rdtype in ('A', 'AAAA'):
        remaining = max(deadline - _now(), _DNS_MIN_ATTEMPT_SECONDS)
        try:
            answers = await asyncio.wait_for(_get_resolver().query(host, rdtype), timeout=remaining)
            ips.update(str(r.host) for r in answers)
        except Exception as e:
            # Expected families (missing record, nonexistent host, timeout,
            # servfail) stay silent per-classification; anything else logs.
            kind = _classify_ares_error(e)
            if kind == 'other':
                logger.warning(f'DNS resolution failed for {host} ({rdtype}): {e}')
    return sorted(ips)


def _is_excluded(host: str, exclude: List[str]) -> bool:
    """Case-insensitive glob match of ``host`` against ``exclude`` patterns.

    ``fnmatchcase`` is deliberate: ``host`` is already lowercased by
    normalization and patterns are lowercased here, so matching is deterministic
    across platforms (plain ``fnmatch`` applies an OS-dependent case
    normalization). ``*`` spans dots, so ``*.bsky.network`` also covers
    ``*.host.bsky.network``.
    """
    return any(fnmatchcase(host, pattern.lower()) for pattern in exclude)


def _memo_get(host: str) -> Optional[List[str]]:
    """Return a copy of the memoized IPs for ``host``, or ``None`` on miss/expiry."""
    with _MEMO_LOCK:
        entry = _memo.get(host)
        if entry is None:
            return None
        expiry, ips = entry
        if _now() >= expiry:
            _memo.pop(host, None)
            return None
        # Copy on read so a downstream mutation of the returned list cannot
        # corrupt memoized state.
        return list(ips)


def _memo_put(host: str, ips: List[str]) -> None:
    """Memoize ``ips`` for ``host`` (including empty results) for 5 minutes.

    Keeps the memo bounded: when the size cap is hit, expired entries are
    dropped first and then the oldest insertions. The whole evict-then-insert
    sequence runs under ``_MEMO_LOCK`` so a concurrent expiry-pop from another
    executor thread cannot interleave with eviction.
    """
    with _MEMO_LOCK:
        # A refresh must move the entry to the end of the dict: insertion
        # order is the expiry order that ``_memo_evict`` relies on.
        _memo.pop(host, None)
        if len(_memo) >= _MEMO_MAX_ENTRIES:
            _memo_evict()
        # Copy on write, for the same reason as the copy in ``_memo_get``.
        _memo[host] = (_now() + _MEMO_TTL, list(ips))


def _memo_evict() -> None:
    """Drop expired entries, then the oldest insertions, to respect the cap.

    Caller must hold ``_MEMO_LOCK``. ``_now`` is monotonic and every expiry is
    ``_now() + _MEMO_TTL`` at insertion, so dict insertion order is expiry
    order: expired entries are a prefix of the dict, so both passes walk from
    the front and no full-memo scan is needed.
    """
    while _memo:
        host = next(iter(_memo))
        if _now() < _memo[host][0]:
            break
        del _memo[host]
    while len(_memo) >= _MEMO_MAX_ENTRIES:
        _memo.pop(next(iter(_memo)))
