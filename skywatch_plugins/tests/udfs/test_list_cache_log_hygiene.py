import logging

import pytest
from osprey.worker.lib.osprey_shared.logging import DynamicLogSampler
from udfs.list import ListCache


@pytest.fixture
def unsampled_list_logger(monkeypatch: pytest.MonkeyPatch) -> None:
    """Detach rate-limit sampling from the 'list' logger for this test.

    ``get_logger`` attaches the process-wide ``DEFAULT_DYNAMIC_LOG_SAMPLER``
    singleton to every logger it hands out, so the whole test run shares one
    rolling 30-logs-per-minute budget. Once earlier tests have spent that
    budget, the sampler's probability sits at 0 and every INFO record is
    dropped at the logger itself — before it can reach caplog's root handler —
    so the record is never emitted and no caplog configuration can recover it.
    Restoring the exact pre-test filter list afterwards leaves the sampler's
    shared counters untouched for the rest of the run.
    """
    logger = logging.getLogger('list')
    original_filters = list(logger.filters)
    monkeypatch.setattr(
        logger, 'filters', [f for f in original_filters if not isinstance(f, DynamicLogSampler)]
    )


@pytest.mark.parametrize('entry_count', [3, 21])
@pytest.mark.parametrize(
    ('loader_name', 'expected_message'),
    [
        ('get_list', 'Cached test-list-case-sensitive with {count} entries'),
        ('get_regex_list', 'Loaded and compiled {count} regex patterns from test-list'),
        ('get_censorized_regex_list', 'Loaded and censorized {count} regex patterns from test-list'),
    ],
)
def test_cache_load_logs_counts_without_list_values(
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    unsampled_list_logger: None,
    entry_count: int,
    loader_name: str,
    expected_message: str,
) -> None:
    """Each cache load emits exactly one INFO record whose message is the
    exact count-only line — no list contents, raw values, or compiled pattern
    reprs. Exact equality is the guard for the censorized loader: censorization
    mangles a marker string into character-substituted alternations, so a dump
    of the compiled censorized patterns no longer contains the marker and only
    the exact-message comparison fails on it."""
    marker = 'distinctive-private-list-marker'
    items = [marker, *(f'entry-{index}' for index in range(entry_count - 1))]
    cache = ListCache()
    monkeypatch.setattr(cache, '_load_list_data', lambda _list_name: items)

    if loader_name == 'get_list':
        cache.get_list('test-list', case_sensitive=True)
    elif loader_name == 'get_regex_list':
        cache.get_regex_list('test-list', case_sensitive=True)
    else:
        cache.get_censorized_regex_list('test-list', plurals=False, substrings=False)

    assert all(marker not in record.getMessage() for record in caplog.records)
    info_messages = [record.getMessage() for record in caplog.records if record.levelname == 'INFO']
    assert info_messages == [expected_message.format(count=entry_count)]


def test_host_cache_load_logs_counts_without_list_values(
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    unsampled_list_logger: None,
) -> None:
    """The host loader emits exactly one count-only INFO line; canonical host
    entries never appear in the log even though the loader saw them."""
    marker = 'distinctive-private-host-marker.example.invalid'
    items = [marker, *(f'entry-{index}.example.invalid' for index in range(2))]
    cache = ListCache()
    monkeypatch.setattr(cache, '_load_list_data', lambda _list_name: items)

    cache.get_host_list('test-list')

    assert all(marker not in record.getMessage() for record in caplog.records)
    info_messages = [record.getMessage() for record in caplog.records if record.levelname == 'INFO']
    assert info_messages == ['Cached host:test-list with 3 entries']
