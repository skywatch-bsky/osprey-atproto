# pattern: Functional Core
from typing import TYPE_CHECKING, Optional

from osprey.engine.stdlib.udfs.categories import UdfCategories
from osprey.engine.udf.arguments import ArgumentsBase
from osprey.engine.udf.base import UDFBase
from osprey.worker.lib.osprey_shared.logging import get_logger
from udfs.atproto.lib.uri import AtUri

if TYPE_CHECKING:
    from osprey.engine.executor.execution_context import ExecutionContext

logger = get_logger('did_from_uri')


class DidFromUriArguments(ArgumentsBase):
    uri: str | None
    """The AT-URI to extract the DID from. Absent or empty input returns None
    (SML resolves absent optionals to ''); malformed URIs raise."""


class DidFromUri(UDFBase[DidFromUriArguments, Optional[str]]):  # noqa: UP045  # engine rvalue introspection pins typing.Optional
    """Return the DID portion of an AT-URI authority, or None for absent/empty input."""

    category = UdfCategories.STRING

    def execute(self, execution_context: ExecutionContext, arguments: DidFromUriArguments) -> str | None:
        if not arguments.uri:
            return None

        try:
            aturi = AtUri.from_str(arguments.uri)
            return aturi.did
        except Exception as e:
            logger.error(f'Failed to get DID from input aturi {arguments.uri}. {e}')
            raise e
