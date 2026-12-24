from typing import TYPE_CHECKING, Union

from osprey.engine.ast.grammar import Number

from ...node_executor_registry import NodeExecutorRegistry
from .._base_node_executor import BaseNodeExecutor

if TYPE_CHECKING:
    from ...execution_context import ExecutionContext


@NodeExecutorRegistry.register_globally
class NumberExecutor(BaseNodeExecutor[Number, Union[int, float]]):  # noqa: UP007  # engine rvalue introspection pins typing.Union  # noqa: UP007  # engine rvalue introspection pins typing.Union
    node_type = Number

    def execute(self, execution_context: ExecutionContext) -> int | float:
        return self._node.value
