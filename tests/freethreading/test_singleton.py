from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event

import pytest
from osprey.worker.lib.singleton import Singleton


def test_contending_callers_share_one_factory_result() -> None:
    start = Barrier(8)
    entered = Event()
    release = Event()
    calls: list[object] = []

    def factory() -> object:
        value = object()
        calls.append(value)
        entered.set()
        assert release.wait(5)
        return value

    singleton = Singleton(factory)

    def get() -> object:
        start.wait(timeout=5)
        return singleton.instance()

    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = [pool.submit(get) for _ in range(8)]
        try:
            assert entered.wait(5)
        finally:
            release.set()
        values = [future.result(timeout=5) for future in futures]

    assert len(calls) == 1
    assert all(value is values[0] for value in values)


def test_factory_failure_allows_retry() -> None:
    attempts = 0
    value = object()

    def factory() -> object:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise ValueError('first attempt failed')
        return value

    singleton = Singleton(factory)
    with pytest.raises(ValueError, match='first attempt failed'):
        singleton.instance()
    assert singleton.instance() is value
    assert attempts == 2


def test_set_instance_rejects_replacement() -> None:
    singleton = Singleton(object)
    value = object()
    assert singleton.set_instance(value).instance() is value
    with pytest.raises(RuntimeError, match='already has'):
        singleton.set_instance(object())


def test_nested_test_overrides_restore_original() -> None:
    singleton = Singleton(object)
    original = singleton.instance()
    first, second = object(), object()
    with singleton.override_instance_for_test(first):
        assert singleton.instance() is first
        with singleton.override_instance_for_test(second):
            assert singleton.instance() is second
        assert singleton.instance() is first
    assert singleton.instance() is original
