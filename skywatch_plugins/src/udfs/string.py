# pattern: Functional Core
import re
from typing import TYPE_CHECKING
from urllib.parse import urlparse, urlsplit

from osprey.engine.udf.arguments import ArgumentsBase
from osprey.engine.udf.base import UDFBase
from osprey.worker.lib.osprey_shared.logging import get_logger
from udfs.host import canonical_host, has_control_or_non_ascii_whitespace

if TYPE_CHECKING:
    from osprey.engine.executor.execution_context import ExecutionContext

logger = get_logger('text')

URL_PATTERN = r"""
    (?:https?://)?                                # Optional http:// or https://
    (?:www\.)?                                    # Optional www.
    (?:                                           # Domain name patterns:
        [a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?\.  # Subdomain or domain
    )+
    [a-zA-Z]{2,}                                 # TLD
    (?:[:/][^\s]*)?                              # Optional path/query
"""

EMOJI_PATTERN = re.compile(
    '['
    '\U0001f600-\U0001f64f'  # emoticons
    '\U0001f300-\U0001f5ff'  # symbols & pictographs
    '\U0001f680-\U0001f6ff'  # transport & map symbols
    '\U0001f1e0-\U0001f1ff'  # flags (iOS)
    '\U00002702-\U000027b0'  # dingbats
    '\U000024c2-\U0001f251'  # enclosed characters
    '\U0001f900-\U0001f9ff'  # supplemental symbols
    '\U0001fa70-\U0001faff'  # symbols and pictographs extended-a
    ']+',
    flags=re.UNICODE,
)


class StringArgumentsBase(ArgumentsBase):
    s: str


class StringsArgumentsBase(ArgumentsBase):
    list: list[str]


class StringContainsArguments(ArgumentsBase):
    s: str
    phrase: str
    case_sensitive: bool = False
    substrings: bool = False


class StringContains(UDFBase[StringContainsArguments, bool]):
    def execute(self, execution_context: ExecutionContext, arguments: StringContainsArguments) -> bool:
        escaped = re.escape(arguments.phrase)

        pattern = rf'{escaped}' if arguments.substrings else rf'\b{escaped}\b'

        flags = 0 if arguments.case_sensitive else re.IGNORECASE
        regex = re.compile(pattern, flags)

        return bool(regex.search(arguments.s))


class ForceStringArguments(ArgumentsBase):
    """Takes an optional string and returns a string. String value will be <None> if it was None."""

    s: str | None


class ForceString(UDFBase[ForceStringArguments, str]):
    def execute(self, execution_context: ExecutionContext, arguments: ForceStringArguments) -> str:
        if arguments.s is None:
            return '<None>'
        return arguments.s


def extract_str_domains(s: str) -> list[str]:
    potential_urls = re.findall(URL_PATTERN, s, re.VERBOSE | re.IGNORECASE)

    domains: set[str] = set()

    for url in potential_urls:
        url = url.strip()

        if not url.startswith(('http://', 'https://')):
            url = 'http://' + url

        try:
            parsed = urlparse(url)
            domain = str(parsed.netloc)

            if domain.startswith('www.'):
                domain = domain[4:]

            if domain:
                domains.add(domain.lower())
        except Exception as e:
            logger.error(f'Error extracting domains from text: {e}')

    return list(domains)


def extract_str_urls(s: str) -> list[str]:
    potential_urls = re.findall(URL_PATTERN, s, re.VERBOSE | re.IGNORECASE)

    urls: list[str] = []

    for url in potential_urls:
        url = url.strip()

        if not url.startswith(('http://', 'https://')):
            url = 'http://' + url

        urls.append(url)

    return urls


_DEFANGED_SCHEME = re.compile(r'hxx(p|ps)://', re.IGNORECASE)
_SCHEME_PREFIX = re.compile(r'^[a-zA-Z][a-zA-Z0-9+.-]*://')
_ALLOWED_SCHEMES = ('http', 'https')
_AUTHORITY_BOUNDARIES = ('/', '?', '#')


def _replace_defanged_scheme(match: re.Match[str]) -> str:
    return 'htt' + match.group(1) + '://'


def _normalize_defanged_text(s: str) -> str:
    """Rewrite hxxp/hxxps scheme tokens and literal [.] / (.) across free text."""
    s = _DEFANGED_SCHEME.sub(_replace_defanged_scheme, s)
    return s.replace('[.]', '.').replace('(.)', '.')


