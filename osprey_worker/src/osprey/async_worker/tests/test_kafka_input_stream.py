"""Tests for AsyncKafkaInputStream.

These exercise the decode contract against the Osprey-format envelope that an
upstream producer (e.g. at-kafka in Osprey-compatible mode) writes, plus the
poll/skip/stop behaviour of the async stream, without a real Kafka broker.
"""

import asyncio
import json
import threading
from collections.abc import Mapping, Sequence  # noqa: TC003  # annotation runtime-resolved (get_type_hints)
from typing import Any

import pytest
from kafka.errors import CommitFailedError, KafkaError
from osprey.async_worker.sinks.sink.input_stream import AsyncKafkaInputStream
from osprey.worker.sinks.utils.acking_contexts_base import NoopAckingContext


class _FakeRecord:
    def __init__(self, value: Any):
        self.value = value


class _FakeConsumer:
    """Returns each queued batch once per poll(), then empty batches.

    Once batches are exhausted, flips the stream's stop flag on the next poll so
    the async generator terminates instead of spinning on empty polls.
    """

    def __init__(
        self,
        batches: Sequence[Sequence[_FakeRecord]],
        commit_errors: Sequence[BaseException | None] = (),
    ):
        self._batches = list(batches)
        self._commit_errors = list(commit_errors)
        self.closed = False
        self.commits = 0
        self.stream: object = None
        self.poll_calls: list[dict[str, int]] = []
        self.events: list[str] = []

    def poll(self, timeout_ms: int = 0, max_records: int = 0) -> Mapping[str, Sequence[_FakeRecord]]:
        self.events.append('poll')
        self.poll_calls.append({'timeout_ms': timeout_ms, 'max_records': max_records})
        if self._batches:
            return {'tp-0': self._batches.pop(0)}
        if self.stream is not None:
            self.stream._stopped = True  # type: ignore[attr-defined]
        return {}

    def commit(self) -> None:
        self.events.append('commit')
        self.commits += 1
        if self._commit_errors:
            error = self._commit_errors.pop(0)
            if error is not None:
                raise error

    def close(self) -> None:
        self.events.append('close')
        self.closed = True


def _osprey_envelope(action_id: int, action_name: str, payload: dict) -> bytes:
    return json.dumps(
        {
            'send_time': '2024-01-01T12:00:00Z',
            'data': {
                'action_id': action_id,
                'action_name': action_name,
                'data': payload,
                'secret_data': {},
                'encoding': 'UTF8',
            },
        }
    ).encode('utf-8')


def test_decode_maps_osprey_envelope_to_action() -> None:
    value = _osprey_envelope(123, 'operation#create', {'did': 'did:plc:abc', 'message': 'hello'})

    action = AsyncKafkaInputStream.decode(value)

    assert action.action_id == 123
    assert action.action_name == 'operation#create'
    assert action.data == {'did': 'did:plc:abc', 'message': 'hello'}
    assert action.timestamp.year == 2024


def test_decode_coerces_string_action_id() -> None:
    value = _osprey_envelope('456', 'identity', {})
    raw = json.loads(value)
    raw['data']['action_id'] = '456'
    action = AsyncKafkaInputStream.decode(json.dumps(raw).encode('utf-8'))
    assert action.action_id == 456


async def test_gen_yields_decoded_actions_then_stops() -> None:
    records = [
        _FakeRecord(_osprey_envelope(1, 'operation#create', {'message': 'a'})),
        _FakeRecord(_osprey_envelope(2, 'operation#create', {'message': 'b'})),
    ]
    consumer = _FakeConsumer([records])
    stream = AsyncKafkaInputStream(consumer, poll_timeout_ms=1, max_records=10)

    collected: list[int] = []
    async for ctx in stream:
        assert isinstance(ctx, NoopAckingContext)
        with ctx as action:
            collected.append(action.action_id)
        if len(collected) == 2:
            await stream.stop()
            break

    assert collected == [1, 2]
    assert consumer.closed is True


async def test_commits_once_after_batch_is_processed() -> None:
    records = [
        _FakeRecord(_osprey_envelope(1, 'operation#create', {'message': 'a'})),
        _FakeRecord(_osprey_envelope(2, 'operation#create', {'message': 'b'})),
    ]
    consumer = _FakeConsumer([records])
    stream = AsyncKafkaInputStream(consumer, poll_timeout_ms=1)
    consumer.stream = stream

    async for ctx in stream:
        with ctx as action:
            consumer.events.append(f'action:{action.action_id}')

    assert consumer.events == ['poll', 'action:1', 'action:2', 'commit', 'poll']
    assert consumer.commits == 1
    assert consumer.poll_calls == [
        {'timeout_ms': 1, 'max_records': 1},
        {'timeout_ms': 1, 'max_records': 1},
    ]


async def test_gen_polls_again_after_rejected_commit_and_commits_later() -> None:
    consumer = _FakeConsumer(
        [
            [_FakeRecord(_osprey_envelope(1, 'operation#create', {'message': 'a'}))],
            [_FakeRecord(_osprey_envelope(2, 'operation#create', {'message': 'b'}))],
        ],
        commit_errors=[CommitFailedError('offset commit rejected: generation fenced')],
    )
    stream = AsyncKafkaInputStream(consumer, poll_timeout_ms=1)
    consumer.stream = stream

    collected: list[int] = []
    async for ctx in stream:
        with ctx as action:
            collected.append(action.action_id)

    assert collected == [1, 2]
    assert consumer.events == ['poll', 'commit', 'poll', 'commit', 'poll']
    assert consumer.commits == 2


