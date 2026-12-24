# pattern: Functional Core
from typing import TYPE_CHECKING

from clickhouse_connect.driver.binding import format_str
from osprey.engine import shared_constants
from osprey.engine.query_language.udfs.registry import register
from osprey.engine.udf.arguments import ArgumentsBase, ConstExpr
from osprey.engine.udf.base import QueryUdfBase

if TYPE_CHECKING:
    from osprey.engine.ast_validator.validation_context import ValidationContext


class Arguments(ArgumentsBase):
    verdict: ConstExpr[str]


@register
class DidDeclareVerdict(QueryUdfBase[Arguments, bool]):
    """
    Filters for actions that declared a verdict

    # Examples

    `DidDeclareVerdict(verdict='reject')`
    """

    def __init__(self, validation_context: ValidationContext, arguments: Arguments):
        super().__init__(validation_context, arguments)
        self.verdict = arguments.verdict.value

    def to_clickhouse_query(self) -> str:
        return f'has({shared_constants.VERDICT_DIMENSION_NAME}, {format_str(self.verdict)})'
