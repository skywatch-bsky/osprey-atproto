"""AsyncRulesSink tests.

The stop tests cover teardown of the input stream and output sink. The
recovery test drives the real rules sink over a real Kafka input stream and a
real stdlib rules engine, with a scripted fake consumer injecting a commit
rejection and a captured output sink, so the stream→classify→push loop is the
real production loop.
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest
from kafka.errors import CommitFailedError
from osprey.async_worker.adaptor.interfaces import AsyncBaseOutputSink
from osprey.async_worker.engine import AsyncOspreyEngine
from osprey.async_worker.sinks.sink.input_stream import AsyncKafkaInputStream
from osprey.async_worker.sinks.sink.rules_sink import AsyncRulesSink
from osprey.async_worker.tests.test_kafka_input_stream import (
    _FakeConsumer,
    _FakeRecord,
    _osprey_envelope,
)
from osprey.engine.ast.sources import SOURCE_ENTRY_POINT_PATH, Sources
from osprey.engine.executor.execution_context import ExecutionResult  # noqa: TC002  # annotation runtime-resolved (get_type_hints)
from osprey.engine.executor.udf_execution_helpers import UDFHelpers
from osprey.engine.udf.registry import UDFRegistry  # noqa: TC002  # annotation runtime-resolved (get_type_hints)
from osprey.worker.lib.sources_provider_base import StaticSourcesProvider

_SML_SOURCE = 'ActionNameFeature = GetActionName()'


def test_stop_stops_input_stream_and_output_sink() -> None:
    sink = AsyncRulesSink.__new__(AsyncRulesSink)
    sink._input_stream = MagicMock(stop=AsyncMock())
    sink._output_sink = MagicMock(stop=AsyncMock())

    asyncio.run(sink.stop())

    sink._input_stream.stop.assert_awaited_once()
    sink._output_sink.stop.assert_awaited_once()


def test_stop_stops_output_sink_even_when_input_stop_raises() -> None:
    sink = AsyncRulesSink.__new__(AsyncRulesSink)
    sink._input_stream = MagicMock(stop=AsyncMock(side_effect=RuntimeError('kafka close failed')))
    sink._output_sink = MagicMock(stop=AsyncMock())

    with pytest.raises(RuntimeError, match='kafka close failed'):
        asyncio.run(sink.stop())

    sink._output_sink.stop.assert_awaited_once()


class _CapturedOutputSink(AsyncBaseOutputSink):
    def __init__(self) -> None:
        self.results: list[ExecutionResult] = []
        self.stopped = False

    def will_do_work(self, result: ExecutionResult) -> bool:
        return True

    async def push(self, result: ExecutionResult) -> None:
        self.results.append(result)

    async def stop(self) -> None:
        self.stopped = True


@pytest.fixture()
def stdlib_engine(stdlib_udf_registry: UDFRegistry) -> AsyncOspreyEngine:
    sources_provider = StaticSourcesProvider(
        sources=Sources.from_dict({SOURCE_ENTRY_POINT_PATH: _SML_SOURCE})
    )
    return AsyncOspreyEngine(sources_provider=sources_provider, udf_registry=stdlib_udf_registry)


async def test_kafka_rebalance_recovery_through_rules_sink(
    stdlib_engine: AsyncOspreyEngine,
) -> None:
    consumer = _FakeConsumer(
        [
            [_FakeRecord(_osprey_envelope(1, 'create_post', {'message': 'first'}))],
            [_FakeRecord(_osprey_envelope(2, 'create_post', {'message': 'second'}))],
        ],
        commit_errors=[CommitFailedError('offset commit rejected: consumer generation fenced')],
    )
    stream = AsyncKafkaInputStream(consumer, poll_timeout_ms=1)
    consumer.stream = stream
    captured = _CapturedOutputSink()
    sink = AsyncRulesSink(
        engine=stdlib_engine,
        input_stream=stream,
        output_sink=captured,
        udf_helpers=UDFHelpers(),
        max_concurrent_udfs=2,
    )

    await asyncio.wait_for(sink.run(), timeout=30)

    captured_ids = [result.extracted_features['__action_id'] for result in captured.results]
    assert captured_ids == [1, 2]
    assert consumer.events == ['poll', 'commit', 'poll', 'commit', 'poll']
    assert consumer.commits == 2
