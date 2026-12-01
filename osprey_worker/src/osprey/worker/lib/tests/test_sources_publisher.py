import pytest
from osprey.engine.ast.sources import Sources
from osprey.worker.lib.sources_publisher import PushUnsupportedError, validate_and_push


def test_non_dry_run_push_is_unsupported() -> None:
    """Only validation is supported; pushing is not."""
    sources = Sources.from_dict({'main.sml': 'x = 1'})

    with pytest.raises(PushUnsupportedError):
        validate_and_push(sources, dry_run=False)
