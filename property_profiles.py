"""Shared, idempotent Hypothesis profile registration."""

import os

from hypothesis import Phase, settings
from hypothesis.errors import InvalidArgument

ROUTINE_PROFILE = 'routine'
DISCOVERY_PROFILE = 'discovery'

_PHASES = (Phase.explicit, Phase.reuse, Phase.generate, Phase.target, Phase.shrink)


def _is_registered(name: str) -> bool:
    try:
        settings.get_profile(name)
    except InvalidArgument:
        return False
    return True


def register_and_load_profiles() -> None:
    """Register shared profiles once and select the requested profile."""
    if not _is_registered(ROUTINE_PROFILE):
        settings.register_profile(
            ROUTINE_PROFILE,
            max_examples=50,
            deadline=500,
            derandomize=True,
            phases=_PHASES,
            print_blob=True,
            suppress_health_check=(),
        )
    if not _is_registered(DISCOVERY_PROFILE):
        settings.register_profile(
            DISCOVERY_PROFILE,
            max_examples=500,
            deadline=None,
            phases=_PHASES,
            print_blob=True,
            suppress_health_check=(),
        )
    settings.load_profile(os.environ.get('HYPOTHESIS_PROFILE', ROUTINE_PROFILE))
