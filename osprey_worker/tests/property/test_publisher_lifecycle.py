"""Generated histories for the publisher's current transport contract."""

import asyncio
from collections import Counter
from unittest.mock import patch

from hypothesis import example, given
from hypothesis import strategies as st
from osprey.async_worker.lib.publisher import AsyncPubSubPublisher


class RecordingPublisher(AsyncPubSubPublisher):
    def __init__(self, max_messages: int) -> None:
        with patch('osprey.async_worker.lib.publisher.pubsub_v1.PublisherClient'):
            super().__init__('project', 'topic', max_messages=max_messages, max_latency_seconds=3600)
        self.batches: asyncio.Queue[list[bytes]] = asyncio.Queue()

    async def _flush_batch(self, batch: list[bytes]) -> None:
        self.batches.put_nowait(batch)


@given(
    chunks=st.lists(st.lists(st.binary(max_size=12), min_size=1, max_size=10), max_size=12),
    limit=st.integers(min_value=1, max_value=8),
)
@example(chunks=[], limit=1)
@example(chunks=[[b'a', b'a', b'b'], [b'c']], limit=2)
def test_active_publish_histories_preserve_fifo_and_multiplicity(chunks: list[list[bytes]], limit: int) -> None:
    async def run() -> None:
        publisher = RecordingPublisher(limit)
        expected: list[bytes] = []
        observed: list[bytes] = []
        try:
            for chunk in chunks:
                for payload in chunk:
                    publisher.publish_bytes(payload)
                expected.extend(chunk)
                while len(observed) < len(expected):
                    batch = await asyncio.wait_for(publisher.batches.get(), timeout=2)
                    assert 1 <= len(batch) <= limit
                    observed.extend(batch)
                assert observed == expected
                assert Counter(observed) == Counter(expected)
            await publisher.stop()
            await publisher.stop()
            assert publisher._queue.empty()
            assert publisher._flush_task is None or publisher._flush_task.done()
        finally:
            await publisher.stop()

    asyncio.run(run())


class ObservableQueue(asyncio.Queue[bytes]):
    def __init__(self) -> None:
        super().__init__()
        self.waiting = asyncio.Event()

    async def get(self) -> bytes:
        self.waiting.set()
        return await super().get()


@given(payloads=st.lists(st.binary(max_size=12), max_size=20))
def test_stop_drains_messages_queued_while_flush_loop_is_waiting(payloads: list[bytes]) -> None:
    async def run() -> None:
        publisher = RecordingPublisher(3)
        queue = ObservableQueue()
        publisher._queue = queue
        publisher._ensure_started()
        try:
            await asyncio.wait_for(queue.waiting.wait(), timeout=2)
            for payload in payloads:
                publisher.publish_bytes(payload)
            await publisher.stop()
            delivered: list[bytes] = []
            while not publisher.batches.empty():
                delivered.extend(publisher.batches.get_nowait())
            assert delivered == payloads
            assert queue.empty()
        finally:
            await publisher.stop()

    asyncio.run(run())


class PublishFuture:
    def __init__(self, fails: bool) -> None:
        self.fails = fails
        self.waits = 0

    def result(self, timeout: int) -> str:
        assert timeout == 35
        self.waits += 1
        if self.fails:
            raise RuntimeError('injected delivery failure')
        return 'message-id'


class RecordingClient:
    def __init__(self, failures: list[bool]) -> None:
        self.futures = [PublishFuture(fails) for fails in failures]
        self.payloads: list[bytes] = []

    def publish(self, topic: str, payload: bytes, **kwargs: object) -> PublishFuture:
        assert topic == 'projects/project/topics/topic'
        self.payloads.append(payload)
        return self.futures[len(self.payloads) - 1]


@given(failures=st.lists(st.booleans(), max_size=25))
def test_future_failures_do_not_skip_later_results(failures: list[bool]) -> None:
    publisher = RecordingPublisher(5)
    client = RecordingClient(failures)
    publisher._client = client
    payloads = [str(index).encode() for index in range(len(failures))]
    with patch('osprey.async_worker.lib.publisher.metrics.increment') as increment:
        publisher._sync_flush(payloads)
    names = Counter(call.args[0] for call in increment.call_args_list)
    assert client.payloads == payloads
    assert [future.waits for future in client.futures] == [1] * len(failures)
    assert names['async_pubsub_publisher.publish.attempt'] == len(failures)
    assert names['async_pubsub_publisher.publish.failure'] == sum(failures)
    assert names['async_pubsub_publisher.publish.success'] == len(failures) - sum(failures)


@given(payload=st.binary(max_size=30))
def test_current_publish_after_stop_queues_without_restarting(payload: bytes) -> None:
    """Characterization only: the API does not specify whether reuse should be allowed."""

    async def run() -> None:
        publisher = RecordingPublisher(1)
        publisher.publish_bytes(b'initial')
        assert await asyncio.wait_for(publisher.batches.get(), timeout=2) == [b'initial']
        await publisher.stop()
        stopped_task = publisher._flush_task
        publisher.publish_bytes(payload)
        assert publisher._flush_task is stopped_task
        assert stopped_task is not None and stopped_task.done()
        assert publisher._queue.get_nowait() == payload
        await publisher.stop()

    asyncio.run(run())
