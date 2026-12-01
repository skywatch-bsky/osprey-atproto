"""Standard.site publication verification UDF.

Establishes whether a `site.standard.publication` record is properly verified
per the standard.site verification spec:

- Publication: `https://{domain}/.well-known/site.standard.publication{path}`
  must return the publication record's AT-URI as plain text (body trimmed,
  compared for exact equality). Response content-type is never checked (the
  real standard.site endpoint serves `application/octet-stream`).

Documents (`site.standard.document`) are not verified by a link-tag check —
that remains unimplemented. Instead, `VerifyDocumentPublication` gates a
document on its publication's verification state: a Redis mapping
(`stdverify:pub:{at_uri}`, written by `VerifyStandardPublication`) points
from the publication at-uri to its well-known endpoint, and the endpoint
body (Redis-first, live fetch only on cache miss) is compared against the
publication's at-uri. A publication the evaluator has never seen reads as
'unknown-publication'; only 'verified' gates moderation on.

Verification fetches arbitrary, record-controlled URLs, so every outbound hop
(the well-known endpoint and each redirect hop) goes through
`_guarded_fetch`, which refuses non-http(s) schemes, userinfo-bearing URLs,
and hosts resolving to non-global addresses before any connection is made,
then pins the connection to the pre-validated addresses. Redirects are
followed manually (never via `allow_redirects=True`) so every hop passes the
guard.

Caching stores raw fetched values (never final status) so the comparison
always recomputes against the current record's AT-URI. `''` from
`cache_client.get_str` is an unambiguous miss sentinel: empty fetched values
are never written to value keys, and HTTP failures write only to the `*err:`
marker keys. This makes the design fail-safe when Redis is down (reads miss,
values refetch; no false 'verified'). The `stdverify:pub:` mapping holds a
URL pointer, not a trust decision, so it is written on every well-formed
publication evaluation regardless of fetch outcome.
"""

import asyncio
import ipaddress
import re
import socket
from dataclasses import dataclass
from typing import Optional, Tuple
from urllib.parse import urljoin, urlparse

import aiohttp
from aiohttp.abc import AbstractResolver
from idna import IDNAError as _IdnaError
from idna import encode as _idna_encode
from osprey.async_worker.adaptor.interfaces import AsyncUDFBase
from osprey.engine.executor.execution_context import ExecutionContext
from osprey.engine.udf.arguments import ArgumentsBase
from osprey.worker.lib.osprey_shared.logging import get_logger
from udfs.cache import DAY, HOUR, async_cache_client

logger = get_logger('standard_verify')

_WELL_KNOWN_PREFIX = '/.well-known/site.standard.publication'

_HEADERS = {
    'User-Agent': 'Mozilla/5.0 (compatible; SkyWatch/1.0; +https://github.com/skywatch-bsky/skywatch-automod)',
    # The verification body is a plain-text AT-URI; requesting identity keeps
    # urllib3 from transparently decompressing an attacker-chosen encoding
    # into memory before our size cap applies.
    'Accept-Encoding': 'identity',
}

# Longer than resolve_urls' 3s: verification hits arbitrary publication sites
# rather than known shortener domains.
_TIMEOUT = 5
# Wall-clock budget for a whole fetch (hops + body read). The per-request
# timeout only bounds socket inactivity, so a slow-drip endpoint could
# otherwise hold a fetch open indefinitely; the deadline is checked
# cooperatively at hop boundaries and between body-read chunks.
_TOTAL_TIMEOUT = 20
_MAX_HOPS = 3
_MAX_BODY_BYTES = 64 * 1024
_READ_CHUNK = 8 * 1024

_CACHE_TTL = DAY
_ERROR_CACHE_TTL = HOUR

_WK_CACHE_PREFIX = 'stdverify:wk:'
_WK_ERR_CACHE_PREFIX = 'stdverify:wkerr:'

