"""Async input streams for the async worker."""

import abc
import asyncio
import functools
import json
import logging
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING, Any, Protocol, TypeVar

from osprey.engine.executor.execution_context import Action
from osprey.worker.lib.utils.dates import parse_go_timestamp
from osprey.worker.sinks.utils.acking_contexts_base import BaseAckingContext, NoopAckingContext

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Mapping, Sequence

_T = TypeVar('_T')

logger = logging.getLogger(__name__)


class AsyncBaseInputStream[T](abc.ABC):
    """Async version of BaseInputStream. Uses async iteration."""

    def __aiter__(self) -> AsyncIterator[_T]:
        return self._gen()

    @abc.abstractmethod
    async def _gen(self) -> AsyncIterator[_T]:
        raise NotImplementedError
        yield

    async def stop(self) -> None:
        pass


class AsyncStaticInputStream(AsyncBaseInputStream[_T]):
    """An async input stream that returns a static list, until exhausted. For testing."""

    def __init__(self, items: Sequence[_T]):
        self._items = deque(items)

    async def _gen(self) -> AsyncIterator[_T]:
        for item in self._items:
            yield item


class _PollableConsumer(Protocol):
    """The slice of kafka.KafkaConsumer this stream needs.

    Declaring it as a Protocol keeps this module free of a hard `kafka` import
    and makes the stream trivially testable with a fake consumer.
    """

    def poll(self, timeout_ms: int = ..., max_records: int = ...) -> Mapping[Any, Sequence[Any]]: ...

    def commit(self) -> None: ...

    def close(self) -> None: ...


class AsyncKafkaInputStream(AsyncBaseInputStream[BaseAckingContext[Action]]):
    """Consume Osprey-format actions from Kafka on the asyncio event loop.

    Decodes the Osprey action envelope:
    ``{"send_time": ..., "data": {"action_id", "action_name", "data": {...}}}``.

    kafka-python's consumer is blocking, so each poll runs in a worker thread
    via ``asyncio.to_thread``; the loop stays responsive and the bounded poll
    timeout lets ``stop()`` interrupt between polls. The consumer is injected so
    this module needs neither the kafka client nor a live broker to test.

    Offsets are committed manually, once per polled batch, only after every
    record in that batch has been handed back to (and processed by) the
    consumer of this generator. With ``enable_auto_commit=False`` this gives
    at-least-once delivery: a crash mid-batch reprocesses the batch rather than
    losing actions to an offset that was auto-committed before processing.

    A post-batch commit rejected with ``kafka.errors.CommitFailedError`` (the
    client left its group during a rebalance and the next poll rejoins) is
    logged as a warning and the loop returns to polling; every record of the
    rejected batch was already processed, so duplicates are possible but not
    guaranteed. Any other commit error propagates.
    """

    def __init__(
        self,
        consumer: _PollableConsumer,
        poll_timeout_ms: int = 1000,
        max_records: int = 1,
    ):
        if isinstance(max_records, bool) or max_records < 1:
            raise ValueError(f'max_records must be a positive integer, got {max_records!r}')
        self._consumer = consumer
        self._poll_timeout_ms = poll_timeout_ms
        self._max_records = max_records
        self._stopped = False
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='async-kafka-consumer')

    async def _run_on_consumer(self, fn: Callable[[], Any]) -> Any:
        return await asyncio.get_running_loop().run_in_executor(self._executor, fn)

    @staticmethod
    def decode(record_value: Any) -> Action:
        """Decode a Kafka record value (bytes/str) into an Action."""
        data = json.loads(record_value)
        action_data = data['data']
        return Action(
            action_id=int(action_data['action_id']),
            action_name=action_data['action_name'],
            data=action_data['data'],
            timestamp=parse_go_timestamp(data['send_time']),
        )

    async def _gen(self) -> AsyncIterator[BaseAckingContext[Action]]:
        from kafka.errors import CommitFailedError

        while not self._stopped:
            batches = await self._run_on_consumer(
                functools.partial(
                    self._consumer.poll,
                    timeout_ms=self._poll_timeout_ms,
                    max_records=self._max_records,
                )
            )
            for records in batches.values():
                for record in records:
                    try:
                        action = self.decode(record.value)
                    except Exception:
                        logger.exception('Error decoding Kafka record; skipping')
                        continue
                    yield NoopAckingContext(action)
            if batches and not self._stopped:
                try:
                    await self._run_on_consumer(self._consumer.commit)
                except CommitFailedError:
                    logger.warning(
                        'Kafka offset commit rejected after a group rebalance; returning to polling. '
                        'Records from the rejected batch were already processed and may be processed again.'
                    )

    async def stop(self) -> None:
        self._stopped = True
        try:
            await self._run_on_consumer(self._consumer.close)
        finally:
            self._executor.shutdown(wait=False)
