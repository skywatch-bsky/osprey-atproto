"""Minimal async worker CLI.

Uses asyncio event loop. Supports static rules files.
"""

import asyncio
import contextlib
import json
import logging
import signal
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

import click
from osprey.async_worker.adaptor.interfaces import AsyncBaseOutputSink  # noqa: TC002  # annotation runtime-resolved (get_type_hints)
from osprey.async_worker.engine import AsyncOspreyEngine
from osprey.async_worker.sinks.sink.input_stream import (
    AsyncBaseInputStream,
    AsyncKafkaInputStream,
    AsyncStaticInputStream,
)
from osprey.async_worker.sinks.sink.output_sink import AsyncStdoutOutputSink
from osprey.async_worker.sinks.sink.rules_sink import AsyncRulesSink
from osprey.engine.ast.sources import Sources
from osprey.engine.executor.execution_context import Action
from osprey.engine.executor.udf_execution_helpers import UDFHelpers
from osprey.engine.udf.registry import UDFRegistry
from osprey.worker.lib.config import Config  # noqa: TC002  # annotation runtime-resolved (get_type_hints)
from osprey.worker.lib.instruments import set_worker_type_tag
from osprey.worker.lib.osprey_shared.logging import get_logger
from osprey.worker.lib.singletons import CONFIG
from osprey.worker.lib.sources_provider_base import StaticSourcesProvider
from osprey.worker.sinks.utils.acking_contexts_base import BaseAckingContext, NoopAckingContext

if TYPE_CHECKING:
    from collections.abc import AsyncIterator


logger = get_logger(__name__)

_GRACEFUL_SHUTDOWN_SECONDS = 10.0


def init_config() -> Config:
    config = CONFIG.instance()
    config.configure_from_env()
    set_worker_type_tag('async')
    return config


def bootstrap_stdlib_engine(rules_path: str) -> tuple[AsyncOspreyEngine, UDFHelpers]:
    """Bootstrap engine with only stdlib UDFs — no external plugins, no Postgres, no labels.

    This avoids loading example_plugins or any third-party plugins that require database connections.
    It registers no native async UDFs, so native timeout configuration does not apply.
    """
    from osprey.engine.ast_validator import ValidatorRegistry
    from osprey.worker._stdlibplugin.udf_register import register_udfs as stdlib_register_udfs
    from osprey.worker._stdlibplugin.validator_regsiter import (
        register_ast_validators as stdlib_register_validators,
    )

    udf_helpers = UDFHelpers()
    udfs = stdlib_register_udfs()
    udf_registry = UDFRegistry.with_udfs(*udfs)

    validators = stdlib_register_validators()
    registry = ValidatorRegistry.get_instance()
    for validator in validators:
        registry.register_to_instance(validator)

    sources_provider = StaticSourcesProvider(sources=Sources.from_path(Path(rules_path)))

    engine = AsyncOspreyEngine(
        sources_provider=sources_provider,
        udf_registry=udf_registry,
    )

    return engine, udf_helpers


def bootstrap_plugin_engine(
    rules_path: str,
) -> tuple[AsyncOspreyEngine, UDFHelpers, AsyncBaseOutputSink]:
    """Bootstrap the async engine with all async plugins loaded.

    Loads UDFs, AST validators, and output sinks from the ``osprey_async_plugin``
    entry-point group (plus the first-party async stdlib plugin). The output
    sink is whatever the plugins register.
    """
    from osprey.async_worker.adaptor.plugin_manager import (
        bootstrap_async_ast_validators,
        bootstrap_async_output_sinks,
        bootstrap_async_udfs,
    )

    config = CONFIG.instance()
    bootstrap_async_ast_validators()
    udf_registry, udf_helpers = bootstrap_async_udfs(config)

    sources_provider = StaticSourcesProvider(sources=Sources.from_path(Path(rules_path)))
    engine = AsyncOspreyEngine(sources_provider=sources_provider, udf_registry=udf_registry)

    output_sink: AsyncBaseOutputSink = bootstrap_async_output_sinks(config)
    if not getattr(output_sink, '_sinks', None):
        logger.warning(
            'No async output sink was registered by any osprey_async_plugin; '
            'falling back to the stdout sink so execution results are not silently dropped.'
        )
        output_sink = AsyncStdoutOutputSink()
    return engine, udf_helpers, output_sink


class AsyncFileInputStream(AsyncBaseInputStream[BaseAckingContext[Action]]):
    """Read actions from a JSON file. Each line is a JSON action object."""

    def __init__(self, path: str):
        self._path = path

    async def _gen(self) -> AsyncIterator[BaseAckingContext[Action]]:
        with open(self._path) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                data = json.loads(line)
                action = Action(
                    action_id=data.get('id', 0),
                    action_name=data.get('name', 'unknown'),
                    data=data.get('data', {}),
                    timestamp=datetime.now(UTC),
                )
                yield NoopAckingContext(action)


_KAFKA_MAX_POLL_INTERVAL_MS_ENV_KEY = 'OSPREY_KAFKA_MAX_POLL_INTERVAL_MS'
_KAFKA_MAX_RECORDS_ENV_KEY = 'OSPREY_KAFKA_MAX_RECORDS'
_DEFAULT_KAFKA_MAX_POLL_INTERVAL_MS = 300_000
_DEFAULT_KAFKA_MAX_RECORDS = 1


def _positive_int_setting(key: str, default: int) -> int:
    value = CONFIG.instance().get_int(key, default)
    if isinstance(value, bool) or value < 1:
        raise ValueError(f'{key} must be a positive integer, got {value!r}')
    return value


