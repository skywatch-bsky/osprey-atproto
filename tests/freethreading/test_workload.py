import asyncio
import importlib
import sys
import sysconfig
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, get_ident

from osprey.async_worker.lib.external_service import AsyncExternalService, ExternalServiceAccessor
from osprey.engine.utils.graph import Graph


def test_free_threaded_imports() -> None:
    assert sysconfig.get_config_var('Py_GIL_DISABLED') == 1
    assert not sys._is_gil_enabled()
    for name in (
        'pytest',
        'result',
        'osprey.worker.lib.singleton',
        'osprey.engine.utils.graph',
        'osprey.async_worker.lib.external_service',
    ):
        importlib.import_module(name)
        assert not sys._is_gil_enabled(), name


def test_independent_graphs_compile_on_multiple_threads() -> None:
    entry = Barrier(8, timeout=5)

    def compile_graph(size: int) -> tuple[bool, int]:
        entry.wait()
        graph = Graph[int]()
        for node in range(1, size):
            graph.add_edge(node, node - 1)
        return list(graph.topological_sort()) == list(range(size)), get_ident()

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(compile_graph, [100] * 64))

    assert all(compiled for compiled, _thread_id in results)
    assert len({thread_id for _compiled, thread_id in results}) > 1


def test_async_cache_deduplicates_concurrent_reads() -> None:
    class Service(AsyncExternalService[str, str]):
        def __init__(self) -> None:
            self.calls = 0
            self.release = asyncio.Event()

        async def get_from_service(self, key: str) -> str:
            self.calls += 1
            await self.release.wait()
            return key.upper()

    async def workload() -> None:
        service = Service()
        accessor = ExternalServiceAccessor(service)
        reads = [asyncio.create_task(accessor.get('shared')) for _ in range(100)]
        service.release.set()
        assert await asyncio.gather(*reads) == ['SHARED'] * 100
        assert service.calls == 1
        assert await accessor.get('shared') == 'SHARED'
        assert service.calls == 1

    asyncio.run(workload())
    assert not sys._is_gil_enabled()
