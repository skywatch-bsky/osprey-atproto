"""Real SML executions under controlled asynchronous completion schedules."""

import asyncio
from collections import Counter
from datetime import datetime, timezone

import pytest
from hypothesis import example, given
from hypothesis import strategies as st
from osprey.async_worker.adaptor.interfaces import AsyncUDFBase
from osprey.async_worker.executor import execute
from osprey.engine.ast.sources import Sources
from osprey.engine.ast_validator import validate_sources
from osprey.engine.ast_validator.validator_registry import ValidatorRegistry
from osprey.engine.executor.execution_context import Action, ExecutionContext
from osprey.engine.executor.execution_graph import ExecutionGraph, compile_execution_graph
from osprey.engine.executor.udf_execution_helpers import UDFHelpers
from osprey.engine.stdlib import get_config_registry
from osprey.engine.udf.arguments import ArgumentsBase
from osprey.engine.udf.registry import UDFRegistry
from osprey.worker._stdlibplugin.udf_register import register_udfs
from osprey.worker._stdlibplugin.validator_regsiter import register_ast_validators

from osprey_worker.tests.property.async_harness import assert_no_live_tasks, bounded, release_and_drain


class ControlledArguments(ArgumentsBase):
    index: int
    value: int


def compile_rules(rules: dict[str, str], udf: type[AsyncUDFBase]) -> ExecutionGraph:
    registry = UDFRegistry.with_udfs(*register_udfs(), udf)
    validators = ValidatorRegistry.from_validator_classes(set(register_ast_validators()))
    validators.register(get_config_registry().get_validator())
    return compile_execution_graph(validate_sources(Sources.from_dict(rules), registry, validators))


def action(identifier: int = 1) -> Action:
    return Action(
        action_id=identifier,
        action_name='property',
        data={},
        timestamp=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )


@given(st.lists(st.integers(0, 100), min_size=1, max_size=6), st.integers(1, 6), st.booleans())
@example([2, 2, 9], 1, True)
async def test_concurrency_release_order_and_scheduler_preserve_features(
    values: list[int], concurrency: int, reverse: bool
) -> None:
    baseline = asyncio.all_tasks()
    expected = {f'Value{i}': value * 2 + 1 for i, value in enumerate(values)}
    expected['Total'] = sum(expected.values())
    observed = []
    # Fresh UDF classes prevent state leaking between executions or Hypothesis examples.
    for limit, fallback, backwards in (
        (1, False, False),
        (concurrency, False, False),
        (len(values), False, reverse),
        (len(values), True, not reverse),
    ):
        releases = [asyncio.Event() for _ in values]
        entered = [asyncio.Event() for _ in values]
        finished = [asyncio.Event() for _ in values]
        exited: Counter[int] = Counter()
        calls: Counter[int] = Counter()

        class ControlledValue(AsyncUDFBase[ControlledArguments, int]):
            timeout = 5.0

            async def async_execute(
                self, execution_context: ExecutionContext, arguments: ControlledArguments
            ) -> int:
                calls[arguments.index] += 1
                entered[arguments.index].set()
                try:
                    await releases[arguments.index].wait()
                    return arguments.value * 2 + 1
                finally:
                    exited[arguments.index] += 1
                    finished[arguments.index].set()

        statements = [
            f'Value{i} = ControlledValue(index={i}, value={value})' for i, value in enumerate(values)
        ]
        statements.append('Total = ' + ' + '.join(f'Value{i}' for i in range(len(values))))
        graph = compile_rules({'main.sml': '\n'.join(statements)}, ControlledValue)
        assert graph.get_execution_plan() is not None
        if fallback:
            graph._execution_plan = None
        task = asyncio.create_task(execute(graph, UDFHelpers(), action(), max_concurrent=limit))
        try:
            await bounded(entered[0].wait(), timeout=2)
            if limit == len(values):
                await bounded(asyncio.gather(*(gate.wait() for gate in entered)), timeout=2)
            order = reversed(range(len(values))) if backwards else range(len(values))
            for index in order:
                releases[index].set()
                if limit == len(values):
                    await bounded(finished[index].wait(), timeout=2)
            result = await bounded(task, timeout=2)
            assert not result.error_infos
            features = {key: result.extracted_features[key] for key in expected}
            assert features == expected
            assert calls == Counter(range(len(values)))
            assert exited == calls
            observed.append(features)
            await assert_no_live_tasks(baseline)
        finally:
            await release_and_drain([task], release=[gate.set for gate in releases], timeout=2)
    assert all(features == observed[0] for features in observed)
    await assert_no_live_tasks(baseline)


