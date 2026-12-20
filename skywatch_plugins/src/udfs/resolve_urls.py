import asyncio
from typing import List, Set
from urllib.parse import urlparse, urlunparse

import aiohttp
from osprey.async_worker.adaptor.interfaces import AsyncUDFBase
from osprey.engine.executor.execution_context import ExecutionContext
from osprey.engine.udf.arguments import ArgumentsBase
from osprey.worker.lib.osprey_shared.logging import get_logger
from shared.async_http import get_shared_session
from udfs.cache import DAY, async_cache_client
from udfs.list import list_cache

logger = get_logger('resolve_urls')

_HEADERS = {
    'User-Agent': 'Mozilla/5.0 (compatible; SkyWatch/1.0; +https://github.com/skywatch-bsky/skywatch-automod)',
}

_TIMEOUT = 3
_CACHE_TTL = 3 * DAY
_CACHE_PREFIX = 'resolved-url:'


class ResolveShortenedUrlsArguments(ArgumentsBase):
    urls: List[str]
    """URLs to resolve. The output preserves the input order and duplicates."""

    list: str
    """Name of the YAML list file containing shortener domains (e.g. 'url_shorteners')"""


class ResolveShortenedUrls(AsyncUDFBase[ResolveShortenedUrlsArguments, List[str]]):
    # Each HTTP request (HEAD, then a GET fallback) gets the 3 s budget. The
    # 30 s class timeout bounds the whole UDF across all input URLs.
    timeout = 30.0

    async def async_execute(
        self,
        execution_context: ExecutionContext,
        arguments: ResolveShortenedUrlsArguments,
    ) -> List[str]:
        shortener_domains = list_cache.get_list(arguments.list, case_sensitive=False)
        resolved = []
        # Sequential awaits preserve the positional-output contract: output
        # position i corresponds to input url i.
        for url in arguments.urls:
            resolved.append(await _resolve_url(url, shortener_domains))
        return resolved


def _ensure_scheme(url: str) -> str:
    if not url.startswith('http://') and not url.startswith('https://'):
        return 'https://' + url
    return url


async def _resolve_url(url: str, shortener_domains: Set[str]) -> str:
    url = _ensure_scheme(url)
    if not _is_shortener(url, shortener_domains):
        return url

    cache_key = f'{_CACHE_PREFIX}{_normalize_url_for_cache(url)}'
    cached = await async_cache_client.get_str(cache_key)
    if cached:
        return cached

    resolved = await _resolve_url_http(url)

    if resolved != url:
        await async_cache_client.set(cache_key, resolved, _CACHE_TTL)

    return resolved


async def _resolve_url_http(url: str) -> str:
    # Try HEAD first (faster, less bandwidth); aiohttp follows redirects by
    # default and ``resp.url`` is the final URL after them.
    session = await get_shared_session()
    try:
        async with session.head(url, timeout=aiohttp.ClientTimeout(total=_TIMEOUT), headers=_HEADERS) as resp:
            return str(resp.url)
    except Exception:
        pass

    # Some services block HEAD requests, try GET as fallback
    try:
        logger.debug(f'HEAD request failed for {url}, trying GET')
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=_TIMEOUT), headers=_HEADERS) as resp:
            return str(resp.url)
    except asyncio.TimeoutError:
        logger.warning(f'Timeout resolving URL: {url}')
    except Exception as e:
        logger.warning(f'Failed to resolve URL {url}: {e}')

    return url


def _normalize_url_for_cache(url: str) -> str:
    """Normalize URL for cache keying: lowercase scheme and host, preserve path case."""
    try:
        parsed = urlparse(url)
        return urlunparse(
            (
                parsed.scheme.lower(),
                parsed.netloc.lower(),
                parsed.path,
                parsed.params,
                parsed.query,
                parsed.fragment,
            )
        )
    except Exception:
        return url


def _is_shortener(url: str, shortener_domains: Set[str]) -> bool:
    try:
        hostname = urlparse(url).hostname
        if not hostname:
            return False
        hostname = hostname.lower()
        if hostname.startswith('www.'):
            hostname = hostname[4:]
        return hostname in shortener_domains
    except Exception:
        return False
