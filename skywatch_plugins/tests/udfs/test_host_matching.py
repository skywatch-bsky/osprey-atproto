"""Unit proofs for strict host-list matching and whole-URL/defang extraction.

Covers AC.1-AC.5 of the host-list-matching plan at the unit tier; the real
pipeline composition and the registered exemplar live in
``test_actor_link_host_rules.py``.
"""

from unittest.mock import MagicMock

import pytest  # noqa: TC002
from osprey.engine.ast.sources import Source, Sources
from udfs.host import canonical_host, match_host_list
from udfs.list import (
    ListCache,
    ListContains,
    ListContainsArguments,
    ListContainsHost,
    ListContainsHostArguments,
    RegexListContains,
    RegexListContainsArguments,
)
from udfs.string import (
    ExtractDomains,
    ExtractDomainsArguments,
    ExtractListDomains,
    StringsArgumentsBase,
    extract_str_domains,
    extract_str_urls,
    extract_url_hostname,
)


def _install_cache(monkeypatch: pytest.MonkeyPatch, entries: object) -> None:
    """Point the UDF module at a fresh cache whose loader returns `entries`."""
    cache = ListCache()
    monkeypatch.setattr(cache, '_load_list_data', lambda _list_name: entries)
    monkeypatch.setattr('udfs.list.list_cache', cache)


def _arguments(arguments_cls, **values):
    return arguments_cls(call_node=MagicMock(), arguments=values, resolved=True)


def _execute_udf(
    udf_cls, arguments_cls, monkeypatch: pytest.MonkeyPatch, entries: object, **argument_values
):
    _install_cache(monkeypatch, entries)
    arguments = _arguments(arguments_cls, **argument_values)
    udf = udf_cls(MagicMock(), arguments)
    return udf.execute(MagicMock(), arguments)


def test_host_list_label_matching() -> None:
    """AC.1: exact, whole-label suffix, exact-only, case/root-dot normalization,
    phrase skipping, and most-specific listed-suffix return."""
    entries = ['joyjak.st', '4chan.org']

    assert match_host_list(['joyjak.st'], entries, True) == 'joyjak.st'
    assert match_host_list(['sub.joyjak.st'], entries, True) == 'joyjak.st'
    assert match_host_list(['boards.4chan.org'], entries, True) == '4chan.org'
    assert match_host_list(['a.b.sub.joyjak.st'], entries, True) == 'joyjak.st'

    assert match_host_list(['sub.joyjak.st'], entries, False) is None
    assert match_host_list(['joyjak.st'], entries, False) == 'joyjak.st'

    assert match_host_list(['JOYJAK.ST'], entries, True) == 'joyjak.st'
    assert match_host_list(['JoyJak.ST.'], entries, True) == 'joyjak.st'

    overlapping = ['joyjak.st', 'sub.joyjak.st']
    assert match_host_list(['a.sub.joyjak.st'], overlapping, True) == 'sub.joyjak.st'
    assert match_host_list(['sub.joyjak.st'], overlapping, True) == 'sub.joyjak.st'

    assert match_host_list([None, '', '  ', 'joyjak.st'], entries, True) == 'joyjak.st'
    assert match_host_list([None, ''], entries, True) is None


def test_host_list_rejects_nonhosts_and_lookalikes(monkeypatch: pytest.MonkeyPatch) -> None:
    """AC.2: lookalikes and non-hostname forms never match — including
    control characters and non-ASCII whitespace that trimming would otherwise
    silently erase — and a bad entry never disables a valid sibling."""
    entries = ['joyjak.st']

    assert match_host_list(['notjoyjak.st'], entries, True) is None
    assert match_host_list(['joyjak.st.evil.com'], entries, True) is None
    assert match_host_list(['evil.com/x?u=joyjak.st'], entries, True) is None
    assert match_host_list(['\tjoyjak.st'], entries, True) is None
    assert match_host_list(['joyjak.st\x85'], entries, True) is None
    assert match_host_list(['joyjak.st\x85', 'joyjak.st'], entries, True) == 'joyjak.st'

    invalid_hosts = [
        '1.2.3.4',
        '1.2.3.444',
        '255.255.255.255',
        '2001:db8::1',
        '[2001:db8::1]',
        'localhost',
        '-joyjak.st',
        'joyjak-.st',
        'jo_yak.invalid',
        '*.joyjak.st',
        'joyjak[.]st',
        'joy.*\\.st',
        'joyjak.st:8080',
        'user@joyjak.st',
        'https://joyjak.st',
        'joyjak.st\\evil',
        'joy..st',
        'a' * 64 + '.st',
        'a' * 63 + '.' + 'b' * 63 + '.' + 'c' * 63 + '.' + 'd' * 61 + '.st',
        '',
        '   ',
        '\tjoyjak.st',
        'joyjak.st\n',
        '\r\njoyjak.st',
        'joyjak.st\x0b',
        '\x1cjoyjak.st',
        'joyjak.st\x85',
        '\x85joyjak.st',
        'joy\x85jak.st',
        '\x9bjoyjak.st',
        'joyjak.st\xa0',
        '\xa0joyjak.st',
        'joyjak.st\u2028',
        '\u2029joyjak.st',
        'joyjak.st\u3000',
    ]
    for invalid in invalid_hosts:
        assert canonical_host(invalid) is None, invalid

    assert canonical_host('joyjak.st') == 'joyjak.st'

    assert canonical_host('a' * 63 + '.' + 'b' * 63 + '.' + 'c' * 63 + '.' + 'd' * 61) is not None
    assert canonical_host('xn--80ak6aa92e.com') == 'xn--80ak6aa92e.com'
    assert canonical_host('  JoyJak.ST  ') == 'joyjak.st'

    raw_entries = [42, None, '*', '', 'joyjak.st\x85', 'joyjak.st']
    assert (
        _execute_udf(
            ListContainsHost,
            ListContainsHostArguments,
            monkeypatch,
            raw_entries,
            list='hosts',
            phrases=['sub.joyjak.st'],
        )
        == 'joyjak.st'
    )
    assert canonical_host(42) is None