def build_kafka_input_stream(
    topic: str,
    bootstrap_servers: str,
    group_id: str | None,
    offset_reset: str,
) -> AsyncKafkaInputStream:
    """Build a Kafka-backed async input stream.

    Uses the plain kafka-python consumer (an unpatched consumer is fine here);
    the async worker polls it off the event loop.
    The envelope shape matches the sync worker's KafkaInputStream.
    """
    max_poll_interval_ms = _positive_int_setting(
        _KAFKA_MAX_POLL_INTERVAL_MS_ENV_KEY, _DEFAULT_KAFKA_MAX_POLL_INTERVAL_MS
    )
    max_records = _positive_int_setting(_KAFKA_MAX_RECORDS_ENV_KEY, _DEFAULT_KAFKA_MAX_RECORDS)

    from kafka import KafkaConsumer

    consumer = KafkaConsumer(
        topic,
        bootstrap_servers=[s.strip() for s in bootstrap_servers.split(',') if s.strip()],
        group_id=group_id,
        auto_offset_reset=offset_reset,
        enable_auto_commit=False,
        max_poll_interval_ms=max_poll_interval_ms,
        max_poll_records=max_records,
    )
    return AsyncKafkaInputStream(consumer, max_records=max_records)


async def _run_worker(rules_sink: AsyncRulesSink) -> None:
    loop = asyncio.get_running_loop()
    stop_event = asyncio.Event()

    def _signal_handler():
        logger.info('Received shutdown signal')
        stop_event.set()

    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, _signal_handler)

    sink_task = asyncio.create_task(rules_sink.run())

    stop_task = asyncio.create_task(stop_event.wait())
    await asyncio.wait([sink_task, stop_task], return_when=asyncio.FIRST_COMPLETED)

    if not stop_task.done():
        stop_task.cancel()

    sink_error: BaseException | None = None
    if sink_task.done():
        sink_error = sink_task.exception()
        await rules_sink.stop()
    else:

        async def _stop_and_drain() -> None:
            await rules_sink.stop()
            await sink_task

        drain = asyncio.ensure_future(_stop_and_drain())
        try:
            await asyncio.wait_for(asyncio.shield(drain), timeout=_GRACEFUL_SHUTDOWN_SECONDS)
        except TimeoutError:
            logger.warning('Graceful shutdown exceeded %ss; cancelling', _GRACEFUL_SHUTDOWN_SECONDS)
            drain.cancel()
            sink_task.cancel()
            for task in (drain, sink_task):
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        except Exception:
            pass
        if sink_task.done() and not sink_task.cancelled():
            sink_error = sink_task.exception()

    if sink_error is not None:
        logger.error('Async worker sink task failed', exc_info=sink_error)
        raise sink_error

    logger.info('Async worker shutdown complete')


@click.group()
def cli() -> None:
    pass


@cli.command()
@click.option(
    '--rules-path', type=click.Path(exists=True), required=True, help='Path to rules directory'
)
@click.option(
    '--input-file', type=click.Path(exists=True), default=None, help='Path to JSONL input file'
)
@click.option('--max-concurrent', type=int, default=12, help='Max concurrent async UDF executions')
@click.option(
    '--with-plugins', is_flag=True, default=False, help='Load all plugins (requires external services)'
)
@click.option(
    '--input-source',
    type=click.Choice(['file', 'kafka']),
    default='file',
    help='Where actions come from: a JSONL file or a Kafka topic.',
)
@click.option(
    '--kafka-topic',
    default='osprey.actions_input',
    help='Kafka topic to consume (--input-source kafka).',
)
@click.option(
    '--kafka-bootstrap-servers',
    default='localhost:9092',
    help='Comma-separated Kafka bootstrap servers (--input-source kafka).',
)
@click.option('--kafka-group-id', default=None, help='Kafka consumer group id (--input-source kafka).')
@click.option(
    '--kafka-offset-reset',
    type=click.Choice(['latest', 'earliest']),
    default='latest',
    help='Where to start consuming when no committed offset exists.',
)
def run(
    rules_path: str,
    input_file: str | None,
    max_concurrent: int,
    with_plugins: bool,
    input_source: str,
    kafka_topic: str,
    kafka_bootstrap_servers: str,
    kafka_group_id: str | None,
    kafka_offset_reset: str,
) -> None:
    """Run the async rules worker with a static rules file and optional input file."""
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s: %(message)s')
    logger.info('Starting async osprey worker (Phase 0)')
    logger.info(f'Rules path: {rules_path}')
    logger.info(f'Max concurrent UDFs: {max_concurrent}')

    init_config()

    engine: AsyncOspreyEngine
    output_sink: AsyncBaseOutputSink
    if with_plugins:
        engine, udf_helpers, output_sink = bootstrap_plugin_engine(rules_path)
    else:
        engine, udf_helpers = bootstrap_stdlib_engine(rules_path)
        output_sink = AsyncStdoutOutputSink()

    input_stream: AsyncBaseInputStream[BaseAckingContext[Action]]
    if input_source == 'kafka':
        logger.info(f'Consuming from Kafka topic {kafka_topic!r} at {kafka_bootstrap_servers}')
        input_stream = build_kafka_input_stream(
            topic=kafka_topic,
            bootstrap_servers=kafka_bootstrap_servers,
            group_id=kafka_group_id,
            offset_reset=kafka_offset_reset,
        )
    elif input_file:
        input_stream = AsyncFileInputStream(input_file)
    else:
        input_stream = AsyncStaticInputStream([])

    rules_sink = AsyncRulesSink(
        engine=engine,
        input_stream=input_stream,
        output_sink=output_sink,
        udf_helpers=udf_helpers,
        max_concurrent_udfs=max_concurrent,
    )

    asyncio.run(_run_worker(rules_sink))


if __name__ == '__main__':
    cli()
