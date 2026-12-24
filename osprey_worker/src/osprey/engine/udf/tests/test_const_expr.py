from typing import List, TypeVar  # noqa: UP035  # typing.List pinned: typing_inspect normalizes its args

import pytest
from osprey.engine.ast import grammar
from osprey.engine.udf.arguments import ConstExpr

_T = TypeVar('_T')


@pytest.mark.parametrize(
    'ty, lit',
    [
        (str, grammar.String),
        (float, grammar.Number),
        (int, grammar.Number),
        (bool, grammar.Boolean),
        (type(None), grammar.None_),
        (None, grammar.None_),
    ],
)
def test_scalar_const_expr[T](ty: type[_T], lit: type[grammar.Literal]) -> None:
    ConstExprT: type[ConstExpr[_T]] = ConstExpr[ty]  # type: ignore # Can't use runtime variable in a generic

    expected_ty = ty
    if ty is None:
        expected_ty = type(None)

    assert ConstExpr.get_type_class(ConstExprT) is expected_ty
    assert ConstExpr.get_literal_node_type(ConstExprT) is lit


@pytest.mark.parametrize(
    'ty, lit, inner_ty, inner_lit_ty',
    [
        (List[str], grammar.List, str, grammar.String),  # noqa: UP006  # typing_inspect arg normalization pinned
        (List[int], grammar.List, int, grammar.Number),  # noqa: UP006
        (List[float], grammar.List, float, grammar.Number),  # noqa: UP006
        (List[bool], grammar.List, bool, grammar.Boolean),  # noqa: UP006
        (List[None], grammar.List, type(None), grammar.None_),  # noqa: UP006
    ],
)
def test_list_const_expr[T](
    ty: type[list[_T]],
    lit: type[grammar.Literal],
    inner_ty: type[_T],
    inner_lit_ty: type[grammar.Literal],
) -> None:
    ConstExprT: type[ConstExpr[list[_T]]] = ConstExpr[ty]  # type: ignore # Can't use runtime variable in a generic

    assert ConstExpr.get_type_class(ConstExprT) is list
    assert ConstExpr.get_literal_node_type(ConstExprT) is lit
    assert ConstExpr.get_item_type_class(ConstExprT) is inner_ty
    assert ConstExpr.get_item_literal_node_type(ConstExprT) is inner_lit_ty