@given(st.integers(1, 6), st.integers(1, 6), st.booleans())
@example(5, 1, True)
async def test_cancellation_drains_admitted_and_waiting_tasks(
    width: int, concurrency: int, fallback: bool
) -> None:
    baseline = asyncio.all_tasks()
    entered = asyncio.Event()
    release = asyncio.Event()
    started: set[int] = set()
    exited: set[int] = set()
    udf_tasks: set[asyncio.Task[object]] = set()

    class ControlledValue(AsyncUDFBase[ControlledArguments, int]):
        timeout = 5.0

        async def async_execute(
            self, execution_context: ExecutionContext, arguments: ControlledArguments
        ) -> int:
            current = asyncio.current_task()
            assert current is not None
            udf_tasks.add(current)
            started.add(arguments.index)
            entered.set()
            try:
                await release.wait()
                return arguments.value
            finally:
                exited.add(arguments.index)

    graph = compile_rules(
        {
            'main.sml': '\n'.join(
                f'Value{i} = ControlledValue(index={i}, value={i})' for i in range(width)
            )
        },
        ControlledValue,
    )
    if fallback:
        graph._execution_plan = None
    task = asyncio.create_task(execute(graph, UDFHelpers(), action(), max_concurrent=concurrency))
    try:
        await bounded(entered.wait(), timeout=2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await bounded(task, timeout=2)
        assert started
        assert exited == started
        assert all(udf_task.done() for udf_task in udf_tasks)
        await assert_no_live_tasks(baseline)
    finally:
        await release_and_drain([task, *udf_tasks], release=[release.set], timeout=2)
    await assert_no_live_tasks(baseline)


@given(st.integers(0, 100), st.integers(0, 100), st.booleans())
async def test_shared_graph_dynamic_sources_are_isolated(left: int, right: int, reverse: bool) -> None:
    baseline = asyncio.all_tasks()
    entered = [asyncio.Event(), asyncio.Event()]
    release = [asyncio.Event(), asyncio.Event()]
    calls: Counter[int] = Counter()

    class ControlledValue(AsyncUDFBase[ControlledArguments, int]):
        timeout = 5.0

        async def async_execute(
            self, execution_context: ExecutionContext, arguments: ControlledArguments
        ) -> int:
            calls[arguments.index] += 1
            entered[arguments.index].set()
            await release[arguments.index].wait()
            return arguments.value

    graph = compile_rules(
        {
            'main.sml': 'Branch: str = JsonData(path="$.branch", coerce_type=True)\nRequire(rule=f"{Branch}.sml")',
            'left.sml': f'Left = ControlledValue(index=0, value={left})',
            'right.sml': f'Right = ControlledValue(index=1, value={right})',
        },
        ControlledValue,
    )
    assert graph.get_execution_plan() is not None
    tasks = [
        asyncio.create_task(
            execute(
                graph,
                UDFHelpers(),
                Action(
                    action_id=index,
                    action_name='property',
                    data={'branch': branch},
                    timestamp=datetime(2026, 1, 1, tzinfo=timezone.utc),
                ),
            )
        )
        for index, branch in enumerate(('left', 'right'))
    ]
    try:
        await bounded(asyncio.gather(*(gate.wait() for gate in entered)), timeout=2)
        first, second = (1, 0) if reverse else (0, 1)
        release[first].set()
        first_result = await bounded(tasks[first], timeout=2)
        assert not tasks[second].done()
        release[second].set()
        second_result = await bounded(tasks[second], timeout=2)
        results = {first: first_result, second: second_result}
        for index, (name, value) in enumerate((('Left', left), ('Right', right))):
            result = results[index]
            assert result.extracted_features[name] == value
            assert ('Right' if index == 0 else 'Left') not in result.extracted_features
            assert not result.error_infos
        assert calls == Counter({0: 1, 1: 1})
        await assert_no_live_tasks(baseline)
    finally:
        await release_and_drain(tasks, release=[gate.set for gate in release], timeout=2)
    await assert_no_live_tasks(baseline)