# Publication at-uri -> well-known endpoint URL, written by
# VerifyStandardPublication and read by VerifyDocumentPublication. A URL
# pointer, not a trust decision: the verified/mismatch status is always
# recomputed from the raw well-known body, so the pointer may outlive the
# 24h trust TTL.
_PUB_MAP_CACHE_PREFIX = 'stdverify:pub:'
_PUB_MAP_CACHE_TTL = 30 * DAY

_CGNAT_NET = ipaddress.ip_network('100.64.0.0/10')

# did:method:id — both method and method-specific id must be non-empty; the
# id allows ':' segments and strictly percent-encoded bytes (did-core
# grammar, simplified).
_DID_PATTERN = re.compile(r'^did:[a-z0-9]+:(?:[:A-Za-z0-9._-]|%[0-9A-Fa-f]{2})+$')

# Fetch outcome kinds (raw fetch layer; distinct from the public status
# taxonomy below).
FETCH_OK = 'ok'
FETCH_MISSING = 'missing'  # definitive 404 / endpoint absent
FETCH_ERROR = 'error'  # network, timeout, HTTP error, guard refusal

# Public status taxonomy. Only 'verified' gates moderation on.
STATUS_VERIFIED = 'verified'
STATUS_MISMATCH = 'mismatch'
STATUS_MISSING = 'missing'
STATUS_FETCH_ERROR = 'fetch-error'
STATUS_INVALID_URL = 'invalid-url'
# VerifyDocumentPublication only: the publication at-uri has no endpoint
# mapping (the evaluator never processed the publication record, or Redis
# was down). Fail-safe direction: gates moderation off.
STATUS_UNKNOWN_PUBLICATION = 'unknown-publication'


# ---------------------------------------------------------------------------
# Pure helpers (Functional Core)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FetchResult:
    outcome: str
    body: str = ''


def _netloc_of(parsed) -> Optional[str]:
    host = (parsed.hostname or '').lower()
    if not host:
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    if ':' in host:
        # IPv6 literals need brackets inside an authority.
        host = f'[{host}]'
    if port is not None:
        return f'{host}:{port}'
    return host


def split_publication_url(url: str) -> Optional[Tuple[str, str]]:
    """Normalize a publication url to (origin, path).

    Forces https (http is upgraded), lowercases scheme/host, and trims
    trailing slashes from the path. Returns None for empty or malformed urls.
    """
    if not url:
        return None
    url = url.strip()
    if not url:
        return None
    if '://' not in url:
        url = 'https://' + url
    try:
        parsed = urlparse(url)
    except ValueError:
        return None
    scheme = (parsed.scheme or '').lower()
    if scheme == 'http':
        scheme = 'https'
    if scheme != 'https':
        return None
    netloc = _netloc_of(parsed)
    if netloc is None:
        return None
    path = (parsed.path or '').rstrip('/')
    return (f'https://{netloc}', path)


def publication_wellknown_url(url: str) -> Optional[str]:
    """Compute the publication's .well-known verification endpoint URL."""
    parts = split_publication_url(url)
    if parts is None:
        return None
    origin, path = parts
    return f'{origin}{_WELL_KNOWN_PREFIX}{path}'


def parse_at_uri(at_uri: str) -> Optional[Tuple[str, str, str]]:
    """Parse `at://did/collection/rkey` into (did, collection, rkey).

    Strict: exactly three non-empty slash-separated segments with no query or
    fragment, and the authority must be a DID. Returns None otherwise.
    """
    if not at_uri:
        return None
    uri = at_uri.strip()
    if not uri.startswith('at://'):
        return None
    if '?' in uri or '#' in uri:
        return None
    parts = uri[len('at://') :].split('/')
    if len(parts) != 3 or not all(parts):
        return None
    did, collection, rkey = parts
    if not _DID_PATTERN.match(did):
        return None
    return (did, collection, rkey)


