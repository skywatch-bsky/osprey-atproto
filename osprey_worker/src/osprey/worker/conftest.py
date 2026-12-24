from collections.abc import Generator  # noqa: TC003  # annotation runtime-resolved (get_type_hints)
from typing import Any

import pytest
from osprey.worker.lib.config import Config
from osprey.worker.lib.singletons import CONFIG


@pytest.fixture(scope='session', autouse=True)
def _idempotent_config_configure() -> Generator[None]:
    original_configure = Config.configure

    def tolerant_configure(self: Config, underlying_config_dict: dict[str, object]) -> None:  # type: ignore[override]
        if getattr(self, '_underlying_config_dict', None) is not None:
            return
        return original_configure(self, underlying_config_dict)

    Config.configure = tolerant_configure  # type: ignore[assignment]
    try:
        yield
    finally:
        Config.configure = original_configure  # type: ignore[assignment]


@pytest.fixture(autouse=True)
def config_setup() -> Generator[Any]:
    CONFIG.instance().configure_from_env()
    yield
    CONFIG.instance().unconfigure_for_tests()
