# pattern: Functional Core
from datetime import timezone
from typing import Optional

from dateutil import parser as dateutil_parser
from osprey.engine.executor.execution_context import ExecutionContext
from osprey.engine.stdlib.udfs.categories import UdfCategories
from osprey.engine.udf.arguments import ArgumentsBase
from osprey.engine.udf.base import UDFBase
from osprey.worker.lib.osprey_shared.logging import get_logger

logger = get_logger('tid_timestamp')

_TID_CHARSET = '234567abcdefghijklmnopqrstuvwxyz'
_TID_CHAR_MAP = {c: i for i, c in enumerate(_TID_CHARSET)}
_TID_LENGTH = 13


def _decode_tid_to_microseconds(tid: str) -> int:
    val = 0
    for c in tid:
        val = val * 32 + _TID_CHAR_MAP[c]
    return val >> 10


def _tid_to_epoch_seconds(tid: str) -> Optional[int]:
    if len(tid) != _TID_LENGTH:
        return None
    if not all(c in _TID_CHAR_MAP for c in tid):
        return None
    return _decode_tid_to_microseconds(tid) // 1_000_000


class TidTimestampSecondsArguments(ArgumentsBase):
    tid: Optional[str]


class TidTimestampSeconds(UDFBase[TidTimestampSecondsArguments, Optional[int]]):
    """Extract the Unix timestamp (seconds) encoded in an AT Protocol TID."""

    category = UdfCategories.DATETIME

    def execute(
        self, execution_context: ExecutionContext, arguments: TidTimestampSecondsArguments
    ) -> Optional[int]:
        if arguments.tid is None:
            return None

        try:
            return _tid_to_epoch_seconds(arguments.tid)
        except Exception as e:
            logger.error(f'Failed to decode TID {arguments.tid}: {e}')
            return None


def _rkey_from_path(path: str) -> Optional[str]:
    parts = path.rsplit('/', 1)
    if len(parts) != 2:
        return None
    return parts[1]


class TidCreatedAtDriftSecondsArguments(ArgumentsBase):
    record_path: Optional[str]
    created_at: Optional[str]


class TidCreatedAtDriftSeconds(UDFBase[TidCreatedAtDriftSecondsArguments, Optional[int]]):
    """Return (createdAt epoch - TID epoch) in seconds.

    Accepts the record path (collection/rkey) and extracts the TID from it.
    Positive values mean createdAt is ahead of the TID — the record claims
    to have been created after the rkey was generated. Legitimate clients
    generate the TID and set createdAt at about the same time, so drift
    beyond a few seconds can be a signal of automated tooling that
    pre-stages record batches.
    """

    category = UdfCategories.DATETIME

    def execute(
        self, execution_context: ExecutionContext, arguments: TidCreatedAtDriftSecondsArguments
    ) -> Optional[int]:
        if arguments.record_path is None or arguments.created_at is None:
            return None

        try:
            rkey = _rkey_from_path(arguments.record_path)
            if rkey is None:
                return None

            tid_seconds = _tid_to_epoch_seconds(rkey)
            if tid_seconds is None:
                return None

            created_at_dt = dateutil_parser.parse(arguments.created_at)
            if created_at_dt.tzinfo is None:
                created_at_dt = created_at_dt.replace(tzinfo=timezone.utc)
            else:
                created_at_dt = created_at_dt.astimezone(timezone.utc)
            created_at_seconds = int(created_at_dt.timestamp())

            return created_at_seconds - tid_seconds
        except Exception as e:
            logger.error(
                f'Failed to compute TID drift for path={arguments.record_path}, createdAt={arguments.created_at}: {e}'
            )
            return None
