from typing import TYPE_CHECKING

from osprey.engine.stdlib import get_config_registry
from osprey.worker.lib.config import Config
from osprey.worker.lib.singleton import Singleton

if TYPE_CHECKING:
    from osprey.engine.config.config_registry import ConfigRegistry

CONFIG: Singleton[Config] = Singleton(Config)
CONFIG_REGISTRY: Singleton[ConfigRegistry] = Singleton(lambda: get_config_registry().clone())