async def test_kafka_commit_error_propagates() -> None:
    broker_error = KafkaError('broker reverted the offset commit')
    consumer = _FakeConsumer(
        [[_FakeRecord(_osprey_envelope(1, 'operation#create', {'message': 'a'}))]],
        commit_errors=[broker_error],
    )
    stream = AsyncKafkaInputStream(consumer, poll_timeout_ms=1)
    consumer.stream = stream

    collected: list[int] = []
    with pytest.raises(KafkaError) as excinfo:
        async for ctx in stream:
            with ctx as action:
                collected.append(action.action_id)

    assert excinfo.value is broker_error
    assert collected == [1]
    assert consumer.commits == 1


async def test_kafka_repeated_rebalance_and_stop() -> None:
    consumer = _FakeConsumer(
        [
            [_FakeRecord(_osprey_envelope(1, 'operation#create', {'message': 'a'}))],
            [_FakeRecord(_osprey_envelope(2, 'operation#create', {'message': 'b'}))],
            [_FakeRecord(_osprey_envelope(3, 'operation#create', {'message': 'c'}))],
        ],
        commit_errors=[
            CommitFailedError('rebalance fenced the consumer'),
            CommitFailedError('rebalance fenced the consumer again'),
        ],
    )
    stream = AsyncKafkaInputStream(consumer, poll_timeout_ms=1)
    consumer.stream = stream

    collected: list[int] = []
    async for ctx in stream:
        with ctx as action:
            collected.append(action.action_id)
        if len(collected) == 3:
            await stream.stop()

    assert collected == [1, 2, 3]
    assert consumer.commits == 2
    assert consumer.closed is True
    assert consumer.events == ['poll', 'commit', 'poll', 'commit', 'poll', 'close']


async def test_stop_during_inflight_failed_commit_prevents_next_poll() -> None:
    commit_started = threading.Event()
    release_commit = threading.Event()
    order: list[str] = []

    class _BlockingCommitConsumer:
        def __init__(self) -> None:
            self.closed = False
            self.commits = 0

        def poll(self, timeout_ms: int = 0, max_records: int = 0) -> Mapping[str, Sequence[Any]]:
            order.append('poll')
            return {'tp-0': [_FakeRecord(_osprey_envelope(1, 'operation#create', {'message': 'a'}))]}

        def commit(self) -> None:
            order.append('commit')
            self.commits += 1
            commit_started.set()
            release_commit.wait(2.0)
            raise CommitFailedError('offset commit rejected: generation fenced')

        def close(self) -> None:
            order.append('close')
            self.closed = True

    consumer = _BlockingCommitConsumer()
    stream = AsyncKafkaInputStream(consumer, poll_timeout_ms=1, max_records=1)
    generator = stream.__aiter__()
    ctx = await asyncio.wait_for(generator.__anext__(), timeout=2)
    with ctx as action:
        assert action.action_id == 1

    anext_task = asyncio.create_task(generator.__anext__())
    await asyncio.get_running_loop().run_in_executor(None, commit_started.wait, 2.0)

    stop_task = asyncio.create_task(stream.stop())
    release_commit.set()
    with pytest.raises(StopAsyncIteration):
        await asyncio.wait_for(anext_task, timeout=2)
    await asyncio.wait_for(stop_task, timeout=2)

    assert consumer.commits == 1
    assert consumer.closed is True
    assert order == ['poll', 'commit', 'close']


@pytest.mark.parametrize('max_records', [0, -3, True, 1.5, '2', None])
def test_constructor_rejects_invalid_max_records(max_records: object) -> None:
    with pytest.raises(ValueError, match='max_records'):
        AsyncKafkaInputStream(_FakeConsumer([]), poll_timeout_ms=1, max_records=max_records)


async def test_stop_does_not_close_consumer_during_inflight_poll() -> None:
    """stop() must not close() the (thread-unsafe) consumer while a poll() is in
    flight. All consumer ops share one worker thread, so close() is queued behind
    the active poll and can only run once it returns."""
    poll_entered = threading.Event()
    release_poll = threading.Event()
    order: list[str] = []

    class _BlockingConsumer:
        def __init__(self) -> None:
            self.closed = False

        def poll(self, timeout_ms: int = 0, max_records: int = 0) -> Mapping[str, Sequence[Any]]:
            order.append('poll_start')
            poll_entered.set()
            release_poll.wait(2.0)
            order.append('poll_end')
            return {}

        def commit(self) -> None:
            order.append('commit')

        def close(self) -> None:
            order.append('close')
            self.closed = True

    consumer = _BlockingConsumer()
    stream = AsyncKafkaInputStream(consumer, poll_timeout_ms=1, max_records=1)
    anext_task = asyncio.create_task(stream.__aiter__().__anext__())

    await asyncio.get_running_loop().run_in_executor(None, poll_entered.wait, 2.0)

    stop_task = asyncio.create_task(stream.stop())
    await asyncio.sleep(0.05)
    assert 'close' not in order, 'close() ran concurrently with an in-flight poll()'

    release_poll.set()
    with pytest.raises(StopAsyncIteration):
        await anext_task
    await stop_task

    assert consumer.closed
    assert order.index('poll_end') < order.index('close')


async def test_gen_skips_malformed_record_and_continues() -> None:
    records = [
        _FakeRecord(b'not-json'),
        _FakeRecord(_osprey_envelope(7, 'operation#create', {'message': 'ok'})),
    ]
    consumer = _FakeConsumer([records])
    stream = AsyncKafkaInputStream(consumer, poll_timeout_ms=1, max_records=10)

    collected: list[int] = []
    async for ctx in stream:
        with ctx as action:
            collected.append(action.action_id)
        await stream.stop()
        break

    assert collected == [7]
