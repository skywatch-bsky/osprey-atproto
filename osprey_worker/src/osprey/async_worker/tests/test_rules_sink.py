"""AsyncRulesSink.stop must tear down both the input stream and the output sink."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest
from osprey.async_worker.sinks.sink.rules_sink import AsyncRulesSink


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

    # The buffered output must be flushed even when the input teardown fails.
    sink._output_sink.stop.assert_awaited_once()
