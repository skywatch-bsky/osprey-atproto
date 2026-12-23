import dataclasses
from typing import Optional

from osprey.engine.utils.types import add_slots


@add_slots
@dataclasses.dataclass(frozen=True)
class AccessAuditLog:
    """
    Stores the access log in scylladb.
    """

    id: int
    requester_email: Optional[str]
    request_method: str
    request_path: str
    request_headers: str
    request_body: bytes
    response_status_code: int
    response_headers: str
    response_body: bytes

    def persist(self) -> None:
        pass
