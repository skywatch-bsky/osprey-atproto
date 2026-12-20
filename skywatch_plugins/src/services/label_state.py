# pattern: Functional Core
"""Pure row-to-label-state translation shared by the sync and async labels
services.

Kept free of any storage imports: the sync service's module pulls in
``osprey.worker.lib.storage.postgres``, whose sync-driver session machinery
must stay off the async path. The async labels service therefore shares
this translation without importing that module's import closure.
"""

from datetime import datetime, timezone
from typing import Any

from osprey.worker.lib.osprey_shared.labels import LabelReason, LabelReasons, LabelState, LabelStatus


def row_is_active(exp: datetime | None, now: datetime) -> bool:
    """Whether a label row is active at ``now``.

    The predicate lives in Python (instead of SQL ``exp > now()``) so the same
    code runs on PostgreSQL and the SQLite test backend; SQLite returns naive
    datetimes, which are interpreted as UTC.
    """
    if exp is None:
        return True
    if exp.tzinfo is None:
        exp = exp.replace(tzinfo=timezone.utc)
    return exp > now


def row_to_label_state(row: Any) -> LabelState:
    """Translate a labels-table row (duck-typed: ``src``, ``cts``) to LabelState."""
    return LabelState(
        status=LabelStatus.ADDED,
        reasons=LabelReasons(
            {
                'label-consumer': LabelReason(
                    description=f'from labeler {row.src}',
                    created_at=row.cts if row.cts else datetime.now(timezone.utc),
                )
            }
        ),
    )
