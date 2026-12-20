"""Unit tests for the async plugin glue (I/O mocked at module seams)."""

import asyncio
from importlib.metadata import entry_points
from unittest.mock import MagicMock

import register_async_plugins
from osprey.async_worker.adaptor.interfaces import AsyncBaseOutputSink
from osprey.engine.executor.execution_context import ExecutionResult
from osprey.engine.udf.base import UDFBase
from osprey.worker.sinks.sink.output_sink import BaseOutputSink


class _RecordingInnerSink(BaseOutputSink):
    """Stands in for a sync output sink; records push/stop calls."""

    def __init__(self) -> None:
        self.pushed: list[ExecutionResult] = []
        self.stopped = False

    def will_do_work(self, result: ExecutionResult) -> bool:
        return bool(self.pushed == [] and result.action.action_id % 2 == 0)

    def push(self, result: ExecutionResult) -> None:
        self.pushed.append(result)

    def stop(self) -> None:
        self.stopped = True


def _fake_result(action_id: int) -> ExecutionResult:
    action = MagicMock()
    action.action_id = action_id
    return ExecutionResult(extracted_features={}, action=action, effects={}, error_infos=[])


def test_to_thread_sink_delegates_push_via_executor() -> None:
    inner = _RecordingInnerSink()
    sink = register_async_plugins.ToThreadOutputSink(inner)

    result = _fake_result(action_id=2)
    asyncio.run(sink.push(result))

    assert inner.pushed == [result]
    asyncio.run(sink.stop())
    assert inner.stopped


def test_to_thread_sink_will_do_work_gates_push() -> None:
    inner = _RecordingInnerSink()
    sink = register_async_plugins.ToThreadOutputSink(inner)

    assert sink.will_do_work(_fake_result(action_id=2)) is True
    # action_id 2 was never pushed, but odd ids fail the fake gate
    assert sink.will_do_work(_fake_result(action_id=3)) is False


def test_wrapper_subclasses_pin_explicit_timeouts() -> None:
    # Native sinks pin 30s budgets (sync parity); the async runtime default is
    # 2s and must never silently tighten them. Kafka keeps the to_thread bridge.
    from output_sinks.async_clickhouse_execution_results_sink import AsyncClickhouseExecutionResultsSink
    from output_sinks.async_ozone_label_sink import AsyncOzoneLabelSink

    assert AsyncClickhouseExecutionResultsSink.timeout == 30.0
    assert AsyncOzoneLabelSink.timeout == 30.0
    assert register_async_plugins.KafkaOutputToThreadSink.timeout == 10.0
    for sink_cls in (
        AsyncClickhouseExecutionResultsSink,
        AsyncOzoneLabelSink,
        register_async_plugins.KafkaOutputToThreadSink,
    ):
        assert issubclass(sink_cls, AsyncBaseOutputSink)


def test_labels_helper_binding_uses_native_async_service() -> None:
    """The async HasLabel is bound to AsyncLocalDbLabelsService via
    register_udf_helpers (no sync labels service on the async path)."""
    from osprey.async_worker.stdlib_udfs.async_has_label import HasLabel as AsyncHasLabel
    from services.async_local_db_labels_service import AsyncLocalDbLabelsService

    config = MagicMock()
    config.get_str.side_effect = lambda key, default=None: {
        'OSPREY_LABELER_DIDS': '["did:plc:x"]',
        'OSPREY_BLUESKY_LABELER_DID': '',
    }.get(key, default)
    config.get_bool.return_value = False
    config.__getitem__.side_effect = lambda key: {
        'POSTGRES_HOSTS': {'osprey_db': 'postgresql://u:p@localhost:1/db'},
    }[key]

    try:
        bindings = register_async_plugins.register_udf_helpers(config)
    finally:
        AsyncLocalDbLabelsService._async_instance = None

    assert len(bindings) == 1
    bound_cls, helper = bindings[0]
    assert bound_cls is AsyncHasLabel
    assert isinstance(helper, AsyncLocalDbLabelsService)
    # The engine is built from POSTGRES_HOSTS (lazy — no connection yet).
    assert helper._engine is not None


def test_async_plugin_entry_point_declared() -> None:
    eps = entry_points(group='osprey_async_plugin')
    assert any(ep.value == 'register_async_plugins' for ep in eps), (
        'skywatch async plugin must be discoverable via the osprey_async_plugin entry-point group'
    )


def test_all_skywatch_udfs_present_in_module_namespace() -> None:
    # Guards against the async module silently dropping a UDF class import
    # (the parity test compares against sync, which could drift too).
    for udf in register_async_plugins.register_udfs():
        assert issubclass(udf, UDFBase)


_LEGACY_SCORER_UDFS = (
    'SkywatchHateScore',
    'SkywatchSpamTitleScore',
    'SkywatchPiiScore',
    'AnalyzeSentiment',
    'AnalyzeToxicity',
    'ShieldEvaluate',
)


def test_registered_udf_surface() -> None:
    """The generic ClassifierScore is registered and none of the six
    purpose-built scorers it replaces remain (ticket #10 registration
    surface; the legacy modules/tests themselves are removed in the same
    change set)."""
    registered = {udf.__name__ for udf in register_async_plugins.register_udfs()}

    assert 'ClassifierScore' in registered
    assert 'SkywatchDetectLanguage' in registered  # deliberately stays bespoke
    leftovers = set(_LEGACY_SCORER_UDFS) & registered
    assert not leftovers, f'legacy scorer UDFs must not be registered: {sorted(leftovers)}'
