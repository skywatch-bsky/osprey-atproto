"""DNS normalization and isolated, replayable memo histories."""

import asyncio
from collections import OrderedDict
from collections.abc import Iterator  # noqa: TC003  # annotation runtime-resolved (get_type_hints)
from contextlib import contextmanager
from dataclasses import dataclass, field
from unittest.mock import MagicMock

import pytest
import udfs.resolve_host_ips as hosts
from hypothesis import example, given
from hypothesis import strategies as st


@dataclass(frozen=True)
class MemoOperation:
    action: str
    key: str = 'a'
    values: tuple[str, ...] = ()
    advance: int = 0


OPERATIONS = st.builds(
    MemoOperation,
    action=st.sampled_from(('put', 'get', 'advance')),
    key=st.sampled_from(('a', 'b', 'c', 'd')),
    values=st.lists(st.sampled_from(('192.0.2.1', '::1')), max_size=3).map(tuple),
    advance=st.sampled_from((0, 1, 4, 5, 6)),
)


def replay_memo(operations: list[MemoOperation], capacity: int) -> list[tuple[str, ...] | None]:
    model: dict[str, tuple[int, int, tuple[str, ...]]] = {}
    observations: list[tuple[str, ...] | None] = []
    now = 0
    serial = 0
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(hosts, '_memo', OrderedDict())
        patch.setattr(hosts, '_now', lambda: now)
        patch.setattr(hosts, '_MEMO_TTL', 5)
        patch.setattr(hosts, '_MEMO_MAX_ENTRIES', capacity)
        for operation in operations:
            key = operation.key
            if operation.action == 'advance':
                now += operation.advance
            elif operation.action == 'put':
                model.pop(key, None)
                if len(model) >= capacity:
                    model = {k: entry for k, entry in model.items() if entry[0] > now}
                    while len(model) >= capacity:
                        oldest = min(model, key=lambda k: model[k][1])
                        del model[oldest]
                serial += 1
                model[key] = (now + 5, serial, operation.values)
                supplied = list(operation.values)
                hosts._memo_put(key, supplied)
                supplied.append('caller mutation')
            else:
                entry = model.get(key)
                if entry is not None and entry[0] <= now:
                    del model[key]
                    entry = None
                expected = None if entry is None else entry[2]
                actual = hosts._memo_get(key)
                assert actual == (None if expected is None else list(expected))
                observations.append(expected)
                if actual is not None:
                    assert expected is not None
                    actual.append('reader mutation')
                    assert hosts._memo_get(key) == list(expected)
            assert len(hosts._memo) <= capacity
            assert {k: (v[0], tuple(v[1])) for k, v in hosts._memo.items()} == {
                k: (v[0], v[2]) for k, v in model.items()
            }
    return observations


@given(operations=st.lists(OPERATIONS, max_size=80), capacity=st.integers(1, 4))
@example(operations=[], capacity=1)
@example(
    operations=[
        MemoOperation('put', 'a', ('::1',)),
        MemoOperation('put', 'b'),
        MemoOperation('advance', advance=1),
        MemoOperation('put', 'a'),
        MemoOperation('put', 'c'),
        MemoOperation('get', 'a'),
        MemoOperation('advance', advance=5),
        MemoOperation('get', 'a'),
    ],
    capacity=2,
)
def test_memo_histories_match_model_and_replay(operations: list[MemoOperation], capacity: int) -> None:
    assert replay_memo(operations, capacity) == replay_memo(operations, capacity)


HOST_LABEL = st.text(alphabet='abcdefghijklmnopqrstuvwxyz0123456789', min_size=1, max_size=12)


@given(label=HOST_LABEL, scheme=st.sampled_from(('', 'https://', 'custom+v1://')), port=st.booleans())
@example(label='example', scheme='', port=True)
def test_constructed_host_variants_share_normal_form(label: str, scheme: str, port: bool) -> None:
    expected = f'{label}.example'
    authority = f'user@{expected.upper()}.' + (':8443' if port else '')
    value = f'  {scheme}{authority}/redirect/https://elsewhere.example?x=@other#fragment  '
    assert hosts._normalize_host(value) == expected
    assert hosts._normalize_host(expected) == expected


@given(address=st.ip_addresses(), scheme=st.booleans(), port=st.booleans())
def test_ip_authority_normalization(address: object, scheme: bool, port: bool) -> None:
    expected = str(address)
    authority = f'[{expected}]' if ':' in expected else expected
    value = ('https://' if scheme else '') + authority + (':443' if port else '') + '/path'
    assert hosts._normalize_host(value) == expected


@given(value=st.text(max_size=100))
@example(value='https://[')
@example(value='https://')
@example(value='')
def test_host_normalization_is_total_for_text(value: str) -> None:
    assert isinstance(hosts._normalize_host(value), str)


@dataclass
class RecordingCache:
    values: dict[str, str] = field(default_factory=dict)
    reads: list[str] = field(default_factory=list)
    writes: list[tuple[str, str, int]] = field(default_factory=list)

    async def get_str(self, key: str) -> str:
        self.reads.append(key)
        return self.values.get(key, '')

    async def set(self, key: str, value: str, ttl: int) -> None:
        self.writes.append((key, value, ttl))
        self.values[key] = value


@dataclass(frozen=True)
class DnsAnswer:
    host: str


@dataclass
class RecordingDns:
    answers: dict[str, tuple[str, ...] | Exception] = field(default_factory=dict)
    queries: list[tuple[str, str]] = field(default_factory=list)

    async def query(self, host: str, rdtype: str) -> list[DnsAnswer]:
        self.queries.append((host, rdtype))
        answer = self.answers.get(rdtype, ())
        if isinstance(answer, Exception):
            raise answer
        return [DnsAnswer(address) for address in answer]


