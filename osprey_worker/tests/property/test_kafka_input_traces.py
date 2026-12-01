"""Batch traces for Kafka decoding, commit boundaries, and consumer serialization."""

import asyncio
import json
import threading
from dataclasses import dataclass
from types import SimpleNamespace

import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st
from osprey.async_worker.sinks.sink.input_stream import AsyncKafkaInputStream

from .async_harness import bounded, release_and_drain


@dataclass(frozen=True)
class Record:
    value: bytes


def envelope(identifier: int, text: str = 'payload') -> bytes:
    return json.dumps(
        {
            'send_time': '2024-01-01T12:00:00Z',
            'data': {'action_id': str(identifier), 'action_name': 'test', 'data': {'text': text}},
        }
    ).encode()


class BatchConsumer:
    def __init__(self, batches: list[dict[str, list[Record]]], trace: list[object]) -> None:
        self.batches = iter(batches)
        self.trace = trace
        self.stream: AsyncKafkaInputStream | None = None
        self.threads: set[int] = set()

    def poll(self, timeout_ms: int = 0, max_records: int = 0) -> dict[str, list[Record]]:
        self.threads.add(threading.get_ident())
        batch = next(self.batches, None)
        if batch is None:
            assert self.stream is not None
            self.stream._stopped = True
            return {}
        self.trace.append('poll')
        return batch

    def commit(self) -> None:
        self.threads.add(threading.get_ident())
        self.trace.append('commit')

    def close(self) -> None:
        self.threads.add(threading.get_ident())
        self.trace.append('close')


batch_shapes = st.lists(st.lists(st.booleans(), max_size=6), max_size=6)


@given(batch_shapes)
@example([[], [False, False], [True, False, True]])
@settings(deadline=None)
def test_malformed_records_continue_and_commits_follow_batch_resume(shapes: list[list[bool]]) -> None:
    async def run() -> None:
        trace: list[object] = []
        expected: list[object] = []
        batches: list[dict[str, list[Record]]] = []
        identifier = 0
        for shape in shapes:
            records = []
            expected.append('poll')
            for valid in shape:
                identifier += 1
                records.append(Record(envelope(identifier) if valid else b'{invalid json'))
                if valid:
                    expected.append(('processed', identifier))
            # A nonempty mapping is committed even if all its records are malformed/absent.
            batches.append({'partition': records})
            expected.append('commit')
        consumer = BatchConsumer(batches, trace)
        stream = AsyncKafkaInputStream(consumer)
        consumer.stream = stream
        try:
            async for context in stream:
                with context as action:
                    trace.append(('processed', action.action_id))
            assert trace == expected
        finally:
            await bounded(stream.stop(), timeout=2)
        assert trace == [*expected, 'close']
        assert len(consumer.threads) == 1

    asyncio.run(run())


@given(st.integers(1, 6), st.booleans())
@settings(deadline=None)
def test_stop_or_generator_close_mid_batch_does_not_commit(count: int, stop: bool) -> None:
    async def run() -> None:
        trace: list[object] = []
        consumer = BatchConsumer([{'partition': [Record(envelope(i)) for i in range(count)]}], trace)
        stream = AsyncKafkaInputStream(consumer)
        consumer.stream = stream
        iterator = stream.__aiter__()
        try:
            context = await bounded(anext(iterator), timeout=2)
            with context as action:
                assert action.action_id == 0
            if stop:
                await bounded(stream.stop(), timeout=2)
            await iterator.aclose()
            assert 'commit' not in trace
        finally:
            await iterator.aclose()
            if not stop:
                await bounded(stream.stop(), timeout=2)

    asyncio.run(run())


@given(st.integers(), st.text())
def test_decode_preserves_json_payload_and_coerces_identifier(identifier: int, text: str) -> None:
    action = AsyncKafkaInputStream.decode(envelope(identifier, text))
    assert action.action_id == identifier
    assert action.action_name == 'test'
    assert action.data == {'text': text}
    assert action.timestamp.isoformat() == '2024-01-01T12:00:00+00:00'


@pytest.mark.asyncio
async def test_stop_close_is_serialized_after_blocked_poll() -> None:
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    stop_queued = asyncio.Event()
    release = threading.Event()
    trace: list[str] = []
    threads: set[int] = set()

    def poll(timeout_ms: int = 0, max_records: int = 0) -> dict[str, list[Record]]:
        threads.add(threading.get_ident())
        trace.append('poll-start')
        loop.call_soon_threadsafe(entered.set)
        if not release.wait(2):
            raise TimeoutError('test did not release poll')
        trace.append('poll-end')
        return {}

    def close() -> None:
        threads.add(threading.get_ident())
        trace.append('close')

    stream = AsyncKafkaInputStream(SimpleNamespace(poll=poll, close=close))
    iterator = stream.__aiter__()
    next_task = asyncio.create_task(anext(iterator))
    tasks = [next_task]
    try:
        await bounded(entered.wait(), timeout=2)
        original = stream._run_on_consumer

        async def observe_submission(fn: object) -> object:
            # This coroutine runs through submission before the waiter can resume.
            stop_queued.set()
            return await original(fn)

        stream._run_on_consumer = observe_submission
        stop_task = asyncio.create_task(stream.stop())
        tasks.append(stop_task)
        await bounded(stop_queued.wait())
        assert trace == ['poll-start']
        assert not stop_task.done()
        release.set()
        with pytest.raises(StopAsyncIteration):
            await bounded(next_task, timeout=2)
        await bounded(stop_task, timeout=2)
        assert trace == ['poll-start', 'poll-end', 'close']
        assert len(threads) == 1
    finally:
        release.set()
        await release_and_drain(tasks, timeout=2)
        if 'close' not in trace:
            await bounded(stream.stop(), timeout=2)
        await iterator.aclose()
