"""Independent field and runtime-type tables for UDF argument boundaries."""

from typing import ClassVar, Optional

import pytest
from hypothesis import example, given
from hypothesis import strategies as st
from osprey.engine.ast.grammar import Call, Source
from osprey.engine.udf.arguments import ArgumentsBase, ConstExpr
from osprey.engine.udf.rvalue_type_checker import (
    InstanceTypeChecker,
    ListTypeChecker,
    OptionalTypeChecker,
    UnionTypeChecker,
)


class ParentArguments(ArgumentsBase):
    required: int
    defaulted: str = 'fallback'
    _private: int
    metadata: ClassVar[str] = 'not-an-argument'


class ChildArguments(ParentArguments):
    optional: Optional[str] = None


def call_node() -> Call:
    source = Source(
        path='property_arguments.sml', contents='Result = Example(required=Value, optional=None)'
    )
    return source.ast_root.statements[0].value


@given(
    initial=st.integers(),
    replacements=st.lists(st.integers(), max_size=20),
    text=st.text(max_size=30),
)
@example(initial=0, replacements=[1, 0, 1], text='')
def test_resolution_branches_preserve_original_and_hash_by_values(
    initial: int,
    replacements: list[int],
    text: str,
) -> None:
    node = call_node()
    unresolved = ChildArguments(node, {'required': initial})
    assert list(ChildArguments.items()) == ['required', 'defaulted', 'optional']
    assert ChildArguments.kwarg_has_default('defaulted')
    assert not ChildArguments.kwarg_has_default('required')
    assert ChildArguments.kwarg_can_be_none('optional')
    assert not ChildArguments.kwarg_can_be_none('required')
    assert unresolved.defaulted == 'fallback'
    assert unresolved.get_call_node() is node
    assert set(unresolved.get_dependent_node_dict()) == {'required', 'optional'}
    with pytest.raises(AssertionError, match='until resolved'):
        hash(unresolved)
    branches = []
    for replacement in replacements:
        resolved = unresolved.update_with_resolved({'required': replacement, 'defaulted': text})
        equivalent = ChildArguments(node, {'defaulted': text, 'required': replacement}, resolved=True)
        assert resolved.required == replacement
        assert resolved.defaulted == text
        assert resolved.optional is None
        assert resolved == equivalent
        assert hash(resolved) == hash(equivalent)
        assert unresolved.required == initial
        assert unresolved.defaulted == 'fallback'
        branches.append(resolved)
    assert [branch.required for branch in branches] == replacements


class ExtraArguments(ArgumentsBase):
    required: int
    optional: ConstExpr[str]
    extra_arguments: dict[str, int]


@given(
    value=st.integers(),
    extras=st.dictionaries(st.sampled_from(['alpha', 'beta', 'gamma']), st.integers()),
)
def test_extra_arguments_partition_and_dependency_selection(value: int, extras: dict[str, int]) -> None:
    node = call_node()
    supplied = {'required': value, **extras}
    arguments = ExtraArguments(node, supplied.copy())
    assert arguments.required == value
    assert arguments.extra_arguments == extras
    assert arguments.get_extra_arguments_ast() == {}
    assert set(arguments.get_dependent_node_dict()) == {'required'}
    assert arguments.get_argument_ast('required') is node.argument_dict()['required']
    assert arguments.has_argument_ast('optional')
    assert not arguments.has_argument_ast('missing')
    assert ExtraArguments.get_extra_arguments_values_type() is int
    assert not ExtraArguments.kwarg_can_be_none('alpha')


SCALAR_TYPES = (str, bool, int, float, type(None))
ACCEPTED_INPUT_TYPES = {
    str: frozenset({str}),
    bool: frozenset({bool}),
    int: frozenset({int}),
    float: frozenset({int, float}),
    type(None): frozenset({type(None)}),
}
SCALARS = st.one_of(
    st.none(), st.booleans(), st.integers(), st.floats(allow_nan=False), st.text(max_size=20)
)


@given(expected=st.sampled_from(SCALAR_TYPES), value=SCALARS)
def test_scalar_acceptance_matches_explicit_type_table(expected: type, value: object) -> None:
    checker = InstanceTypeChecker(expected)
    accepted = type(value) in ACCEPTED_INPUT_TYPES[expected]
    assert checker.check(value) is accepted
    assert checker.to_typing_type() is expected
    if accepted:
        assert checker.coerce(value) is value
    elif value is None and expected is not bool or type(value) is bool and expected in (int, float):
        with pytest.raises(TypeError):
            checker.coerce(value)


@given(
    types=st.lists(st.sampled_from(SCALAR_TYPES), min_size=2, max_size=5, unique=True),
    values=st.lists(SCALARS, max_size=20),
)
@example(types=[int, float], values=[True, False, 0, 1.0, None])
def test_union_optional_and_list_acceptance_use_independent_tables(
    types: list[type], values: list[object]
) -> None:
    union = UnionTypeChecker(tuple(InstanceTypeChecker(item) for item in types))
    allowed = frozenset().union(*(ACCEPTED_INPUT_TYPES[item] for item in types))
    listing = ListTypeChecker(union)
    expected_list = all(type(value) in allowed for value in values)
    assert listing.check(values) is expected_list
    assert not listing.check(tuple(values))
    for value in values:
        accepted = type(value) in allowed
        assert union.check(value) is accepted
        if accepted:
            assert union.coerce(value) is value
    if expected_list:
        assert listing.coerce(values) is values
        assert listing.coerce(tuple(values)) == values
    optional = OptionalTypeChecker((InstanceTypeChecker(types[0]), InstanceTypeChecker(type(None))))
    for value in values:
        assert optional.check(value) is (value is None or type(value) in ACCEPTED_INPUT_TYPES[types[0]])


@given(values=st.lists(st.integers(min_value=-100000, max_value=100000), max_size=20))
def test_list_numeric_string_coercion_preserves_order_and_does_not_mutate(values: list[int]) -> None:
    strings = [str(value) for value in values]
    checker = ListTypeChecker(InstanceTypeChecker(int))
    before = strings.copy()
    assert checker.coerce(tuple(strings)) == values
    assert checker.coerce(strings) == values
    assert strings == before
    with pytest.raises(TypeError):
        checker.coerce('123')
    with pytest.raises(TypeError):
        checker.coerce(b'123')
