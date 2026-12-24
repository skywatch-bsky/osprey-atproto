# pattern: Functional Core
from typing import TYPE_CHECKING

from osprey.engine.udf.arguments import ArgumentsBase
from osprey.engine.udf.base import UDFBase

if TYPE_CHECKING:
    from osprey.engine.executor.execution_context import ExecutionContext


class DomainBaseArguments(ArgumentsBase):
    domain: str


class RootDomain(UDFBase[DomainBaseArguments, str]):
    def execute(self, execution_context: ExecutionContext, arguments: DomainBaseArguments) -> str:
        return get_root_domain(arguments.domain)


def get_root_domain(domain: str) -> str:
    """Return the last two dot-separated labels joined by '.' (for example,
    ``a.b.example.com`` -> ``example.com``). Single-label inputs pass through.
    There is no public-suffix awareness, so a multi-label suffix like
    ``foo.bar.co.uk`` reads as ``co.uk``.
    """
    pts = domain.split('.')
    if len(pts) == 1:
        return pts[0]
    return f'{pts[len(pts) - 2]}.{pts[len(pts) - 1]}'
