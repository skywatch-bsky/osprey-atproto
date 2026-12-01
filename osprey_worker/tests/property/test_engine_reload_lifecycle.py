"""Reload histories with explicit compile gates and an independent applied-version model."""

import asyncio
from dataclasses import dataclass
from unittest.mock import patch

from hypothesis import example, given
from hypothesis import strategies as st
from osprey.async_worker.engine import AsyncOspreyEngine


@dataclass(frozen=True)
class Sources:
    version: int

    def hash(self) -> str:
        return f'version-{self.version}'


@dataclass(frozen=True)
class Validated:
    sources: Sources


@dataclass(frozen=True)
class Graph:
    validated_sources: Validated


class Provider:
    def __init__(self) -> None:
        self.version = 0
        self.applied: list[str] = []

    def get_current_sources(self) -> Sources:
        return Sources(self.version)

    def mark_sources_applied(self, value: str) -> None:
        self.applied.append(value)


class ConfigHandler:
    def __init__(self, engine: AsyncOspreyEngine) -> None:
        self.engine = engine
        self.dispatched: list[Validated] = []

    def dispatch_config(self, sources: Validated) -> None:
        assert self.engine.execution_graph.validated_sources is sources
        self.dispatched.append(sources)


class Exporter:
    def __init__(self) -> None:
        self.fail = False
        self.sent: list[Validated] = []

    def send(self, sources: Validated) -> None:
        self.sent.append(sources)
        if self.fail:
            raise RuntimeError('injected exporter failure')


@given(history=st.lists(st.tuples(st.integers(0, 4), st.booleans(), st.booleans()), max_size=20))
@example(history=[(1, False, False), (2, True, False), (2, False, True), (0, False, False)])
def test_reload_is_atomic_and_recovers_after_compile_or_export_failure(
    history: list[tuple[int, bool, bool]],
) -> None:
    async def run() -> None:
        # Bypass construction's real compiler/thread pool/GC; exercise the production reload method.
        engine = object.__new__(AsyncOspreyEngine)
        provider = Provider()
        exporter = Exporter()
        initial = Graph(Validated(Sources(0)))
        engine._execution_graph = initial
        engine._sources_provider = provider
        handler = ConfigHandler(engine)
        engine._config_subkey_handler = handler
        engine._validation_result_exporter = exporter
        expected_hashes: list[str] = []
        expected_graph = initial
        snapshots: list[Graph] = []
        snapshot_versions: list[int] = []
        applied_version = 0
        with (
            patch.object(engine, '_break_old_graph_cycles') as cleanup,
            patch.object(engine, '_freeze_resident_graph') as freeze,
            patch('osprey.async_worker.engine.metrics.increment') as increment,
        ):
            for version, compile_fails, export_fails in history:
                provider.version = version
                exporter.fail = export_fails
                entered = asyncio.Event()
                release = asyncio.Event()
                replacement = Graph(Validated(Sources(version)))

                async def compile_graph() -> Graph:
                    entered.set()
                    await release.wait()
                    if compile_fails:
                        raise RuntimeError('injected compile failure')
                    return replacement

                snapshots.append(expected_graph)
                snapshot_versions.append(applied_version)
                before = len(expected_hashes)
                with patch.object(engine, 'compile_execution_graph', compile_graph):
                    task = asyncio.create_task(engine._handle_updated_sources())
                    try:
                        await asyncio.wait_for(entered.wait(), timeout=2)
                        assert engine.execution_graph is expected_graph
                        assert len(provider.applied) == before
                        assert len(handler.dispatched) == before
                        release.set()
                        await asyncio.wait_for(task, timeout=2)
                    finally:
                        if not task.done():
                            task.cancel()
                            await asyncio.gather(task, return_exceptions=True)
                if not compile_fails:
                    cleanup.assert_called_with(expected_graph, replacement)
                    expected_graph = replacement
                    applied_version = version
                    expected_hashes.append(f'version-{version}')
                assert engine.execution_graph is expected_graph
                assert provider.applied == expected_hashes
                assert [s.sources.hash() for s in handler.dispatched] == expected_hashes
                assert [s.sources.hash() for s in exporter.sent] == expected_hashes
                assert cleanup.call_count == len(expected_hashes)
                assert freeze.call_count == len(expected_hashes)
            assert increment.call_count == sum(fails for _, fails, _ in history)
            # Earlier readers retain graph references even as new readers observe replacements.
            assert [graph.validated_sources.sources.version for graph in snapshots] == snapshot_versions

    asyncio.run(run())
