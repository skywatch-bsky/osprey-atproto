from typing import Any

from osprey.engine.ast.sources import SourcesConfig  # noqa: TC002  # annotation runtime-resolved (get_type_hints)
from pydantic.fields import SHAPE_LIST, SHAPE_SET
from pydantic.main import BaseModel  # noqa: TC002  # annotation runtime-resolved (get_type_hints)


def parse_config_with_auto_default(
    sources_config: SourcesConfig, subkey_name: str, model: type[BaseModel]
) -> BaseModel:
    default_config_obj: dict[str, Any] | list[Any] = {}
    if model.__custom_root_type__ and model.__fields__['__root__'].shape in [SHAPE_LIST, SHAPE_SET]:
        default_config_obj = []

    return model.parse_obj(sources_config.get(subkey_name, default_config_obj))
