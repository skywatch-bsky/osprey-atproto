"""Base acking contexts, upstream-aligned.

Upstream's async engine imports these from this module so the async startup
path never pulls the sync subscriber machinery. Base classes only.
"""

import abc
from datetime import datetime
from typing import TYPE_CHECKING, Generic, TypeVar

if TYPE_CHECKING:
    from types import TracebackType

    from osprey.rpc.common.v1.verdicts_pb2 import Verdicts

_T = TypeVar('_T')


class BaseAckingContext(abc.ABC, Generic[_T]):  # noqa: UP046  # subclasses subscript with legacy TypeVar; PEP 695 would change introspection
    """An acking context for handling single actions from input streams."""

    def __init__(self, item: _T) -> None:
        super().__init__()
        self._item: _T = item
        self._should_nack = False
        self._publish_time = datetime.now()
        self._attributes: dict[str, str] | None = None

    @abc.abstractmethod
    def _ack(self) -> None:
        """Acknowledges the message or item that this Acking Context holds."""

        raise NotImplementedError

    @abc.abstractmethod
    def _nack(self) -> None:
        """NACKs the message or item that this Acking Context holds."""

        raise NotImplementedError

    @property
    def attributes(self) -> dict[str, str] | None:
        return self._attributes

    def mark_as_nack(self) -> None:
        self._should_nack = True

    @property
    def should_nack(self) -> bool:
        """Whether __exit__ (or an out-of-band ack path) must NACK instead of ACK."""
        return self._should_nack

    def __enter__(self) -> _T:
        return self._item

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        exc_traceback: TracebackType | None,
    ) -> None:
        if self._should_nack:
            self._nack()
        else:
            self._ack()

    @property
    def publish_time(self) -> datetime:
        return self._publish_time


class NoopAckingContext(BaseAckingContext[_T]):
    """A context manager for handling single actions that require no acking operations from input streams."""

    def _ack(self) -> None:
        return

    def _nack(self) -> None:
        return


class VerdictsAckingContext(NoopAckingContext[_T]):
    """
    A context manager for storing verdicts from the rules sink inside of a NoopAckingContext :3

    This is used to send verdicts back to the Osprey Coordinator, if any were captured~
    """

    def __init__(self, item: _T) -> None:
        super().__init__(item)
        self._verdicts: Verdicts | None = None

    def set_verdicts(self, verdicts: Verdicts) -> None:
        self._verdicts = verdicts

    def get_verdicts(self) -> Verdicts | None:
        return self._verdicts
