"""Singletons for the async worker.

Async counterpart of osprey.worker.lib.singletons: services that want a
process-wide ENGINE.instance() accessor for the async engine get one here.
"""

from pathlib import Path

from osprey.async_worker.adaptor.plugin_manager import (
    bootstrap_async_ast_validators,
    bootstrap_async_udfs,
)
from osprey.async_worker.engine import AsyncOspreyEngine
from osprey.engine.ast.sources import Sources
from osprey.worker.lib.singleton import Singleton
from osprey.worker.lib.singletons import CONFIG
from osprey.worker.lib.sources_provider_base import BaseSourcesProvider, StaticSourcesProvider


def _resolve_sources_provider() -> BaseSourcesProvider:
    config = CONFIG.instance()
    rules_path_str = config.get_optional_str('OSPREY_RULES_PATH')
    if rules_path_str:
        return StaticSourcesProvider(sources=Sources.from_path(Path(rules_path_str)))

    raise ValueError('OSPREY_RULES_PATH is not configured; the async engine requires rules on disk')


def _init_engine() -> AsyncOspreyEngine:
    """Factory for the ENGINE singleton.

    Bootstraps async UDFs + AST validators, builds a sources provider from
    config, and constructs an AsyncOspreyEngine.
    """
    config = CONFIG.instance()
    udf_registry, _udf_helpers = bootstrap_async_udfs(config=config)
    bootstrap_async_ast_validators()

    return AsyncOspreyEngine(
        sources_provider=_resolve_sources_provider(),
        udf_registry=udf_registry,
        should_yield_during_compilation=config.get_bool(
            'OSPREY_PERIODIC_YIELD_DURING_COMPILATION', False
        ),
    )


ENGINE: Singleton[AsyncOspreyEngine] = Singleton(_init_engine)
