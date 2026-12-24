from collections.abc import Callable  # noqa: TC003  # annotation runtime-resolved (get_type_hints)
from typing import Any

import pytest
from osprey.engine.ast import grammar
from osprey.engine.query_language.ast_comparison import (
    ClickhouseTransformException,
    get_ast_node_value,
    get_comparison_dimension,
    get_comparison_value,
)

_TEST_SOURCE = grammar.Source(path='test_query.sml', contents='Query = None')


def _span() -> grammar.Span:
    return grammar.Span(source=_TEST_SOURCE, start_line=1, start_pos=0)


def _name(identifier: str) -> grammar.Name:
    return grammar.Name(identifier=identifier, context=grammar.Load(), span=_span())


def _number(value: int | float) -> grammar.Number:
    return grammar.Number(value=value, span=_span())


def _string(value: str) -> grammar.String:
    return grammar.String(value=value, span=_span())


def _boolean(value: bool) -> grammar.Boolean:
    return grammar.Boolean(value=value, span=_span())


def _none() -> grammar.None_:
    return grammar.None_(span=_span())


def _string_list(values: list[str]) -> grammar.List:
    return grammar.List(items=[_string(value) for value in values], span=_span())


def _negated_number(value: int | float) -> grammar.UnaryOperation:
    return grammar.UnaryOperation(
        operator=grammar.USub(span=_span()), operand=_number(value), span=_span()
    )


def _comparison(
    left: grammar.Expression, comparator: type[grammar.Comparator], right: grammar.Expression
) -> grammar.BinaryComparison:
    return grammar.BinaryComparison(
        left=left, right=right, comparator=comparator(span=_span()), span=_span()
    )


def test_dimension_comes_from_the_name_on_the_left() -> None:
    node = _comparison(_name('UserName'), grammar.Equals, _string('kitten'))
    assert get_comparison_dimension(node) == 'UserName'


def test_dimension_comes_from_the_name_on_the_right() -> None:
    node = _comparison(_number(4), grammar.GreaterThan, _name('NumPaws'))
    assert get_comparison_dimension(node) == 'NumPaws'


def test_dimension_without_a_column_raises() -> None:
    node = _comparison(_string('thing1'), grammar.Equals, _string('thing2'))
    with pytest.raises(
        ClickhouseTransformException, match='Binary Comparator must contain at least one column'
    ) as excinfo:
        get_comparison_dimension(node)
    assert excinfo.value.node is node


@pytest.mark.parametrize(
    ('build_node', 'expected'),
    [
        pytest.param(lambda: _string('kitten'), 'kitten', id='string'),
        pytest.param(lambda: _number(5), 5, id='integer'),
        pytest.param(lambda: _number(5.5), 5.5, id='float'),
        pytest.param(lambda: _boolean(True), True, id='boolean'),
        pytest.param(_none, None, id='none'),
        pytest.param(lambda: _negated_number(10), -10, id='negated-integer'),
        pytest.param(lambda: _string_list(['a', 'b']), ['a', 'b'], id='string-list'),
        pytest.param(
            lambda: grammar.List(items=[_string_list(['a']), _string_list(['b'])], span=_span()),
            [['a'], ['b']],
            id='nested-string-lists',
        ),
        pytest.param(
            lambda: grammar.List(items=[_negated_number(1), _negated_number(2)], span=_span()),
            [-1, -2],
            id='list-of-negated-numbers',
        ),
    ],
)
def test_ast_node_value_extracts_literal_values(
    build_node: Callable[[], grammar.ASTNode], expected: Any
) -> None:
    assert get_ast_node_value(build_node()) == expected


def test_ast_node_value_without_a_known_value_raises() -> None:
    node = _name('UserName')
    with pytest.raises(
        ClickhouseTransformException, match='Node has no known value attribute'
    ) as excinfo:
        get_ast_node_value(node)
    assert excinfo.value.node is node


def test_comparison_value_prefers_the_left_side() -> None:
    node = _comparison(_string('kitten'), grammar.Equals, _name('UserName'))
    assert get_comparison_value(node) == 'kitten'


def test_comparison_value_falls_back_to_the_right_side() -> None:
    node = _comparison(_number(4), grammar.GreaterThan, _name('NumPaws'))
    assert get_comparison_value(node) == 4


def test_comparison_value_evaluates_negated_numbers() -> None:
    node = _comparison(_negated_number(10.0), grammar.GreaterThan, _name('NumPaws'))
    assert get_comparison_value(node) == -10.0


def test_comparison_value_without_a_static_value_is_none() -> None:
    node = _comparison(_name('A'), grammar.Equals, _name('B'))
    assert get_comparison_value(node) is None