def _normalize_defanged_url(s: str) -> str:
    """Rewrite defang syntax without touching URL content past the authority.

    The hxxp/hxxps scheme token is replaced only at the start of the input,
    and literal ``[.]`` / ``(.)`` only inside the authority segment, so a
    listed hostname encoded in the path/query/fragment stays non-matching.
    """
    scheme_match = _DEFANGED_SCHEME.match(s)
    if scheme_match:
        s = _replace_defanged_scheme(scheme_match) + s[scheme_match.end() :]

    authority_start = 0
    scheme_prefix = _SCHEME_PREFIX.match(s)
    if scheme_prefix:
        authority_start = scheme_prefix.end()
    elif s.startswith('//'):
        authority_start = 2

    authority_end = len(s)
    for boundary in _AUTHORITY_BOUNDARIES:
        boundary_at = s.find(boundary, authority_start)
        if boundary_at >= 0:
            authority_end = min(authority_end, boundary_at)

    authority = s[authority_start:authority_end].replace('[.]', '.').replace('(.)', '.')
    return s[:authority_start] + authority + s[authority_end:]


def extract_url_hostname(s: str, normalize_defanged: bool) -> list[str]:
    """Parse `s` as one entire URL destination and return its hostname, or [].

    A scheme is supplied only when absent (protocol-relative and scheme-less
    destinations included). Rejection is total: unsupported schemes, backslashes,
    whitespace/control characters, malformed authority or port, and hostnames
    failing strict DNS validation return [] — never a free-text scan of the input.
    Userinfo is never the destination, ports never become part of the host, and
    `www.` is retained.
    """
    if has_control_or_non_ascii_whitespace(s):
        return []
    destination = s.strip()
    if not destination or any(char.isspace() for char in destination):
        return []
    if '\\' in destination:
        return []
    if normalize_defanged:
        destination = _normalize_defanged_url(destination)

    if not _SCHEME_PREFIX.match(destination):
        if destination.startswith('//'):
            destination = 'https:' + destination
        else:
            destination = 'https://' + destination

    try:
        parsed = urlsplit(destination)
    except ValueError:
        return []

    if parsed.scheme.lower() not in _ALLOWED_SCHEMES:
        return []
    try:
        parsed.port
    except ValueError:
        return []

    hostname = parsed.hostname
    if not hostname:
        return []
    canonical = canonical_host(hostname)
    if canonical is None:
        return []
    return [canonical]


class ExtractUrls(UDFBase[StringArgumentsBase, list[str]]):
    def execute(self, execution_context: ExecutionContext, arguments: StringArgumentsBase) -> list[str]:
        return extract_str_urls(arguments.s)


class ExtractDomainsArguments(StringArgumentsBase):
    s: str

    input_is_url: bool = False
    """Treat `s` as one entire URL destination and extract only its hostname, instead of scanning free text"""

    normalize_defanged: bool = False
    """Normalize hxxp/hxxps scheme tokens and literal [.] / (.) to their real forms before extraction"""


class ExtractDomains(UDFBase[ExtractDomainsArguments, list[str]]):
    def execute(
        self, execution_context: ExecutionContext, arguments: ExtractDomainsArguments
    ) -> list[str]:
        if arguments.input_is_url:
            return extract_url_hostname(arguments.s, arguments.normalize_defanged)
        if arguments.normalize_defanged:
            return extract_str_domains(_normalize_defanged_text(arguments.s))
        return extract_str_domains(arguments.s)


class ExtractListDomains(UDFBase[StringsArgumentsBase, list[str]]):
    def execute(self, execution_context: ExecutionContext, arguments: StringsArgumentsBase) -> list[str]:
        domains: set[str] = set()
        for s in arguments.list:
            str_domains = extract_str_domains(s)
            for domain in str_domains:
                domains.add(domain)
        return list(domains)


class ExtractEmoji(UDFBase[StringArgumentsBase, list[str]]):
    def execute(self, execution_context: ExecutionContext, arguments: StringArgumentsBase) -> list[str]:
        return EMOJI_PATTERN.findall(arguments.s)


class SubstrCountArguments(StringArgumentsBase):
    substr: str


class SubstrCount(UDFBase[SubstrCountArguments, int]):
    def execute(self, execution_context: ExecutionContext, arguments: SubstrCountArguments) -> int:
        return arguments.s.count(arguments.substr)
