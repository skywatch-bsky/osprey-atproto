from osprey.engine.config.config_registry import ConfigRegistry
from osprey.engine.stdlib import get_config_registry
from osprey.worker.lib.config import Config
from osprey.worker.lib.singleton import Singleton

CONFIG: Singleton[Config] = Singleton(Config)
CONFIG_REGISTRY: Singleton[ConfigRegistry] = Singleton(lambda: get_config_registry().clone())
