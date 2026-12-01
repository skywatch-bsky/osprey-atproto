from typing import Iterator

import pytest
from osprey.worker.lib.singletons import CONFIG
from osprey.worker.lib.storage import postgres
from psycopg2.errors import DuplicateDatabase
from sqlalchemy.exc import ProgrammingError
from sqlalchemy_utils import create_database, drop_database


def make_postgres_database_config_fixture() -> object:
    """Returns a fixture which sets up the Osprey test database for the session.
    Result should be stored in a variable in a conftest.py file.
    """

    @pytest.fixture(scope='session', autouse=True)
    def postgres_database_config() -> Iterator[None]:
        config = CONFIG.instance()
        config.configure_from_env()

        try:
            url = config['POSTGRES_HOSTS']['osprey_db']
        except KeyError:
            url = None

        if url is None:
            pytest.fail('POSTGRES_HOSTS not configured')

        try:
            create_database(url)
        except ProgrammingError as e:
            # If the database already exists, we're chill and have nothing left to do!
            # This is a workaround to avoid calling `database_exists` as it is currently broken,
            # see: https://github.com/kvesteri/sqlalchemy-utils/issues/472
            if not isinstance(e.orig, DuplicateDatabase):
                raise

        postgres.init_from_config('osprey_db')

        config.unconfigure_for_tests()

        yield

        try:
            drop_database(url)
        except ProgrammingError as e:
            # Don't fail if the database is already closed
            from psycopg2.errors import InvalidCatalogName

            if not isinstance(e.orig, InvalidCatalogName):
                raise

    return postgres_database_config
