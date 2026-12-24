import builtins  # noqa: TC003  # runtime-resolved argument annotation
from typing import Any

from osprey.engine.executor.execution_context import ExpectedUdfException

from ._prelude import ArgumentsBase, ExecutionContext, UDFBase
from .categories import UdfCategories


class Arguments(ArgumentsBase):
    list: builtins.list[Any] = []  # noqa: RUF012  # UDF argument field default; ClassVar would change the argument schema  # noqa: RUF012  # UDF argument field default; ClassVar would change the argument schema
    index: int = 0


class ListRead(UDFBase[Arguments, str]):
    """Returns a particular value in a list."""

    category = UdfCategories.ENGINE

    def execute(self, execution_context: ExecutionContext, arguments: Arguments) -> str:
        if arguments.list is None:
            raise ExpectedUdfException()
        try:
            return str(arguments.list[arguments.index])
        except TypeError, IndexError:
            raise ExpectedUdfException()
