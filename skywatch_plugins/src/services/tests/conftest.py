from collections.abc import Iterator  # noqa: TC003  # annotation runtime-resolved (get_type_hints)
from uuid import uuid4

import pytest
from osprey.worker.lib.singletons import CONFIG
from osprey.worker.lib.storage.postgres import init_from_config
from sqlalchemy.engine import make_url
from sqlalchemy_utils import create_database, drop_database


def make_ozone_database_config_fixture() -> object:
    """Returns a fixture which sets up the Ozone test database for the session."""

    @pytest.fixture(scope='session', autouse=True)
    def ozone_database_config() -> Iterator[None]:
        config = CONFIG.instance()
        config.configure_from_env()

        try:
            url = config['POSTGRES_HOSTS'].get('ozone_db')
        except KeyError, AttributeError:
            url = None

        if url is None:
            pytest.fail('POSTGRES_HOSTS.ozone_db not configured')

        test_url = make_url(url).set(database=f'osprey_ozone_test_{uuid4().hex}')
        config['POSTGRES_HOSTS']['ozone_db'] = test_url.render_as_string(hide_password=False)
        create_database(test_url)
        try:
            init_from_config('ozone_db')
            config.unconfigure_for_tests()
            yield
        finally:
            config.unconfigure_for_tests()
            drop_database(test_url)

    return ozone_database_config


ozone_database_config = make_ozone_database_config_fixture()