def test_whole_url_host_extraction() -> None:
    """AC.3: extraction returns only the destination authority; text outside
    the hostname (path/query/fragment/userinfo) can never produce a match."""
    assert extract_url_hostname('https://joyjak.st/claim', False) == ['joyjak.st']
    assert extract_url_hostname('joyjak.st/deep/path?q=1#frag', False) == ['joyjak.st']
    assert extract_url_hostname('//joyjak.st/x', False) == ['joyjak.st']
    assert extract_url_hostname('https://user:pass@joyjak.st/', False) == ['joyjak.st']
    assert extract_url_hostname('https://joyjak.st:8443/', False) == ['joyjak.st']
    assert extract_url_hostname('https://joyjak.st?q=1', False) == ['joyjak.st']
    assert extract_url_hostname('https://WWW.JoyJak.st/', False) == ['www.joyjak.st']
    assert extract_url_hostname('https://joyjak.st./x', False) == ['joyjak.st']
    assert extract_url_hostname('  https://joyjak.st  ', False) == ['joyjak.st']
    assert extract_url_hostname('HTTP://JOYJAK.ST/', False) == ['joyjak.st']

    rejected_inputs = [
        'https://joyjak.st:notaport/',
        'https://joyjak.st:99999/',
        'ftp://joyjak.st/',
        'hxxps://joyjak[.]st/',
        'https://[2001:db8::1]/',
        'https://joyjak%2Est/',
        'https:\\joyjak.st',
        'https://joyjak.st\\evil',
        'https://joy jak.st/',
        'https://joyjak.st/\t',
        'https://joyjak.st/\n',
        'https://joyjak.st/\x85',
        'https://joyjak.st\x85/',
        '\x85https://joyjak.st/',
        'https://joyjak.st/\xa0',
        'https://joyjak.st\u2028/',
        'https://joyjak.st/\u3000',
        '',
        '   ',
        'javascript:alert(1)',
    ]
    for rejected in rejected_inputs:
        assert extract_url_hostname(rejected, False) == [], rejected

    listed = ['joyjak.st']
    assert match_host_list(extract_url_hostname('https://joyjak.st/\x85', False), listed, True) is None
    assert match_host_list(extract_url_hostname('https://joyjak.st/', False), listed, True) == (
        'joyjak.st'
    )
    assert match_host_list(extract_url_hostname('evil.com/x?u=joyjak.st', False), listed, True) is None
    assert (
        match_host_list(extract_url_hostname('https://attacker.invalid/joyjak.st', False), listed, True)
        is None
    )
    assert (
        match_host_list(
            extract_url_hostname('https://attacker.invalid?next=joyjak.st', False), listed, True
        )
        is None
    )
    assert (
        match_host_list(extract_url_hostname('https://attacker.invalid/#joyjak.st', False), listed, True)
        is None
    )
    assert (
        match_host_list(extract_url_hostname('https://joyjak.st@attacker.invalid/', False), listed, True)
        is None
    )
    encoded_userinfo = 'https://joyjak.st%2F@attacker.invalid/'
    assert match_host_list(extract_url_hostname(encoded_userinfo, False), listed, True) is None
    assert extract_url_hostname(encoded_userinfo, False) == ['attacker.invalid']
    assert (
        match_host_list(extract_url_hostname('https://attacker.invalid/', False), listed, True) is None
    )


