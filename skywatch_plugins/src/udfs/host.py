# pattern: Functional Core
"""Strict bare-DNS-hostname validation and whole-label host-list matching.

Rule authors feed URL-derived hosts (``ExtractDomains`` with ``input_is_url``)
or bare hostnames into ``ListContainsHost``; this module decides what counts
as a hostname and how a list entry matches one. Matching is by complete DNS
labels only — never substrings — so ``notjoyjak.st`` and
``joyjak.st.evil.invalid`` never match a ``joyjak.st`` entry.
"""

import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable

_LABEL_PATTERN = re.compile(r'^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$')
_MAX_HOST_LENGTH = 253


def has_control_or_non_ascii_whitespace(value: str) -> bool:
    """True when `value` holds a control character or whitespace beyond plain ASCII.

    Covers C0, DEL, the whole C1 range (U+0080-U+009F - NEL U+0085 is Unicode
    whitespace that trimming would silently erase), and every non-ASCII
    whitespace such as NBSP or U+2028. Plain ASCII space is the only
    surrounding whitespace callers may trim away.
    """
    for char in value:
        if char <= '\x1f' or '\x7f' <= char <= '\x9f':
            return True
        if char.isspace() and char != ' ':
            return True
    return False


def canonical_host(value: object) -> str | None:
    """Return the canonical lowercase bare hostname, or None when invalid.

    Accepts a bare ASCII DNS hostname (punycode labels are ordinary ASCII),
    normalizing ASCII case and one terminal root dot, trimming surrounding
    whitespace. Rejects IP literals (including dotted-quad IPv4), URLs,
    ports, userinfo, single-label names, wildcard and defang entries, regex
    syntax, whitespace and control characters, and any non-string value.
    """
    if not isinstance(value, str):
        return None
    if has_control_or_non_ascii_whitespace(value):
        return None
    host = value.strip()
    if not host:
        return None
    host = host.lower()
    if host.endswith('.'):
        host = host[:-1]
        if not host:
            return None
    if len(host) > _MAX_HOST_LENGTH:
        return None
    labels = host.split('.')
    if len(labels) < 2:
        return None
    if len(labels) == 4 and all(label.isdigit() for label in labels):
        return None
    if not all(_LABEL_PATTERN.match(label) for label in labels):
        return None
    return host


def match_host_list(
    phrases: Iterable[object], entries: Iterable[str], match_subdomains: bool
) -> str | None:
    """Return the listed entry matching one of the host phrases, or None.

    Phrases are processed in input order; None, empty, and invalid values are
    skipped and never disable a valid sibling. Within one phrase, the most
    specific (longest) listed suffix wins; ``match_subdomains=False`` admits
    only exact equality. Matching is whole-label, so a listed ``joyjak.st``
    matches ``sub.joyjak.st`` but never ``notjoyjak.st`` or
    ``joyjak.st.evil.invalid``.
    """
    canonical_entries = set(entries)
    for phrase in phrases:
        host = canonical_host(phrase)
        if host is None:
            continue
        if host in canonical_entries:
            return host
        if not match_subdomains:
            continue
        most_specific: str | None = None
        rest = host
        while True:
            dot = rest.find('.')
            if dot < 0:
                break
            rest = rest[dot + 1 :]
            if rest in canonical_entries and (most_specific is None or len(rest) > len(most_specific)):
                most_specific = rest
        if most_specific is not None:
            return most_specific
    return None