def compare_status(expected_at_uri: str, fetched: Optional[str], fetch_outcome: str) -> str:
    """Compute the public status from a raw fetch outcome.

    - fetch error -> 'fetch-error'
    - definitive absence (404) -> 'missing'
    - fetched value present -> exact match against the record's AT-URI
    """
    if fetch_outcome == FETCH_ERROR:
        return STATUS_FETCH_ERROR
    if fetch_outcome == FETCH_MISSING:
        return STATUS_MISSING
    if fetched is None:
        return STATUS_MISSING
    return STATUS_VERIFIED if fetched.strip() == expected_at_uri else STATUS_MISMATCH


# ---------------------------------------------------------------------------
# SSRF guard + DNS connection pinning
# ---------------------------------------------------------------------------


def _address_is_global(ip_str: str) -> bool:
    """True only for globally routable addresses (blocks every internal range)."""
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    return not (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_unspecified
        or not ip.is_global
        or (ip.version == 4 and ip in _CGNAT_NET)
    )


def _canonical_host(hostname: str) -> Optional[str]:
    """Canonicalize a hostname to the ASCII form requests/urllib3 resolve.

    Requests normalizes Unicode IDN hostnames to punycode (via the idna
    package, uts46=True) before urllib3 resolves them, so the preflight
    validation and the connection pin must both be keyed by that canonical
    form — otherwise the pin lookup misses and falls through to a fresh,
    unpinned DNS resolution. IP literals pass through unchanged.
    """
    if not hostname:
        return None
    try:
        ipaddress.ip_address(hostname)
        return hostname
    except ValueError:
        pass
    try:
        return _idna_encode(hostname, uts46=True).decode('ascii')
    except _IdnaError, UnicodeError:
        return None


async def _resolve_host(hostname: str) -> Optional[list]:
    """Resolve a hostname, returning the addr_infos only if every address is global.

    Resolves with SOCK_STREAM via ``loop.getaddrinfo`` (which runs on the
    loop's default executor), matching what the connection code asks for, so
    pinned answers satisfy the same filtering contract.
    """
    if not hostname:
        return None
    loop = asyncio.get_running_loop()
    try:
        addr_infos = await loop.getaddrinfo(hostname, None, type=socket.SOCK_STREAM)
    except socket.gaierror, OSError, UnicodeError:
        return None
    if not addr_infos:
        return None
    for info in addr_infos:
        try:
            if not _address_is_global(info[4][0]):
                return None
        except ValueError, IndexError:
            return None
    return addr_infos


async def _is_safe_host(hostname: str) -> bool:
    """Refuse hosts that resolve (wholly or partly) to non-global addresses."""
    return await _resolve_host(_canonical_host(hostname) or '') is not None


async def _resolve_checked_url(url: str) -> Optional[Tuple[str, str, list]]:
    """Validate a URL and resolve its host for connection pinning.

    Returns (url, canonical_hostname, validated_addr_infos) or None if the
    URL must not be fetched (bad scheme, userinfo, unresolvable, or
    non-global addresses). The hostname is canonicalized to the exact ASCII
    (IDNA) form the connection will resolve, and the returned addr_infos are
    the ONLY addresses the subsequent connection may use — see
    ``_PinnedResolver``.
    """
    try:
        parsed = urlparse(url)
    except ValueError:
        return None
    if parsed.scheme not in ('http', 'https'):
        return None
    if parsed.username or parsed.password:
        return None
    hostname = _canonical_host(parsed.hostname)
    if not hostname:
        return None
    addr_infos = await _resolve_host(hostname)
    if addr_infos is None:
        return None
    return (url, hostname, addr_infos)


async def _check_url(url: str) -> Optional[str]:
    """Validate a URL before fetching. Returns the URL if safe, else None."""
    checked = await _resolve_checked_url(url)
    return url if checked is not None else None


