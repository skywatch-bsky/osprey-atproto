"""Guards that the deleted bulk label sink surface stays deleted.

The legacy deployment path was retired. The bulk label sink, its
analytics event, and its constants/models helper package must not return.
"""

import importlib.util
from pathlib import Path

_BULK_LABEL_SINK_MODULE = 'osprey.worker.sinks.sink.bulk_label_sink'
_OUTPUT_SINK_UTILS_MODULE = 'osprey.worker.sinks.sink.output_sink_utils'

_WORKER_SRC = Path(__file__).parents[3]


def test_bulk_label_sink_module_is_removed() -> None:
    assert importlib.util.find_spec(_BULK_LABEL_SINK_MODULE) is None
    assert importlib.util.find_spec(_OUTPUT_SINK_UTILS_MODULE) is None


def test_bulk_label_analytics_surface_is_removed() -> None:
    for path in _WORKER_SRC.rglob('*.py'):
        if '__pycache__' in path.parts or path.name == Path(__file__).name:
            continue
        contents = path.read_text(errors='replace')
        assert 'BULK_LABEL_JOB' not in contents, f'BULK_LABEL_JOB resurfaced in {path}'
        assert 'OspreyBulkJobAnalyticsEvent' not in contents, (
            f'OspreyBulkJobAnalyticsEvent resurfaced in {path}'
        )
