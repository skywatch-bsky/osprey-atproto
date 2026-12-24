"""Shutdown orchestration in ``osprey.async_worker.cli.main`` drives the rules sink lifecycle.

Each test drives the real ``_run_worker`` orchestration against a fake rules sink:
signal registration and the clean drain, the graceful-shutdown deadline, and both
sink-error re-propagation branches. No test sends a real OS signal — the loop's
``add_signal_handler`` is replaced with a recorder and the captured callback is
invoked directly. The fakes subclass ``AsyncRulesSink`` without running its
``__init__`` so they satisfy the typed ``_run_worker`` parameter.
"""

import asyncio
import logging
import signal
from typing import TYPE_CHECKING

import pytest
from osprey.async_worker.cli import main
from osprey.async_worker.sinks.sink.rules_sink import AsyncRulesSink

if TYPE_CHECKING:
    from collections.abc import Callable


class _StoppableSink(AsyncRulesSink):
    """Rules sink whose ``run()`` finishes once ``stop()`` is called."""

    def __init__(self, run_error_after_stop: Exception | None = None) -> None:
        self._stop_requested = asyncio.Event()
        self._run_error_after_stop = run_error_after_stop
        self.stop_calls = 0
        self.run_completed = False

    async def run(self) -> None:
        await self._stop_requested.wait()
        self.run_completed = True
        if self._run_error_after_stop is not None:
            raise self._run_error_after_stop

    async def stop(self) -> None:
        self.stop_calls += 1
        self._stop_requested.set()


class _HangingSink(AsyncRulesSink):
    """Rules sink whose ``stop()`` and ``run()`` never finish on their own."""

    def __init__(self) -> None:
        self.stop_calls = 0
        self.stop_cancelled = False
        self.run_cancelled = False

    async def run(self) -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.run_cancelled = True
            raise

    async def stop(self) -> None:
        self.stop_calls += 1
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.stop_cancelled = True
            raise


class _CrashingSink(AsyncRulesSink):
    """Rules sink whose ``run()`` fails immediately, before any shutdown signal."""

    def __init__(self, error: Exception) -> None:
        self._error = error
        self.stop_calls = 0

    async def run(self) -> None:
        raise self._error

    async def stop(self) -> None:
        self.stop_calls += 1


def _capture_signal_handlers(
    monkeypatch: pytest.MonkeyPatch,
) -> dict[signal.Signals, Callable[[], None]]:
    """Record the callbacks ``_run_worker`` registers instead of installing real handlers.

    Must be called from inside a running loop so the fake registration is seen by
    the same loop the worker runs on.
    """
    loop = asyncio.get_running_loop()
    captured: dict[signal.Signals, Callable[[], None]] = {}

    def record(sig: signal.Signals, callback: Callable[[], None], *args: object) -> None:
        captured[sig] = callback

    monkeypatch.setattr(loop, 'add_signal_handler', record)
    return captured


async def test_signal_handler_invocation_stops_sink_and_completes_cleanly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sink = _StoppableSink()
    handlers = _capture_signal_handlers(monkeypatch)

    worker_task = asyncio.create_task(main._run_worker(sink))
    await asyncio.sleep(0)  # one cooperative yield: handlers registered, sink started, parked in wait
    handlers[signal.SIGTERM]()
    await asyncio.wait_for(worker_task, timeout=5)

    assert set(handlers) == {signal.SIGTERM, signal.SIGINT}
    assert handlers[signal.SIGTERM] is handlers[signal.SIGINT]
    assert sink.run_completed
    assert sink.stop_calls == 1


async def test_graceful_deadline_cancels_hanging_drain_and_sink_tasks(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    sink = _HangingSink()
    handlers = _capture_signal_handlers(monkeypatch)
    monkeypatch.setattr(main, '_GRACEFUL_SHUTDOWN_SECONDS', 0.05)

    worker_task = asyncio.create_task(main._run_worker(sink))
    await asyncio.sleep(0)  # one cooperative yield: handlers registered, sink started, parked in wait
    handlers[signal.SIGTERM]()
    with caplog.at_level(logging.WARNING):
        await asyncio.wait_for(worker_task, timeout=5)

    assert sink.stop_calls == 1
    assert sink.stop_cancelled
    assert sink.run_cancelled
    assert 'Graceful shutdown exceeded' in caplog.text


async def test_sink_error_before_signal_reraises_the_sink_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    error = RuntimeError('sink crashed before any signal')
    sink = _CrashingSink(error)
    _capture_signal_handlers(monkeypatch)

    with pytest.raises(RuntimeError) as excinfo:
        await main._run_worker(sink)

    assert excinfo.value is error
    assert sink.stop_calls == 1


async def test_sink_error_during_signal_drain_reraises_the_sink_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    error = RuntimeError('sink failed while draining')
    sink = _StoppableSink(run_error_after_stop=error)
    handlers = _capture_signal_handlers(monkeypatch)

    worker_task = asyncio.create_task(main._run_worker(sink))
    await asyncio.sleep(0)  # one cooperative yield: handlers registered, sink started, parked in wait
    handlers[signal.SIGINT]()
    with pytest.raises(RuntimeError) as excinfo:
        await asyncio.wait_for(worker_task, timeout=5)

    assert excinfo.value is error
    assert sink.stop_calls == 1