@dataclass
class ResolverEnvironment:
    cache: RecordingCache = field(default_factory=RecordingCache)
    dns: RecordingDns = field(default_factory=RecordingDns)
    now: float = 1000.0

    def clock(self) -> float:
        return self.now

    async def resolve(self, host: str, exclude: tuple[str, ...] = ()) -> list[str]:
        arguments = MagicMock(spec=hosts.ResolveHostIpsArguments)
        arguments.host = host
        arguments.exclude = list(exclude)
        udf = hosts.ResolveHostIps(MagicMock(), arguments)
        return await udf.async_execute(MagicMock(), arguments)

    def assert_no_io(self) -> None:
        assert self.cache.reads == []
        assert self.cache.writes == []
        assert self.dns.queries == []


@contextmanager
def resolver_environment() -> Iterator[ResolverEnvironment]:
    environment = ResolverEnvironment()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(hosts, '_memo', OrderedDict())
        patch.setattr(hosts, '_now', environment.clock)
        patch.setattr(hosts, 'async_cache_client', environment.cache)
        patch.setattr(hosts, 'resolver', environment.dns)
        yield environment


@given(address=st.ip_addresses().map(str), scheme=st.booleans(), port=st.booleans())
def test_public_ip_literals_skip_all_io(address: str, scheme: bool, port: bool) -> None:
    authority = f'[{address}]' if ':' in address else address
    value = ('https://' if scheme else '') + authority + (':443' if port else '') + '/path'
    with resolver_environment() as environment:
        assert asyncio.run(environment.resolve(value)) == [address]
        assert asyncio.run(environment.resolve(value, ('*',))) == []
        environment.assert_no_io()


@given(label=HOST_LABEL, pattern=st.sampled_from(('*.EXAMPLE', '*.*', '*')))
def test_public_exclusions_skip_all_io(label: str, pattern: str) -> None:
    with resolver_environment() as environment:
        assert (
            asyncio.run(environment.resolve(f'https://{label.upper()}.EXAMPLE.:443/path', (pattern,)))
            == []
        )
        environment.assert_no_io()


IP_LISTS = st.lists(st.ip_addresses().map(str), max_size=6).map(
    lambda values: tuple(sorted(set(values)))
)


@given(label=HOST_LABEL, addresses=IP_LISTS, negative=st.booleans())
def test_public_redis_hits_populate_memo_without_dns(
    label: str, addresses: tuple[str, ...], negative: bool
) -> None:
    expected = [] if negative else list(addresses or ('192.0.2.1',))
    key = f'host-ip:{label}.example'
    with resolver_environment() as environment:
        environment.cache.values[key] = '-' if negative else ','.join(expected)

        async def exercise() -> None:
            first = await environment.resolve(f'https://USER@{label.upper()}.EXAMPLE.:443/path')
            assert first == expected
            first.append('caller mutation')
            assert await environment.resolve(f'{label}.example') == expected
            environment.now += 299
            assert await environment.resolve(f'{label}.example/other') == expected
            assert environment.cache.reads == [key]
            environment.now += 1
            assert await environment.resolve(f'{label}.example') == expected

        asyncio.run(exercise())
        assert environment.cache.reads == [key, key]
        assert environment.cache.writes == []
        assert environment.dns.queries == []


@given(
    label=HOST_LABEL,
    a=st.lists(st.ip_addresses(v=4).map(str), max_size=4).map(tuple),
    aaaa=st.lists(st.ip_addresses(v=6).map(str), max_size=4).map(tuple),
    fail_a=st.booleans(),
    fail_aaaa=st.booleans(),
)
@example(label='missing', a=(), aaaa=(), fail_a=True, fail_aaaa=True)
@example(label='duplicates', a=('192.0.2.1', '192.0.2.1'), aaaa=('::1',), fail_a=False, fail_aaaa=False)
def test_public_dns_misses_cache_results_and_reuse_normalized_keys(
    label: str, a: tuple[str, ...], aaaa: tuple[str, ...], fail_a: bool, fail_aaaa: bool
) -> None:
    host = f'{label}.example'
    key = f'host-ip:{host}'
    expected = sorted(set((() if fail_a else a) + (() if fail_aaaa else aaaa)))
    with resolver_environment() as environment:
        environment.dns.answers = {
            'A': TimeoutError('fake DNS failure') if fail_a else a,
            'AAAA': TimeoutError('fake DNS failure') if fail_aaaa else aaaa,
        }

        async def exercise() -> None:
            first = await environment.resolve(f' https://USER@{host.upper()}.:8443/path?x=@elsewhere ')
            assert first == expected
            first.append('caller mutation')
            assert await environment.resolve(host) == expected
            assert environment.cache.reads == [key]
            environment.now += 300
            assert await environment.resolve(f'{host}./other') == expected

        asyncio.run(exercise())
        assert environment.dns.queries == [(host, 'A'), (host, 'AAAA')]
        assert environment.cache.reads == [key, key]
        assert environment.cache.writes == [
            (key, ','.join(expected), 30 * 24 * 60 * 60) if expected else (key, '-', 24 * 60 * 60)
        ]


@given(
    prefix=st.sampled_from(('https://[', 'https://', 'custom+v1://[')),
    whitespace=st.sampled_from(('', ' ', '\t\n')),
)
@example(prefix='https://[', whitespace='')
def test_public_malformed_authorities_fail_open_without_io(prefix: str, whitespace: str) -> None:
    with resolver_environment() as environment:
        assert asyncio.run(environment.resolve(f'{whitespace}{prefix}{whitespace}')) == []
        environment.assert_no_io()
