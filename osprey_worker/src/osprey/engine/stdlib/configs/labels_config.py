from osprey.worker.lib.osprey_shared.labels import LabelConnotation
from pydantic import BaseModel, root_validator

from .._registry import register_config_subkey


class LabelInfo(BaseModel):
    valid_for: list[str] = []
    connotation: LabelConnotation = LabelConnotation.NEUTRAL
    description: str = ''


LABELS_CONFIG_SUBKEY = 'labels'


@register_config_subkey(LABELS_CONFIG_SUBKEY)
class LabelsConfig(BaseModel):
    labels: dict[str, LabelInfo]

    @root_validator(pre=True)
    def root_validator(cls, values: object) -> dict[str, object]:
        assert isinstance(values, dict)
        values.pop('positive', None)
        values.pop('negative', None)
        return {'labels': values}