def test_domain_extraction_normalization_and_legacy_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    """AC.4: defang normalization is opt-in; legacy text extraction, the other
    extractors, and the text/regex list matchers are unchanged."""
    assert extract_url_hostname('hxxps://joyjak[.]st/', True) == ['joyjak.st']
    assert extract_url_hostname('hxxp://joyjak(.)st/start', True) == ['joyjak.st']
    assert extract_url_hostname('HXXPS://JOYJAK[.]ST/', True) == ['joyjak.st']
    assert extract_url_hostname('https://joyjak[.]st/', True) == ['joyjak.st']
    assert extract_url_hostname('hxxps://attacker.invalid/joyjak[.]st', True) == ['attacker.invalid']
    assert (
        match_host_list(
            extract_url_hostname('hxxps://attacker.invalid/joyjak[.]st', True), ['joyjak.st'], True
        )
        is None
    )

    assert extract_url_hostname('hxxps://joyjak[.]st/', False) == []
    assert extract_str_domains('hxxps://joyjak[.]st/claim') == []

    assert set(extract_str_domains('visit https://joyjak.st/x and ftp://evil.invalid')) == {
        'joyjak.st',
        'evil.invalid',
    }
    assert extract_str_domains('promo.example.invalid') == ['promo.example.invalid']
    assert extract_str_domains('https://www.example.invalid/x') == ['example.invalid']
    assert extract_str_urls('see joyjak.st now') == ['http://joyjak.st']
    extract_list_arguments = _arguments(StringsArgumentsBase, list=['https://a.invalid/x'])
    assert ExtractListDomains(MagicMock(), extract_list_arguments).execute(
        MagicMock(), extract_list_arguments
    ) == ['a.invalid']

    extract_udf_arguments = _arguments(ExtractDomainsArguments, s='see hxxps://joyjak[.]st/ now')
    extract_udf = ExtractDomains(MagicMock(), extract_udf_arguments)
    assert extract_udf.execute(MagicMock(), extract_udf_arguments) == []
    normalized_arguments = _arguments(
        ExtractDomainsArguments, s='see hxxps://joyjak[.]st/ now', normalize_defanged=True
    )
    assert extract_udf.execute(MagicMock(), normalized_arguments) == ['joyjak.st']
    url_arguments = _arguments(ExtractDomainsArguments, s='https://joyjak.st/claim', input_is_url=True)
    assert extract_udf.execute(MagicMock(), url_arguments) == ['joyjak.st']

    assert (
        _execute_udf(
            ListContains,
            ListContainsArguments,
            monkeypatch,
            ['joyjak.st'],
            list='hosts',
            phrases=['a joyjak.st post'],
        )
        == 'joyjak.st'
    )
    assert match_host_list(['a joyjak.st post'], ['joyjak.st'], True) is None
    assert (
        _execute_udf(
            RegexListContains,
            RegexListContainsArguments,
            monkeypatch,
            ['joy.*\\.st'],
            list='hosts',
            phrases=['hello joyjak.st'],
        )
        == 'joy.*\\.st'
    )


def test_host_list_sources_and_reload(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    """AC.5: real YAML disk loading, missing/empty behavior, individual entry
    normalization, and sources replacement with text/regex cache separation."""
    lists_dir = tmp_path / 'lists'
    lists_dir.mkdir()
    (lists_dir / 'reload_hosts.yaml').write_text('- joyjak.st\n- 4chan.org\n')
    (lists_dir / 'empty_hosts.yaml').write_text('')
    (lists_dir / 'mixed_hosts.yaml').write_text('- joyjak.st\n- 42\n- "*"\n')
    (lists_dir / 'cased.yaml').write_text('- JOYJAK.ST\n- has space\n')
    (lists_dir / 'nel_hosts.yaml').write_text('- "joyjak.st\\x85"\n- sub.joyjak.st\n')
    monkeypatch.setattr('udfs.list.RULES_PATH', f'{tmp_path}/')

    cache = ListCache()
    assert cache.get_host_list('reload_hosts') == frozenset({'joyjak.st', '4chan.org'})
    assert cache.get_host_list('missing_hosts') == frozenset()
    assert cache.get_host_list('empty_hosts') == frozenset()
    assert cache.get_host_list('mixed_hosts') == frozenset({'joyjak.st'})
    assert cache.get_host_list('nel_hosts') == frozenset({'sub.joyjak.st'})
    assert match_host_list(['sub.joyjak.st'], cache.get_host_list('nel_hosts'), True) == (
        'sub.joyjak.st'
    )
    assert match_host_list(['sub.joyjak.st'], cache.get_host_list('reload_hosts'), True) == 'joyjak.st'

    cache.set_sources(
        Sources(
            {
                'main.sml': Source(path='main.sml', contents=''),
                'lists/reload_hosts.yaml': Source(
                    path='lists/reload_hosts.yaml', contents='- new.example.invalid\n'
                ),
            }
        )
    )
    assert cache.get_host_list('reload_hosts') == frozenset({'new.example.invalid'})
    assert match_host_list(['sub.joyjak.st'], cache.get_host_list('reload_hosts'), True) is None
    assert match_host_list(['sub.new.example.invalid'], cache.get_host_list('reload_hosts'), True) == (
        'new.example.invalid'
    )
    assert cache.get_list('reload_hosts', case_sensitive=False) == {'new.example.invalid'}
    assert [
        pattern.pattern for pattern in cache.get_regex_list('reload_hosts', case_sensitive=False)
    ] == ['new.example.invalid']

    separated = ListCache()
    assert separated.get_list('cased', case_sensitive=False) == {'joyjak.st', 'has space'}
    assert separated.get_host_list('cased') == frozenset({'joyjak.st'})
    assert separated.get_regex_list('cased', case_sensitive=False)[0].pattern == 'JOYJAK.ST'
