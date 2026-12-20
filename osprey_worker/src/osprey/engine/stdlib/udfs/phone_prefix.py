from osprey.engine.executor.execution_context import ExpectedUdfException

from ._prelude import ArgumentsBase, ExecutionContext, UDFBase
from .categories import UdfCategories


class Arguments(ArgumentsBase):
    phone_number: str


class PhonePrefix(UDFBase[Arguments, str]):
    """Return the phone-number string without its final four characters.

    Raise an expected UDF exception if no characters remain.
    """

    category = UdfCategories.PHONE

    def execute(self, execution_context: ExecutionContext, arguments: Arguments) -> str:
        prefix = arguments.phone_number[:-4]
        if prefix == '':
            raise ExpectedUdfException()
        return prefix
