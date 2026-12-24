from collections.abc import Callable  # noqa: TC003  # annotation runtime-resolved (get_type_hints)

from osprey.engine.config.config_registry import ConfigRegistry  # noqa: TC002  # annotation runtime-resolved (get_type_hints)
from osprey.engine.config.config_subkey_handler import ModelT  # noqa: TC002  # annotation runtime-resolved (get_type_hints)
from osprey.engine.utils.imports import import_all_direct_children
from osprey.worker.lib.singletons import CONFIG_REGISTRY


def register_config_subkey(subkey: str) -> Callable[[type[ModelT]], type[ModelT]]:
    """A decorator to register a Pydantic class to validate and parse a subkey of the config."""

    def _do_register(model: type[ModelT]) -> type[ModelT]:
        CONFIG_REGISTRY.instance().register(subkey, model)
        return model

    return _do_register


_has_initialized_config_registry = False


def get_config_registry() -> ConfigRegistry:
    """Returns a config registry with all known subkeys registered on it."""
    global _has_initialized_config_registry

    if not _has_initialized_config_registry:
        from osprey.worker.lib.sources_config import subkeys

        import_all_direct_children(subkeys)

        _has_initialized_config_registry = True

    return CONFIG_REGISTRY.instance()
