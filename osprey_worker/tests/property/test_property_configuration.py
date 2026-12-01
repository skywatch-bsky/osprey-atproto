"""Smoke checks for the worker property-test infrastructure."""

import asyncio
import importlib

import pytest
from hypothesis import settings
from osprey.worker.lib.singletons import CONFIG

from .async_harness import WATCHDOG_SECONDS, bounded, release_and_drain

TARGET_MODULES = (
    'osprey.async_worker.executor',
    'osprey.engine.executor.execution_plan',
    'osprey.engine.executor.execution_graph',
    'osprey.engine.executor.execution_context',
    'osprey.async_worker.lib.external_service',
    'osprey.async_worker.sinks.sink.output_sink',
    'osprey.async_worker.sinks.sink.input_stream',
    'osprey.async_worker.sinks.sink.rules_sink',
    'osprey.async_worker.lib.publisher',
    'osprey.async_worker.engine',
    'osprey.engine.udf.arguments',
    'osprey.engine.udf.rvalue_type_checker',
)


def test_worker_property_profiles_are_registered() -> None:
    assert settings.get_profile('routine').max_examples == 50
    assert settings.get_profile('discovery').max_examples == 500
    assert settings.get_profile('routine').suppress_health_check == ()
    assert settings.get_profile('discovery').suppress_health_check == ()


@pytest.mark.parametrize('module_name', TARGET_MODULES)
def test_worker_property_target_inventory(module_name: str) -> None:
    assert importlib.import_module(module_name).__name__ == module_name


def test_worker_property_configuration_is_local() -> None:
    assert CONFIG.instance()._config_dict == {}


@pytest.mark.asyncio
async def test_async_harness_watchdog_fails_promptly() -> None:
    gate = asyncio.Event()
    with pytest.raises(TimeoutError):
        await bounded(gate.wait(), timeout=WATCHDOG_SECONDS / 10)


@pytest.mark.asyncio
async def test_async_harness_cleanup_releases_and_drains() -> None:
    gate = asyncio.Event()
    task = asyncio.create_task(gate.wait())
    await release_and_drain((task,), release=(gate.set,))
    assert task.done()