# Connection pinning: aiohttp would re-resolve the hostname at connect time,
# reopening the classic DNS-rebinding TOCTOU (the preflight above sees a
# global IP; the connect-time lookup returns an internal one). We close it by
# giving each fetch's TCPConnector a resolver that answers lookups of the
# just-validated hostname with exactly the validated addr_infos (ports
# rewritten) and refuses every other name.
def _rewrite_ports(addr_infos: list, port) -> list:
    """Copy addr_infos with each sockaddr's port replaced (getaddrinfo(None) yields port 0)."""
    rewritten = []
    for af, socktype, proto, canonname, sockaddr in addr_infos:
        if af == socket.AF_INET6:
            rewritten.append((af, socktype, proto, canonname, (sockaddr[0], port or 0, sockaddr[2], sockaddr[3])))
        else:
            rewritten.append((af, socktype, proto, canonname, (sockaddr[0], port or 0)))
    return rewritten


class _PinnedResolver(AbstractResolver):
    """Answer only the pinned hostname; refuse everything else."""

    def __init__(self, hostname: str, addr_infos: list):
        self._hostname = hostname
        self._addr_infos = addr_infos

    async def resolve(self, host: str, port: int = 0, family: int = 0) -> list[dict]:
        """Return aiohttp ``ResolveResult`` records for the pinned hostname.

        aiohttp's connector consumes these via ``hinfo['host']``/``hinfo['port']``
        (dict access) — raw ``getaddrinfo`` tuples break every hostname fetch.
        """
        if host != self._hostname:
            raise socket.gaierror(socket.EAI_NONAME, 'no pinned address matches the request')
        infos = [info for info in self._addr_infos if family in (0, socket.AF_UNSPEC, info[0])]
        if not infos:
            raise socket.gaierror(socket.EAI_NONAME, 'no pinned address matches the request')
        results = []
        for af, _socktype, proto, _canonname, sockaddr in infos:
            host_addr = sockaddr[0]
            results.append(
                {
                    'hostname': host,
                    'host': host_addr,
                    'port': port,
                    'family': af,
                    'proto': proto,
                    'flags': socket.AI_NUMERICHOST,
                }
            )
        return results

    async def close(self) -> None:
        return None


# ---------------------------------------------------------------------------
# Guarded fetch shell (Imperative Shell)
# ---------------------------------------------------------------------------


