from datetime import UTC, datetime

import pytest
from osprey.engine.conftest import ExecuteFunction  # noqa: TC002  # annotation runtime-resolved (get_type_hints)
from osprey.engine.stdlib.udfs.time_since import TimeSince
from osprey.engine.udf.registry import UDFRegistry

pytestmark = [
    pytest.mark.use_udf_registry(UDFRegistry.with_udfs(TimeSince)),
]


@pytest.mark.parametrize(
    'timestamp, seconds',
    (
        ('2020-07-16T19:51:44.533000+00:00', 495.467),
        ('2020-07-16T19:51:44.533000621Z', 495.467),
        ('2020-07-16T20:01:10.533000+00:00', 0.0),
        ('2020-07-16T20:01:10.533Z+00:00', 0.0),
    ),
)
def test_time_since(execute: ExecuteFunction, timestamp: str, seconds: float) -> None:
    now = datetime(2020, 7, 16, 20, tzinfo=UTC)
    data = execute(f'T = TimeSince(timestamp="{timestamp}")', action_time=now)
    assert data == {'T': seconds}
