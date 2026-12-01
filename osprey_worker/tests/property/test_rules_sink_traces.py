"""Rules execution/output/verdict/ack traces, including current failure behavior."""

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from hypothesis import example, given
from hypothesis import strategies as st
from osprey.async_worker.sinks.sink.input_stream import AsyncStaticInputStream
from osprey.async_worker.sinks.sink.rules_sink import AsyncRulesSink, SampleDecision
from osprey.engine.executor.execution_context import Action
from osprey.rpc.common.v1.verdicts_pb2 import Verdicts
from osprey.worker.sinks.utils.acking_contexts_base import VerdictsAckingContext

from .async_harness import bounded, release_and_drain


@dataclass(frozen=True)
class Step:
    outcome: str
    nack: bool


def expected_trace(steps: list[Step]) -> list[tuple[int, str]]:
    trace = []
    for index, step in enumerate(steps):
        if step.outcome not in {'skip', 'sampled'}:
            trace.append((index, 'execute'))
            if step.outcome != 'execute-error':
                trace.extend([(index, 'output'), (index, 'verdict')])
        trace.append((index, 'nack' if step.nack else 'ack'))
    return trace


class TracedContext(VerdictsAckingContext[Action]):
    def __init__(self, index: int, step: Step, trace: list[tuple[int, str]]) -> None:
        super().__init__(
            Action(
                action_id=index,
                action_name='test',
                data={'osprey_skip_async': step.outcome == 'skip'},
                timestamp=datetime(2024, 1, 1, tzinfo=UTC),
            )
        )
        self.index = index
        self.trace = trace
        if step.nack:
            self.mark_as_nack()

    def _ack(self) -> None:
        self.trace.append((self.index, 'ack'))

    def _nack(self) -> None:
        self.trace.append((self.index, 'nack'))

    def set_verdicts(self, verdicts: Verdicts) -> None:
        self.trace.append((self.index, 'verdict'))
        super().set_verdicts(verdicts)


def fake_engine() -> SimpleNamespace:
    sources = SimpleNamespace(hash=lambda: 'test-rules')
    return SimpleNamespace(execution_graph=SimpleNamespace(validated_sources=SimpleNamespace(sources=sources)))


@given(
    st.lists(
        st.builds(
            Step,
            outcome=st.sampled_from(['ok', 'skip', 'sampled', 'execute-error', 'output-error']),
            nack=st.booleans(),
        ),
        max_size=12,
    )
)
@example([Step('output-error', False), Step('execute-error', True), Step('ok', False)])
def test_rules_trace_matches_result_and_ack_contract(steps: list[Step]) -> None:
    async def run() -> None:
        trace: list[tuple[int, str]] = []
        contexts = [TracedContext(i, step, trace) for i, step in enumerate(steps)]
        verdicts = Verdicts()
        results: dict[int, object] = {}

        async def execute(graph: object, helpers: object, action: Action, **kwargs: object) -> object:
            index = action.action_id
            trace.append((index, 'execute'))
            if steps[index].outcome == 'execute-error':
                raise RuntimeError('execution failed')
            result = SimpleNamespace(index=index, get_verdicts_pb2_proto=lambda: verdicts)
            results[index] = result
            return result

        async def push(result: SimpleNamespace) -> None:
            assert result is results[result.index]
            trace.append((result.index, 'output'))
            if steps[result.index].outcome == 'output-error':
                raise RuntimeError('output failed')

        sink = AsyncRulesSink(fake_engine(), AsyncStaticInputStream(contexts), SimpleNamespace(push=push), None)
        sink._rules_runner._sampler.sample = lambda action: SampleDecision(
            sample_rate=100,
            drop=steps[action.action_id].outcome == 'sampled',
        )
        with patch('osprey.async_worker.sinks.sink.rules_sink.async_execute', execute):
            await bounded(sink.run())
        assert trace == expected_trace(steps)
        for context, step in zip(contexts, steps, strict=True):
            has_result = step.outcome in {'ok', 'output-error'}
            assert (context.get_verdicts() is verdicts) == has_result

    asyncio.run(run())


@pytest.mark.asyncio
@pytest.mark.parametrize('stage', ['execute', 'output'])
@pytest.mark.parametrize('cancel', [False, True])
async def test_output_completion_gates_verdict_and_ack(stage: str, cancel: bool) -> None:
    trace: list[tuple[int, str]] = []
    context = TracedContext(0, Step('ok', False), trace)
    entered = asyncio.Event()
    release = asyncio.Event()
    verdicts = Verdicts()
    result = SimpleNamespace(get_verdicts_pb2_proto=lambda: verdicts)

    async def gate() -> None:
        entered.set()
        await release.wait()

    async def execute(*args: object, **kwargs: object) -> object:
        trace.append((0, 'execute'))
        if stage == 'execute':
            await gate()
        return result

    async def push(value: object) -> None:
        assert value is result
        trace.append((0, 'output'))
        if stage == 'output':
            await gate()

    sink = AsyncRulesSink(fake_engine(), AsyncStaticInputStream([context]), SimpleNamespace(push=push), None)
    sink._rules_runner._sampler.sample = lambda action: SampleDecision(100, False)
    with patch('osprey.async_worker.sinks.sink.rules_sink.async_execute', execute):
        task = asyncio.create_task(sink.run())
        try:
            await bounded(entered.wait())
            assert context.get_verdicts() is None
            assert all(event not in {'ack', 'verdict'} for _, event in trace)
            if cancel:
                task.cancel()
            else:
                release.set()
            await bounded(task)
            prefix = [(0, 'execute')] + ([(0, 'output')] if stage == 'output' or not cancel else [])
            # Current context semantics ACK cancellation; the sink catches it without a verdict.
            suffix = [(0, 'ack')] if cancel else [(0, 'verdict'), (0, 'ack')]
            assert trace == prefix + suffix
        finally:
            await release_and_drain([task], release=[release.set])