async def _guarded_fetch_inner(url: str, max_hops: int) -> FetchResult:
    current = url
    # Anti-downgrade: the verification endpoint URL is https-forced by
    # construction, and a fetch that starts over https must never follow a
    # redirect to plaintext http — an on-path attacker on the insecure hop
    # could forge the body and manufacture 'verified'.
    initial_scheme = urlparse(url).scheme.lower()
    deadline = asyncio.get_running_loop().time() + _TOTAL_TIMEOUT
    for _ in range(max_hops + 1):
        if asyncio.get_running_loop().time() > deadline:
            logger.warning(f'Fetch deadline exceeded before hop: {url}')
            return FetchResult(outcome=FETCH_ERROR)
        checked = await _resolve_checked_url(current)
        if checked is None:
            logger.warning(f'SSRF guard refused fetch: {url}')
            return FetchResult(outcome=FETCH_ERROR)
        safe_url, hostname, addr_infos = checked
        try:
            # Connect only to the pre-validated addresses (anti-rebinding),
            # ignoring environment proxy configuration. A per-fetch session
            # with a pinned resolver replaces the thread-local getaddrinfo
            # monkey-patch of the previous runtime.
            connector = aiohttp.TCPConnector(resolver=_PinnedResolver(hostname, addr_infos))
            async with aiohttp.ClientSession(
                connector=connector,
                trust_env=False,
                # Accept-Encoding: identity is only a request — a hostile
                # server can still send gzip; auto_decompress would inflate
                # it into memory before the 64 KiB cap applies.
                auto_decompress=False,
                timeout=aiohttp.ClientTimeout(total=_TIMEOUT),
                headers=_HEADERS,
            ) as session:
                async with session.get(safe_url, allow_redirects=False) as resp:
                    if resp.status == 404:
                        return FetchResult(outcome=FETCH_MISSING)
                    if 300 <= resp.status < 400:
                        location = resp.headers.get('Location')
                        if not location:
                            logger.warning(f'Redirect without Location: {current}')
                            return FetchResult(outcome=FETCH_ERROR)
                        current = urljoin(current, location)
                        next_scheme = urlparse(current).scheme.lower()
                        if next_scheme != 'https' and initial_scheme == 'https':
                            logger.warning(f'Refused scheme-downgrade redirect to {current}')
                            return FetchResult(outcome=FETCH_ERROR)
                        continue
                    if not 200 <= resp.status < 300:
                        logger.warning(f'HTTP {resp.status} fetching {current}')
                        return FetchResult(outcome=FETCH_ERROR)
                    # Read raw (undecoded) bytes so an attacker-chosen
                    # Content-Encoding cannot be decompressed into memory
                    # before the cap applies; we request identity and never
                    # decode, so a compressed body simply fails to match. Read
                    # at most one byte beyond the cap so an oversized body is
                    # detected rather than silently truncated: a truncated
                    # prefix that happens to match the AT-URI must never read
                    # as verified.
                    buf = b''
                    while True:
                        chunk = await resp.content.read(_READ_CHUNK)
                        if not chunk:
                            break
                        remaining = (_MAX_BODY_BYTES + 1) - len(buf)
                        buf += chunk[:remaining]
                        if len(buf) > _MAX_BODY_BYTES:
                            break
                        if asyncio.get_running_loop().time() > deadline:
                            logger.warning(f'Fetch deadline exceeded reading body: {url}')
                            return FetchResult(outcome=FETCH_ERROR)
                    if len(buf) > _MAX_BODY_BYTES:
                        logger.warning(f'Body exceeded {_MAX_BODY_BYTES} bytes: {url}')
                        return FetchResult(outcome=FETCH_ERROR)
                    return FetchResult(
                        outcome=FETCH_OK,
                        body=buf[:_MAX_BODY_BYTES].decode('utf-8', errors='replace'),
                    )
        except asyncio.CancelledError:
            raise
        except Exception as e:
            # aiohttp.ClientError, OSError, guard refusals — all FETCH_ERROR.
            logger.warning(f'Fetch failed for {current}: {e}')
            return FetchResult(outcome=FETCH_ERROR)
    logger.warning(f'Too many redirects fetching {url}')
    return FetchResult(outcome=FETCH_ERROR)


async def _guarded_fetch(url: str, max_hops: int = _MAX_HOPS) -> FetchResult:
    """GET a URL without ever letting the client follow a redirect itself.

    Every hop (the initial URL and each redirect target) passes the guard and
    pins DNS to the validated addresses via a per-fetch ``TCPConnector``. A
    dedicated session with ``trust_env=False`` keeps environment proxies from
    redirecting the connection (a proxy would resolve the hostname itself,
    bypassing the pin). The whole fetch is bounded by the cancellable
    ``asyncio.timeout`` below plus the cooperative monotonic deadline checks
    inside (hop boundaries and per-chunk body reads); the per-request socket
    timeout only bounds inactivity. At most 64 KB of the (final) body is
    read. 404 maps to FETCH_MISSING; network/timeout/guard failures and other
    non-2xx statuses map to FETCH_ERROR.
    """
    try:
        async with asyncio.timeout(_TOTAL_TIMEOUT):
            return await _guarded_fetch_inner(url, max_hops)
    except TimeoutError, asyncio.TimeoutError:
        logger.warning(f'Fetch deadline exceeded (cancellable timeout): {url}')
        return FetchResult(outcome=FETCH_ERROR)


async def _get_wellknown_body(endpoint_url: str) -> Tuple[str, Optional[str]]:
    """Fetch the well-known endpoint body (cached, raw value).

    Value keys hold raw fetched values; the error marker records the outcome
    kind so a cached 404 replays as 'missing' rather than degrading to
    'fetch-error'. Empty bodies are never cached ('' is the miss sentinel).
    """
    value_key = _WK_CACHE_PREFIX + endpoint_url
    err_key = _WK_ERR_CACHE_PREFIX + endpoint_url
    cached = await async_cache_client.get_str(value_key)
    if cached:
        return (FETCH_OK, cached)
    marker = await async_cache_client.get_str(err_key)
    if marker == FETCH_MISSING:
        return (FETCH_MISSING, None)
    if marker:
        return (FETCH_ERROR, None)
    result = await _guarded_fetch(endpoint_url)
    if result.outcome != FETCH_OK:
        await async_cache_client.set(err_key, result.outcome, _ERROR_CACHE_TTL)
        return (result.outcome, None)
    body = result.body.strip()
    if body:
        await async_cache_client.set(value_key, body, _CACHE_TTL)
    return (FETCH_OK, body)


