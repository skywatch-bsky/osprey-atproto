"""Generated dependency graphs checked against set-based schedule recomputation."""

from dataclasses import dataclass
from types import MappingProxyType, SimpleNamespace
from typing import cast

import pytest
from hypothesis import example, given
from hypothesis import strategies as st
from osprey.engine.ast.grammar import Source
from osprey.engine.executor.dependency_chain import DependencyChain
from osprey.engine.executor.execution_graph import ExecutionGraph  # noqa: TC002  # annotation runtime-resolved (get_type_hints)
from osprey.engine.executor.execution_plan import (
    ExecutionPlan,
    ExecutionPlanState,
    LateDependencyActivationError,
)


@dataclass(frozen=True)
class Dag:
    predecessors: tuple[frozenset[int], ...]
    sources: tuple[tuple[int, ...], ...]


@st.composite
def dags(draw: st.DrawFn) -> Dag:
    size = draw(st.integers(0, 10))
    predecessors = tuple(
        frozenset(draw(st.sets(st.integers(0, index - 1), max_size=index))) if index else frozenset()
        for index in range(size)
    )
    subsets = []
    for _ in range(draw(st.integers(1, 5))):
        members = set(draw(st.sets(st.integers(0, size - 1)))) if size else set()
        for index in reversed(range(size)):
            if index in members:
                members.update(predecessors[index])
        subsets.append(tuple(sorted(members)))
    subsets.append(tuple(range(size)))
    return Dag(predecessors, tuple(subsets))


def build_plan(dag: Dag) -> tuple[ExecutionPlan, tuple[Source, ...], tuple[DependencyChain, ...]]:
    sources = tuple(Source(f'source-{i}.sml', 'Value = 1') for i in range(len(dag.sources)))
    node = sources[0].ast_root.statements[0]
    chains: list[DependencyChain] = []
    for predecessors in dag.predecessors:
        chains.append(
            DependencyChain(SimpleNamespace(node=node), tuple(chains[p] for p in sorted(predecessors)))
        )
    graph = SimpleNamespace(
        validated_sources=SimpleNamespace(sources=sources),
        get_sorted_dependency_chain=lambda source: tuple(
            chains[i] for i in dag.sources[sources.index(source)]
        ),
    )
    return ExecutionPlan.from_graph(cast('ExecutionGraph', graph)), sources, tuple(chains)


@given(dags())
@example(Dag((), ((),)))
@example(
    Dag((frozenset(), frozenset({0}), frozenset({0}), frozenset({1, 2})), ((0, 1), (0, 2), (0, 1, 2, 3)))
)
def test_plan_edges_source_membership_and_identity(dag: Dag) -> None:
    plan, sources, chains = build_plan(dag)
    logical_ids = {id(chain): index for index, chain in enumerate(chains)}
    assert len(plan.chains) == len(chains)
    assert set(plan.index_by_chain_id) == set(logical_ids)
    for index, chain in enumerate(plan.chains):
        logical = logical_ids[id(chain)]
        assert plan.index_by_chain_id[id(chain)] == index
        assert {logical_ids[id(plan.chains[p])] for p in plan.predecessors[index]} == dag.predecessors[
            logical
        ]
        assert {logical_ids[id(plan.chains[s])] for s in plan.successors[index]} == {
            successor
            for successor, dependencies in enumerate(dag.predecessors)
            if logical in dependencies
        }
    for source, members in zip(sources, dag.sources):
        assert tuple(logical_ids[id(plan.chains[i])] for i in plan.source_indices[source]) == members
    assert plan.find_unclosed_source() is None
    with pytest.raises(TypeError):
        plan.index_by_chain_id[-1] = 0
    with pytest.raises(TypeError):
        plan.source_indices[sources[0]] = ()


@given(dags(), st.lists(st.tuples(st.integers(0, 2), st.integers(0, 100)), max_size=70))
@example(Dag((frozenset(), frozenset({0})), ((0,), (0, 1))), [(0, 0), (1, 0), (2, 0), (0, 1)])
def test_activation_and_completion_histories_match_recomputed_ready_sets(
    dag: Dag, operations: list[tuple[int, int]]
) -> None:
    plan, sources, chains = build_plan(dag)
    state = ExecutionPlanState(plan)
    untouched = ExecutionPlanState(plan)
    logical_ids = {id(chain): index for index, chain in enumerate(chains)}
    active: set[int] = set()
    passed_out: set[int] = set()
    completed: set[int] = set()

    def activate(source_index: int) -> None:
        state.activate_source(sources[source_index])
        active.update(dag.sources[source_index])

    def poll() -> None:
        expected = {i for i in active - passed_out - completed if dag.predecessors[i] <= completed}
        ready = state.get_ready()
        actual = [logical_ids[id(chain)] for chain in ready]
        assert len(actual) == len(set(actual))
        assert set(actual) == expected
        passed_out.update(actual)

    def finish(selector: int) -> None:
        if passed_out:
            logical = sorted(passed_out)[selector % len(passed_out)]
            state.done(chains[logical])
            passed_out.remove(logical)
            completed.add(logical)
            with pytest.raises(ValueError, match='was not passed out'):
                state.done(chains[logical])

    for operation, selector in operations:
        if operation == 0:
            activate(selector % len(sources))
        elif operation == 1:
            poll()
        else:
            finish(selector)
    activate(len(sources) - 1)
    for step in range(len(chains) + 1):
        poll()
        if completed == set(range(len(chains))):
            break
        assert passed_out, 'acyclic active graph must make progress'
        finish(step)
    assert completed == set(range(len(chains)))
    assert state.get_ready() == ()
    assert untouched.get_ready() == ()
    untouched.activate_source(sources[-1])
    assert {logical_ids[id(chain)] for chain in untouched.get_ready()} == {
        i for i, predecessors in enumerate(dag.predecessors) if not predecessors
    }


@given(st.integers(1, 8), st.booleans())
def test_late_activation_rejection_is_atomic(width: int, finish_successor: bool) -> None:
    dag = Dag((frozenset(), frozenset({0})) + (frozenset(),) * width, ((1,), tuple(range(width + 2))))
    plan, sources, chains = build_plan(dag)
    state = ExecutionPlanState(plan)
    state.activate_source(sources[0])
    assert state.get_ready() == (chains[1],)
    if finish_successor:
        state.done(chains[1])
    for _ in range(2):
        with pytest.raises(LateDependencyActivationError, match='after active successor'):
            state.activate_source(sources[1])
        assert state.get_ready() == ()
    if not finish_successor:
        state.done(chains[1])
    assert state.get_ready() == ()
    assert plan.find_unclosed_source() is not None


@given(dags())
def test_closure_validator_detects_a_removed_predecessor(dag: Dag) -> None:
    plan, sources, _ = build_plan(dag)
    edges = [
        (index, predecessor)
        for index, predecessors in enumerate(plan.predecessors)
        for predecessor in predecessors
    ]
    if not edges:
        assert plan.find_unclosed_source() is None
        return
    _, predecessor = edges[0]
    corrupted = ExecutionPlan(
        chains=plan.chains,
        index_by_chain_id=plan.index_by_chain_id,
        predecessors=plan.predecessors,
        successors=plan.successors,
        source_indices=MappingProxyType(
            {sources[-1]: tuple(i for i in range(len(plan.chains)) if i != predecessor)}
        ),
    )
    diagnostic = corrupted.find_unclosed_source()
    assert diagnostic is not None
    assert 'without predecessor chain' in diagnostic
