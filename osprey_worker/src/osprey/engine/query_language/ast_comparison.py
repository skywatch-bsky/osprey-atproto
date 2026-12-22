# pattern: Functional Core
from typing import Any

from osprey.engine.ast import grammar
from osprey.engine.utils.osprey_unary_executor import OspreyUnaryExecutor


class ClickhouseTransformException(Exception):
    """Some error happened while trying to transform the Osprey AST into a ClickHouse query

    Lives beside the shared comparison helpers so that they can raise it without a circular
    import back into `ast_clickhouse_translator`.
    """

    def __init__(self, node: grammar.ASTNode, error: str) -> None:
        super().__init__(f'{error}: {node.__class__.__name__}')
        self.node = node


def get_comparison_dimension(node: grammar.BinaryComparison) -> str:
    """Extracts the dimension name for a binary comparison"""

    if isinstance(node.left, grammar.Name):
        return node.left.identifier
    elif isinstance(node.right, grammar.Name):
        return node.right.identifier
    else:
        raise ClickhouseTransformException(node, 'Binary Comparator must contain at least one column')


def get_comparison_value(node: grammar.BinaryComparison) -> Any:
    """Extracts the value for a binary comparison

    Returns `None` when neither side of the comparison holds a static value; callers render that
    case as a comparison against `NULL` on the dimension.
    """

    if isinstance(node.left, (grammar.Literal, grammar.UnaryOperation)):
        return get_ast_node_value(node.left)
    elif isinstance(node.right, (grammar.Literal, grammar.UnaryOperation)):
        return get_ast_node_value(node.right)

    return None


def get_ast_node_value(node: grammar.ASTNode) -> Any:
    """Gets the relevant value from any given expression type (Name or Literal)

    Unary operations can be evaluated into literals here (for negative Numbers)
    """

    if isinstance(node, grammar.UnaryOperation):
        return OspreyUnaryExecutor(node).get_execution_value()
    elif isinstance(node, grammar.List):
        return [get_ast_node_value(i) for i in node.items]
    elif isinstance(node, grammar.None_):
        return None
    elif isinstance(node, (grammar.String, grammar.Number, grammar.Boolean)):
        return node.value
    else:
        raise ClickhouseTransformException(node, 'Node has no known value attribute')
