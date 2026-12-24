"""Kafka poll controls loaded from the environment by ``build_kafka_input_stream``.

The builder reads ``OSPREY_KAFKA_MAX_POLL_INTERVAL_MS`` and
``OSPREY_KAFKA_MAX_RECORDS`` through the CONFIG singleton, validates positive
non-boolean integers before any consumer is constructed, and forwards the
values to the KafkaConsumer constructor and the stream's actual poll calls.
"""

import pytest
from osprey.async_worker.cli.main import build_kafka_input_stream
from osprey.async_worker.sinks.sink.input_stream import AsyncKafkaInputStream  # noqa: TC002  # annotation runtime-resolved (get_type_hints)
from osprey.worker.lib.singletons import CONFIG

_MAX_POLL_INTERVAL_KEY = 'OSPREY_KAFKA_MAX_POLL_INTERVAL_MS'
_MAX_RECORDS_KEY = 'OSPREY_KAFKA_MAX_RECORDS'


class _RecordingConsumer:
    def __init__(self, *args: object, **kwargs: object) -> None:
        self.args = args
        self.kwargs = kwargs
        self.poll_calls: list[dict[str, int]] = []
        self.stream: object = None

    def poll(self, timeout_ms: int = 0, max_records: int = 0) -> dict[str, list[object]]:
        self.poll_calls.append({'timeout_ms': timeout_ms, 'max_records': max_records})
        if self.stream is not None:
            self.stream._stopped = True  # type: ignore[attr-defined]
        return {}

    def commit(self) -> None:
        pass

    def close(self) -> None:
        pass


@pytest.fixture()
def constructed_consumers(monkeypatch: pytest.MonkeyPatch) -> list[_RecordingConsumer]:
    import kafka

    constructed: list[_RecordingConsumer] = []

    class _RecordedConsumer(_RecordingConsumer):
        def __init__(self, *args: object, **kwargs: object) -> None:
            super().__init__(*args, **kwargs)
            constructed.append(self)

    monkeypatch.setattr(kafka, 'KafkaConsumer', _RecordedConsumer)
    return constructed


def _reconfigure_from_env() -> None:
    CONFIG.instance().unconfigure_for_tests()
    CONFIG.instance().configure_from_env()


def _build() -> AsyncKafkaInputStream:
    return build_kafka_input_stream(
        topic='osprey.actions_input',
        bootstrap_servers='localhost:1',
        group_id='osprey-workers',
        offset_reset='latest',
    )


async def _first_poll_kwargs(stream: AsyncKafkaInputStream, consumer: object) -> dict[str, int]:
    consumer.stream = stream  # type: ignore[attr-defined]
    with pytest.raises(StopAsyncIteration):
        await stream.__aiter__().__anext__()
    return consumer.poll_calls[0]  # type: ignore[attr-defined]


async def test_kafka_poll_settings_defaults_and_overrides(
    monkeypatch: pytest.MonkeyPatch,
    constructed_consumers: list[_RecordingConsumer],
) -> None:
    monkeypatch.delenv(_MAX_POLL_INTERVAL_KEY, raising=False)
    monkeypatch.delenv(_MAX_RECORDS_KEY, raising=False)
    _reconfigure_from_env()

    stream = _build()
    assert constructed_consumers[0].kwargs['max_poll_interval_ms'] == 300000
    assert constructed_consumers[0].kwargs['max_poll_records'] == 1
    assert stream._max_records == 1
    assert await _first_poll_kwargs(stream, constructed_consumers[0]) == {
        'timeout_ms': 1000,
        'max_records': 1,
    }

    monkeypatch.setenv(_MAX_POLL_INTERVAL_KEY, '450000')
    monkeypatch.setenv(_MAX_RECORDS_KEY, '3')
    _reconfigure_from_env()

    stream = _build()
    assert constructed_consumers[1].kwargs['max_poll_interval_ms'] == 450000
    assert constructed_consumers[1].kwargs['max_poll_records'] == 3
    assert stream._max_records == 3
    assert await _first_poll_kwargs(stream, constructed_consumers[1]) == {
        'timeout_ms': 1000,
        'max_records': 3,
    }


@pytest.mark.parametrize('raw', ['true', 'false', 'True', 'abc', '', '0', '-5', '3.5'])
@pytest.mark.parametrize('key', [_MAX_POLL_INTERVAL_KEY, _MAX_RECORDS_KEY])
def test_kafka_poll_settings_reject_invalid_values(
    monkeypatch: pytest.MonkeyPatch,
    constructed_consumers: list[_RecordingConsumer],
    key: str,
    raw: str,
) -> None:
    monkeypatch.setenv(key, raw)
    _reconfigure_from_env()

    with pytest.raises((TypeError, ValueError), match=key):
        _build()

    assert constructed_consumers == []
