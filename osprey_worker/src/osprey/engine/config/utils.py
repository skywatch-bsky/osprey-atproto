from typing import Any, Dict, List, Type, Union

from osprey.engine.ast.sources import SourcesConfig
from pydantic.fields import SHAPE_LIST, SHAPE_SET
from pydantic.main import BaseModel


def parse_config_with_auto_default(
    sources_config: SourcesConfig, subkey_name: str, model: Type[BaseModel]
) -> BaseModel:
    # Use a list default for root models that expect a list or set.
    default_config_obj: Union[Dict[str, Any], List[Any]] = {}
    if model.__custom_root_type__ and model.__fields__['__root__'].shape in [SHAPE_LIST, SHAPE_SET]:
        default_config_obj = []

    return model.parse_obj(sources_config.get(subkey_name, default_config_obj))
