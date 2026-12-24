# pattern: Functional Core
import re
from typing import TYPE_CHECKING
from urllib.parse import urlparse

from osprey.engine.udf.arguments import ArgumentsBase
from osprey.engine.udf.base import UDFBase
from osprey.worker.lib.osprey_shared.logging import get_logger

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


class ExtractUrls(UDFBase[StringArgumentsBase, list[str]]):
    def execute(self, execution_context: ExecutionContext, arguments: StringArgumentsBase) -> list[str]:
        return extract_str_urls(arguments.s)


class ExtractDomains(UDFBase[StringArgumentsBase, list[str]]):
    def execute(self, execution_context: ExecutionContext, arguments: StringArgumentsBase) -> list[str]:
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
