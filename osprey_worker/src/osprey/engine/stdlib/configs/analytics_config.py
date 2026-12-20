from typing import Dict, Set

from pydantic import BaseModel

from .._registry import register_config_subkey

ANALYTICS_CONFIG_SUBKEY = 'analytics'


class CounterInfo(BaseModel):
    threshold: int


@register_config_subkey(ANALYTICS_CONFIG_SUBKEY)
class AnalyticsConfig(BaseModel):
    """Represents the `analytics` configuration.

    Cross-config validation runs in `osprey_ast_validator`, which can access the `labels` configuration.
    """

    filtered_labels: Set[str] = set()
    monitored_labels: Set[str] = set()
    monitored_counters: Dict[str, CounterInfo] = dict()