# ---------------------------------------------------------------------------
# UDF
# ---------------------------------------------------------------------------


class VerifyStandardPublicationArguments(ArgumentsBase):
    at_uri: str
    url: Optional[str]
    """Publication https url. Optional so a record omitting `url` evaluates to
    'invalid-url' instead of skipping the expression tree (JsonData gotcha)."""


class VerifyStandardPublication(AsyncUDFBase[VerifyStandardPublicationArguments, str]):
    """Verify a site.standard.publication record via its .well-known endpoint."""

    # 20 s whole-fetch budget plus margin.
    timeout = 25.0

    async def async_execute(
        self,
        execution_context: ExecutionContext,
        arguments: VerifyStandardPublicationArguments,
    ) -> str:
        at_uri = (arguments.at_uri or '').strip()
        endpoint = publication_wellknown_url(arguments.url or '')
        if not at_uri or parse_at_uri(at_uri) is None or endpoint is None:
            return STATUS_INVALID_URL
        # Publish the at-uri -> endpoint mapping for VerifyDocumentPublication.
        # Written before the fetch so it lands even when the fetch errors.
        await async_cache_client.set(_PUB_MAP_CACHE_PREFIX + at_uri, endpoint, _PUB_MAP_CACHE_TTL)
        outcome, body = await _get_wellknown_body(endpoint)
        return compare_status(at_uri, body, outcome)


class VerifyDocumentPublicationArguments(ArgumentsBase):
    site: Optional[str]
    """The document record's `site` field: the publication's at:// URI.
    Optional so a record omitting `site` evaluates verification (to
    'invalid-url') instead of skipping the expression tree (JsonData gotcha)."""


class VerifyDocumentPublication(AsyncUDFBase[VerifyDocumentPublicationArguments, str]):
    """Gate a site.standard.document on its publication's verification state.

    Resolves the document's `site` (the publication's at:// URI) to the
    publication's well-known endpoint via the Redis mapping written by
    `VerifyStandardPublication`, then checks the endpoint body
    (Redis-first; live fetch only on cache miss) against the publication's
    at-uri. 'unknown-publication' (never-seen publication, or Redis down)
    gates moderation off like every non-'verified' status.
    """

    # Same budget as VerifyStandardPublication (shared body cache).
    timeout = 25.0

    async def async_execute(
        self,
        execution_context: ExecutionContext,
        arguments: VerifyDocumentPublicationArguments,
    ) -> str:
        site = (arguments.site or '').strip()
        if not site or parse_at_uri(site) is None:
            return STATUS_INVALID_URL
        endpoint = await async_cache_client.get_str(_PUB_MAP_CACHE_PREFIX + site)
        if not endpoint:
            return STATUS_UNKNOWN_PUBLICATION
        outcome, body = await _get_wellknown_body(endpoint)
        return compare_status(site, body, outcome)


__all__ = [
    'FETCH_ERROR',
    'FETCH_MISSING',
    'FETCH_OK',
    'STATUS_FETCH_ERROR',
    'STATUS_INVALID_URL',
    'STATUS_MISMATCH',
    'STATUS_MISSING',
    'STATUS_UNKNOWN_PUBLICATION',
    'STATUS_VERIFIED',
    'FetchResult',
    'VerifyDocumentPublication',
    'VerifyDocumentPublicationArguments',
    'VerifyStandardPublication',
    'VerifyStandardPublicationArguments',
    'compare_status',
    'parse_at_uri',
    'publication_wellknown_url',
    'split_publication_url',
]
