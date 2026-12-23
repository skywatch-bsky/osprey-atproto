from concurrent.futures import ThreadPoolExecutor
from unittest.mock import call

import pytest
from osprey.worker.lib.instruments import concurrency, metrics


@pytest.fixture(scope='function', autouse=True)
def datadog(mocker):
    mocker.patch('osprey.worker.lib.instruments.metrics.gauge')


@concurrency('test')
def func(foo: int, throw: bool = False, sleep: float = 0) -> int:
    if throw:
        raise Exception('a')
    import time

    time.sleep(sleep)
    return foo


def test_single_call() -> None:
    func(1)
    metrics.gauge.assert_has_calls(
        [call('test', 1, tags=None), call('test', 0, tags=None)], any_order=False
    )


def test_exception() -> None:
    with pytest.raises(Exception):
        func(1, throw=True)

    metrics.gauge.assert_has_calls(
        [call('test', 1, tags=None), call('test', 0, tags=None)], any_order=False
    )


def test_concurrent() -> None:
    # The 1s sleeps keep the enter/exit windows far apart, so the gauge sees
    # all three enters (1, 2, 3) before any exit (2, 1, 0).
    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = [pool.submit(func, 1, sleep=1) for _ in range(0, 3)]
        for future in futures:
            future.result(timeout=10)

    metrics.gauge.assert_has_calls(
        [call('test', n, tags=None) for n in [1, 2, 3, 2, 1, 0]],
        any_order=False,
    )
